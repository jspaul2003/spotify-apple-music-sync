"""Read both snapshots before planning, then make additive, journaled changes."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from itertools import batched

from .matching import Index, choose
from .model import LIKES, Provider, Rejected, SyncError, Track
from .pairing import OTHER, SIDES, TITLES, Pair, pair_lists
from .store import Store, cache_tracks, digest


class AccountChanged(SyncError):
    """Require a new preview whenever the authenticated accounts change."""


class Paused(SyncError):
    pass


@dataclass
class Change:
    pair: Pair
    rows: dict[str, list[Track]]
    seen: set[tuple[str, str]] = field(default_factory=set)
    add: dict[str, list[tuple[Track, Track]]] = field(
        default_factory=lambda: {s: [] for s in SIDES}
    )
    held: set[str] = field(default_factory=set)
    reserved: set[tuple[str, str]] = field(default_factory=set)
    waiting_favorites: Index = field(default_factory=Index)
    retry_favorite: int | None = None
    issues: list[dict] = field(default_factory=list)

    def issue(self, side, track, reason):
        self.issues.append(
            {
                "key": self.pair.key,
                "playlist": self.pair.name,
                "source": TITLES[side],
                "title": track.title,
                "artist": track.artist,
                "reason": reason,
            }
        )

    def summary(self):
        return {
            "key": self.pair.key,
            "ids": [f"{s}:{key}" for s, key in self.pair.ids().items() if key],
            "name": self.pair.name,
            "public": self.pair.public(),
            "create": next((s for s in SIDES if not self.pair.lists[s]), ""),
            "sizes": {s: len(self.rows[s]) for s in SIDES},
            "add": {s: len(self.add[s]) for s in SIDES},
            "issues": len(self.issues),
            "held": bool(self.held or self.waiting_favorites.ids),
        }


@dataclass
class Plan:
    account: str
    changes: list[Change]
    warnings: list[str]
    previous: dict

    def fingerprint(self) -> str:
        return digest(
            [
                self.account,
                [
                    [
                        c.summary(),
                        c.pair.ids(),
                        [[(src.id, dest.id) for src, dest in c.add[s]] for s in SIDES],
                    ]
                    for c in self.changes
                ],
            ]
        )

    def report(self):
        return {
            "at": time.time(),
            "lists": [c.summary() for c in self.changes],
            "warnings": self.warnings,
            "skipped": [item for c in self.changes for item in c.issues],
            "proposed": [
                {
                    "key": c.pair.key,
                    "playlist": c.pair.name,
                    "destination": TITLES[s],
                    "title": dest.title,
                    "artist": dest.artist,
                    "original": f"{src.title} — {src.artist}",
                }
                for c in self.changes
                for s in SIDES
                for src, dest in c.add[s]
            ],
        }


def refs(side: str, t: Track) -> set[tuple[str, str]]:
    result = {(side, "id:" + t.id)}
    if t.isrc:
        result.add((side, "isrc:" + t.isrc))
    return result


class Engine:
    """Single-run reader and writer. The service serializes runs and rechecks permission."""

    def __init__(
        self,
        store: Store,
        providers: dict[str, Provider],
        progress: Callable[[str], None] = lambda _: None,
        guard: Callable[[], None] = lambda: None,
    ):
        self.store = store
        self.providers = providers
        self.progress = progress
        self.guard = guard

    async def scan(self, automatic=False, fresh=False) -> Plan:
        self.progress("Reading your playlists and liked songs")
        # Sequential reads keep one provider's failures from leaving an orphan task.
        libraries = {s: await self.providers[s].library() for s in SIDES}
        account = digest([libraries[s].account for s in SIDES])
        old_account = self.store.get("account")
        if automatic and account != old_account:
            raise AccountChanged("An account changed. Review a new preview before syncing.")
        previous = self.store.get("pairs", {}) if account == old_account else {}
        # A blank destination ID only reserves the name while a create request
        # might have succeeded. A definitive rejection leaves nothing to reserve.
        previous = {
            key: pair
            for key, pair in previous.items()
            if all(pair[side] for side in SIDES) or self.store.outstanding(account, key)
        }
        warnings = [msg for lib in libraries.values() for msg in lib.warnings]
        pairs = pair_lists(libraries, previous, warnings)
        if automatic:
            excluded_ids = set(self.store.get("excluded_ids", []))
            excluded = set(self.store.get("excluded", []))
            approved = self.store.get("public_ok", {})
            filtered = []
            for pair in pairs:
                if pair.key in excluded or any(
                    f"{side}:{key}" in excluded_ids for side, key in pair.ids().items() if key
                ):
                    continue
                if pair.public() and pair.public() != approved.get(pair.key):
                    warnings.append(f"Review sharing for “{pair.name}” to enable it.")
                    continue
                filtered.append(pair)
            pairs = filtered
        changes = []
        for i, pair in enumerate(pairs, 1):
            self.guard()
            self.progress(f"Reading list {i} of {len(pairs)}")
            rows = {}
            for side in SIDES:
                playlist = pair.lists[side]
                if not playlist:
                    rows[side] = []
                elif pair.key == LIKES:
                    rows[side] = libraries[side].likes
                else:
                    key = digest(["playlist", account, side, playlist.id, playlist.version])
                    cached = self.store.cached(key) if playlist.version and not fresh else None
                    if cached is not None:
                        rows[side] = [Track(**row) for row in cached]
                    else:
                        rows[side] = await self.providers[side].tracks(playlist.id)
                        if playlist.version:
                            self.store.cache([(key, cache_tracks(rows[side]), 86400)])
            change = Change(pair, rows)
            self._reconcile(account, change, warnings)
            changes.append(change)
        local = {s: Index(t for c in changes for t in c.rows[s] if t.available) for s in SIDES}
        for side in SIDES:
            await self._plan_side(account, changes, side, local[side], fresh)
        if automatic:
            for change in changes:
                if change.waiting_favorites.ids and not change.add["apple"]:
                    self.guard()
                    await self._check_interrupted_favorite(account, change)
        return Plan(account, changes, warnings, previous)

    async def _check_interrupted_favorite(self, account: str, change: Change) -> None:
        """Recover one lost response only after independently checking both libraries."""
        pending = self.store.outstanding(account, LIKES)
        verify = getattr(self.providers["apple"], "missing_favorite", None)
        if len(pending) != 1 or not verify:
            return
        ident, side, started, payload = pending[0]
        if (
            side != "apple"
            or len(payload.get("tracks", [])) != 1
            or payload.get("accepted")
            or payload.get("retried")
            or not 300 <= time.time() - started < 86400
        ):
            return
        a, b = payload["tracks"][0]
        source, target = Track(**a), Track(**b)
        current = Index(change.rows["spotify"]).ids.get(source.id)
        control = next((song for song in change.rows["apple"] if song.available), None)
        if not (
            current
            and current.available
            and target.available
            and target.isrc
            and current.isrc == source.isrc == target.isrc
            and control
            and await verify(target, control) is True
        ):
            return
        change.retry_favorite = ident
        change.waiting_favorites = Index()
        change.add["apple"].append((current, target))
        change.issues = [
            issue
            for issue in change.issues
            if issue["reason"] != "Awaiting confirmation from Apple Music"
        ]

    def _reconcile(self, account, change, warnings):
        # A late, lost or empty HTTP response must never trigger a blind second append.
        pending = self.store.outstanding(account, change.pair.key)
        if not pending:
            return
        indices = {s: Index(change.rows[s]) for s in SIDES}
        for ident, side, started, payload in pending:
            known = set()
            if "create" in payload:
                change.held.add(side)
                warnings.append(f"Check whether {TITLES[side]} created “{change.pair.name}”.")
                continue
            complete = True
            for item in payload["tracks"]:
                source, target = Track(**item[0]), Track(**item[1])
                found = indices[side].find(target, same_service=True)
                if not found:
                    complete = False
                    if side == "apple" and change.pair.key == LIKES and len(payload["tracks"]) == 1:
                        # An uncertain star reserves just that recording. Other stars
                        # have independent intents and cannot duplicate this one.
                        change.waiting_favorites.insert(target)
                    else:
                        change.held.add(side)
                    change.issue(OTHER[side], source, f"Awaiting confirmation from {TITLES[side]}")
                else:
                    known.update(refs(side, found))
                known.update(refs(OTHER[side], source) | refs(side, target))
            if complete:
                self.store.remember(account, change.pair.key, known, finish=ident)
            else:
                # Keep unconfirmed references out of the permanent removal history.
                change.reserved.update(known)
                if time.time() - started > 3600:
                    warnings.append(
                        f"Check the outstanding change to “{change.pair.name}” before retrying."
                    )

    async def _plan_side(self, account, changes, side, local, fresh):
        source = OTHER[side]
        pending = {}
        for c in changes:
            key = c.pair.key
            target = Index(c.rows[side])
            history = self.store.known(account, key) | c.reserved
            unique = Index()
            for song in c.rows[source]:
                if not song.available or not song.id:
                    c.issue(source, song, "Unavailable, local or unsupported")
                    continue
                if unique.find(song, same_service=True):
                    continue
                unique.insert(song)
                if found := target.find(song):
                    c.seen.update((refs(source, song) | refs(side, found)) - history)
                elif not history.isdisjoint(refs(source, song)) or not c.seen.isdisjoint(
                    refs(source, song)
                ):
                    continue  # respect a previous manual removal from the other service
                elif side in c.held:
                    c.issue(source, song, "Waiting for an earlier change")
                elif found := local.resolve(song):
                    c.add[side].append((song, found))
                    target.insert(found)
                else:
                    pending[song.id] = song
                    c.add[side].append((song, None))
        resolved = await self._resolve(account, side, pending, fresh)
        for c in changes:
            final = []
            target = Index(c.rows[side])
            present = set(target.ids)
            for song, candidate in c.add[side]:
                if not candidate:
                    candidate, reason = resolved[song.id]
                    if not candidate:
                        c.issue(source, song, reason)
                        continue
                if side == "apple" and c.waiting_favorites.find(candidate, same_service=True):
                    continue
                if existing := target.find(candidate, same_service=True):
                    if existing.id in present:
                        c.seen.update(refs(source, song) | refs(side, existing))
                    continue
                target.insert(candidate)
                final.append((song, candidate))
            # Both favorites lists are newest first. Ordinary playlists are appended in order.
            c.add[side] = list(reversed(final)) if c.pair.key == LIKES else final

    async def _resolve(self, account, side, pending, fresh):
        provider = self.providers[side]
        resolved = {}
        need = []
        for song in pending.values():
            key = digest(["recording", account, side, asdict(song)])
            value = self.store.cached(key)
            if value and (value[0] or not fresh):
                resolved[song.id] = (Track(**value[0]) if value[0] else None, value[1])
            else:
                need.append((song, key))
        many = getattr(provider, "search_many", None)
        batch_size = 25 if many else 1
        for group in batched(need, batch_size, strict=False):
            self.guard()
            self.progress(f"Matching on {TITLES[side]} · {len(resolved)} of {len(pending)}")
            tracks = [item[0] for item in group]
            results = (
                await many(tracks) if many else {tracks[0].id: await provider.search(tracks[0])}
            )
            updates = []
            for song, key in group:
                candidate, reason = choose(song, results[song.id])
                resolved[song.id] = (candidate, reason)
                updates.append(
                    (
                        key,
                        [asdict(candidate) if candidate else None, reason],
                        7 * 86400 if candidate else 86400,
                    )
                )
            self.store.cache(updates)
            await asyncio.sleep(0)
        return resolved

    async def apply(self, plan: Plan, excluded: set[str], public_ok: dict) -> dict:
        """Send changes once. Unacknowledged requests stay fenced until reconciled."""
        pairs = dict(plan.previous)
        result = {"added": {s: 0 for s in SIDES}, "created": 0, "confirmed": 0}
        for c in plan.changes:
            self.guard()
            pair = c.pair
            if pair.key in excluded:
                continue
            if pair.public() and pair.public() != public_ok.get(pair.key):
                plan.warnings.append(f"Review sharing for “{pair.name}” to enable it.")
                continue
            if pair.key != LIKES:
                pairs[pair.key] = pair.record()
                self.store.save(pairs=pairs)
            self.store.remember(plan.account, pair.key, c.seen)
            for side in SIDES:
                if side in c.held:
                    continue
                dest = pair.lists[side]
                if dest:
                    playlist_id = dest.id
                else:
                    self.guard()
                    self.progress(f"Creating a private playlist on {TITLES[side]}")
                    await self.providers[side].check_new(pair.name)
                    self.guard()
                    ident = self.store.prepare(plan.account, pair.key, side, {"create": pair.name})
                    try:
                        playlist_id = await self.providers[side].create(pair.name)
                    except Rejected:
                        self.store.forget_intent(ident)
                        raise
                    pairs[pair.key][side] = playlist_id
                    self.store.confirm_create(ident, pairs)
                    result["created"] += 1
                if not c.add[side]:
                    continue
                # A preview may have taken minutes. Check the destination again before appending.
                current = Index(await self.providers[side].tracks(playlist_id)) if dest else Index()
                missing = []
                for src, target in c.add[side]:
                    if current.find(target, same_service=True):
                        self.store.remember(
                            plan.account,
                            pair.key,
                            refs(OTHER[side], src) | refs(side, target),
                            finish=c.retry_favorite if side == "apple" else None,
                        )
                    else:
                        missing.append((src, target))
                # Apple can reject a multi-song favorites request with HTTP 400.
                # Keep each star in its own journal entry so resuming an interrupted
                # import never replays an earlier, accepted song.
                apple_favorites = side == "apple" and playlist_id == LIKES
                batch_size = 1 if apple_favorites else 25
                for number, batch in enumerate(batched(missing, batch_size, strict=False)):
                    self.guard()
                    self.progress(
                        f"Apple Music favorites · {number} of {len(missing)} submitted"
                        if apple_favorites
                        else f"Adding songs on {TITLES[side]} · {result['added'][side]} submitted"
                    )
                    payload = {"tracks": [[asdict(a), asdict(b)] for a, b in batch]}
                    retry = c.retry_favorite if apple_favorites else None
                    if retry is not None:
                        ident = retry
                        payload["retried"] = True
                        self.store.update_intent(ident, payload)
                    else:
                        ident = self.store.prepare(plan.account, pair.key, side, payload)
                    try:
                        await self.providers[side].add(playlist_id, [b.id for a, b in batch])
                    except Rejected:
                        if retry is None:
                            self.store.forget_intent(ident)
                        raise
                    if apple_favorites:
                        self.store.update_intent(ident, {**payload, "accepted": True})
                    result["added"][side] += len(batch)
                if missing:
                    # Reconcile successful writes too. Apple may return 202 but skip unavailable IDs.
                    self.guard()
                    self.progress(f"Checking additions on {TITLES[side]}")
                    after = Index(await self.providers[side].tracks(playlist_id))
                    for ident, where, _, payload in self.store.outstanding(plan.account, pair.key):
                        if where != side or "tracks" not in payload:
                            continue
                        verified = set()
                        for a, b in payload["tracks"]:
                            src, tgt = Track(**a), Track(**b)
                            if not after.find(tgt, same_service=True):
                                break
                            verified.update(refs(OTHER[side], src) | refs(side, tgt))
                        else:
                            self.store.remember(plan.account, pair.key, verified, finish=ident)
                            result["confirmed"] += len(payload["tracks"])
        return result
