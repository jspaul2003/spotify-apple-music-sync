"""Spotify library access through Music Assistant's authenticated Spotify provider."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientResponseError

from .model import LIKES, Library, Playlist, Rejected, SyncError, Track, normalize

_CHANGED = "Spotify playlists changed during the scan. Preview again."


def _page_span(page: dict, offset: int, limit: int, total: int) -> int:
    """Trust only page boundaries, never URL hosts or parameters, from Spotify."""
    span = min(limit, total - offset)
    if (
        page.get("offset") != offset
        or page.get("limit") != limit
        or page.get("total") != total
        or "next" not in page
        or not isinstance(page.get("items"), list)
        or len(page["items"]) > span
    ):
        raise SyncError(_CHANGED)
    if offset + span == total:
        if page["next"] is not None:
            raise SyncError(_CHANGED)
    else:
        try:
            following = parse_qs(urlsplit(_text(page["next"])).query).get("offset")
        except ValueError:
            raise SyncError(_CHANGED) from None
        if following != [str(offset + span)]:
            raise SyncError(_CHANGED)
    return span


def _playlist_keys(rows):
    return [
        (
            row.get("id"),
            row.get("snapshot_id"),
            row.get("name"),
            row.get("public"),
            row.get("collaborative"),
            _object(row.get("owner")).get("id"),
        )
        for row in rows
        if isinstance(row, dict) and row.get("id")
    ]


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _object(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _id(value: Any) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) else ""


def _track(value: Any) -> Track:
    # Library rows wrap 'track', playlist rows wrap 'item' (formerly 'track'),
    # and search returns bare tracks. Tombstones still occupy a pagination slot.
    row = _object(value)
    item = _object(row.get("item") or row.get("track") or row)
    artists = item.get("artists")
    primary = _object(artists[0]) if isinstance(artists, list) and artists else {}
    identity = _id(item.get("id"))
    title = _text(item.get("name"))
    artist = _text(primary.get("name"))
    duration = item.get("duration_ms")
    explicit = item.get("explicit")
    return Track(
        id=identity,
        title=title or "Unavailable item",
        artist=artist,
        album=_text(_object(item.get("album")).get("name")),
        isrc=_text(_object(item.get("external_ids")).get("isrc")),
        duration_ms=duration if type(duration) is int and duration > 0 else 0,
        explicit=explicit if isinstance(explicit, bool) else None,
        available=bool(
            identity
            and title
            and artist
            and item.get("type", "track") == "track"
            and not row.get("is_local")
            and not item.get("is_local")
            and item.get("is_playable") is not False
            and not item.get("restrictions")
        ),
    )


class Spotify:
    """One scan and its writes. Only operate on this account's own playlists."""

    side = "spotify"

    def __init__(self, provider: Any):
        self.provider = provider
        self._account = ""
        self._owned: dict[str, Playlist] = {}

    def _identity(self) -> str:
        user = self.provider.account_id
        instance = self.provider.instance_id
        if not user or not instance or not self.provider.available:
            raise SyncError("Sign in to Spotify in Music Assistant before syncing.")
        return f"{instance}:{user}"

    def _check_account(self) -> None:
        if (
            not self._account
            or not self.provider.available
            or not self.provider.account_id
            or self._identity() != self._account
        ):
            raise Rejected("Spotify account changed. Scan both libraries again.")

    async def _get(self, path: str, **params: Any) -> dict:
        try:
            data = await self.provider._get_data(path, use_global_session=True, **params)
        except Exception as exc:
            if type(exc).__name__ == "LoginFailed":
                raise SyncError("Reconnect Spotify in Music Assistant.") from None
            raise SyncError(
                "Spotify could not finish reading. Check its connection and retry."
            ) from None
        if not isinstance(data, dict) or data.get("error"):
            raise SyncError("Spotify returned an invalid response.")
        return data

    async def _playlist_window(self, offset: int, span: int, total: int) -> list:
        # Spotify can count an inaccessible playlist without returning a row.
        # Split only a sparse page, down to a single position if needed. An
        # empty one-slot response with matching boundaries confirms the gap.
        page = await self._get("me/playlists", limit=span, offset=offset)
        _page_span(page, offset, span, total)
        rows = page["items"]
        if len(rows) == span:
            return rows
        if span == 1:
            return [None]
        return await self._repair_playlists(rows, offset, span, total)

    async def _repair_playlists(self, rows, offset, span, total):
        if span == 1:
            return await self._playlist_window(offset, 1, total)
        first = span // 2
        result = await self._playlist_window(offset, first, total)
        result.extend(await self._playlist_window(offset + first, span - first, total))
        # An additional visible resource can be recovered. Losing or reordering
        # any resource from the first read invalidates the complete scan.
        recovered = iter(_playlist_keys(result))
        if any(key not in recovered for key in _playlist_keys(rows)):
            raise SyncError(_CHANGED)
        return result

    async def _rows(self, path: str, **params: str) -> AsyncIterator[Any]:
        # Use numeric offsets on the original endpoint. Never forward a token to a
        # URL supplied in a response. Stop at total even if Spotify recycles rows.
        seen = {}
        offset = 0
        total = None
        while total is None or offset < total:
            page = await self._get(path, limit=50, offset=offset, **params)
            rows, count = page.get("items"), page.get("total")
            sparse = (
                path == "me/playlists"
                and isinstance(rows, list)
                and type(count) is int
                and (total is None or total == count)
                and len(rows) < min(50, count - offset)
                and "limit" in page
            )
            if sparse:
                span = _page_span(page, offset, 50, count)
                rows = await self._repair_playlists(rows, offset, span, count)
                repeat = await self._get(path, limit=50, offset=offset, **params)
                _page_span(repeat, offset, 50, count)
                if _playlist_keys(repeat["items"]) != _playlist_keys(page["items"]):
                    raise SyncError(_CHANGED)
            if (
                not isinstance(rows, list)
                or type(count) is not int
                or count < offset + len(rows)
                or page.get("offset", offset) != offset
                or (total is not None and count != total)
                or (offset < count and not rows)
                or (offset + len(rows) < count and "next" in page and not page["next"])
            ):
                label = {"me/tracks": "Liked Songs", "me/playlists": "playlist directory"}.get(
                    path, "playlist tracks"
                )
                raise SyncError(
                    f"Spotify returned an incomplete {label} page at offset {offset}. Scan again."
                )
            total = count
            offset += len(rows)
            for row in rows:
                # A request for an unavailable slot may wrap to a previous ID.
                # Coalesce only exact repeats in a verified sparse window.
                if path == "me/playlists" and (keys := _playlist_keys([row])):
                    key = keys[0]
                    if key[0] in seen:
                        if not sparse or seen[key[0]] != key:
                            raise SyncError(_CHANGED)
                        yield None
                        continue
                    seen[key[0]] = key
                yield row

    async def library(self) -> Library:
        self._account = ""
        self._owned.clear()
        identity = self._identity()
        user = self.provider.account_id
        owned = {}
        skipped = 0
        unavailable = 0
        async for value in self._rows("me/playlists"):
            if value is None:
                unavailable += 1
                continue
            row = _object(value)
            owner = _object(row.get("owner")).get("id")
            if not owner:
                skipped += 1
                continue
            if owner != user:
                continue
            key, name = _id(row.get("id")), _text(row.get("name"))
            if row.get("collaborative") is not False or not key or not name:
                skipped += 1
                continue
            # Missing or undecided privacy must never silently accept private songs.
            owned[key] = Playlist(
                key, name, _text(row.get("snapshot_id")), row.get("public") is not False
            )
        likes = await self.tracks(LIKES)
        if identity != self._identity():
            raise SyncError("Spotify account changed during the scan.")
        self._owned = owned
        self._account = identity
        warnings = (
            [f"Skipped {skipped} collaborative or unidentified Spotify playlists."]
            if skipped
            else []
        )
        if unavailable:
            label = "entry was" if unavailable == 1 else "entries were"
            warnings.append(f"{unavailable} Spotify playlist {label} unavailable after rechecking.")
        return Library(identity, list(owned.values()), likes, warnings)

    async def _verify(self, key: str) -> None:
        """Recheck owner, visibility and contents after reading or before writing."""
        self._check_account()
        previous = self._owned.get(key)
        if not previous:
            raise Rejected("This Spotify playlist was not part of the scan.")
        row = await self._get(
            f"playlists/{key}", fields="id,owner.id,collaborative,public,snapshot_id"
        )
        if (
            row.get("id") != key
            or _object(row.get("owner")).get("id") != self.provider.account_id
            or row.get("collaborative") is not False
            or (row.get("public") is not False) != previous.public
            or not _text(row.get("snapshot_id"))
            or (previous.version and previous.version != row.get("snapshot_id"))
        ):
            raise Rejected("Spotify playlist changed. Scan again before syncing.")
        if not previous.version:
            self._owned[key] = replace(previous, version=row["snapshot_id"])

    async def tracks(self, playlist_id: str) -> list[Track]:
        if playlist_id == LIKES:
            rows = self._rows("me/tracks")
        elif playlist_id in self._owned:
            rows = self._rows(f"playlists/{playlist_id}/items", additional_types="track,episode")
        else:
            raise SyncError("Unknown Spotify playlist.")
        tracks = []
        async for row in rows:
            track = _track(row)
            if not track.id:
                track = replace(track, id=f"{playlist_id}:unavailable:{len(tracks)}")
            tracks.append(track)
        if playlist_id != LIKES:
            await self._verify(playlist_id)
        return tracks

    async def _find(self, query: str) -> list[Track]:
        response = await self._get("search", type="track", q=query, limit=10)
        items = _object(response.get("tracks")).get("items")
        if not isinstance(items, list):
            raise SyncError("Spotify search results were incomplete.")
        return [track for row in items if (track := _track(row)).available]

    async def search(self, track: Track) -> list[Track]:
        if not track.available:
            return []
        if track.isrc:
            exact = await self._find(f"isrc:{track.isrc}")
            if matches := [item for item in exact if item.isrc == track.isrc]:
                return matches
        title = track.title.replace('"', " ").strip()[:112]
        artist = track.artist.replace('"', " ").strip()[:112]
        if not title or not artist:
            return []
        results = await self._find(f'track:"{title}" artist:"{artist}"')
        # The shared matcher handles ambiguity, edition differences and duration.
        return [
            item for item in results if not (track.isrc and item.isrc and item.isrc != track.isrc)
        ]

    async def _post(self, path: str, data: dict) -> dict:
        # MA 2.10.16 @throttle_with_retries repeats POST on 502/503. That could
        # duplicate an already committed creation or append. Use its one-attempt
        # implementation under the original shared throttle and cooldown instead.
        once = getattr(self.provider._post_data, "__wrapped__", None)
        if not callable(once):
            raise Rejected("This Music Assistant version lacks single-attempt Spotify writes.")
        gate = self.provider.throttler
        try:
            async with gate.acquire():
                self._check_account()
                result = await once(self.provider, path, data=data, use_global_session=True)
        except Rejected:
            raise
        except Exception as exc:
            if getattr(exc, "translation_key", None) == "rate_limited":
                gate.set_cooldown(min(86_400, max(5, getattr(exc, "backoff_time", 0))))
                raise Rejected("Spotify is rate limiting updates. Try again later.") from None
            if isinstance(exc, ClientResponseError) and exc.status in (400, 401, 403, 404, 422):
                raise Rejected(f"Spotify rejected an update (HTTP {exc.status}).") from None
            raise SyncError("Spotify did not confirm the update. Check the playlist.") from None
        return _object(result)

    async def check_new(self, name: str) -> None:
        self._check_account()
        async for value in self._rows("me/playlists"):
            row = _object(value)
            if (
                _object(row.get("owner")).get("id") == self.provider.account_id
                and row.get("collaborative") is False
                and normalize(_text(row.get("name"))) == normalize(name)
            ):
                raise Rejected("A matching Spotify playlist appeared. Scan again.")

    async def create(self, name: str) -> str:
        if not name.strip():
            raise Rejected("Spotify needs a playlist name.")
        data = await self._post("me/playlists", {"name": name, "public": False})
        key = _id(data.get("id"))
        if not key or key in self._owned or data.get("public") is not False:
            raise SyncError("Spotify did not confirm the new private playlist.")
        # Spotify can return incorrect owner data on creation. _verify obtains
        # authoritative metadata before any tracks are sent to this ID.
        self._owned[key] = Playlist(key, name, _text(data.get("snapshot_id")))
        return key

    async def add(self, playlist_id: str, ids: list[str]) -> None:
        if not ids:
            return
        self._check_account()
        if len(ids) > 25 or not all(_id(key) for key in ids):
            raise Rejected("Invalid Spotify track batch.")
        uris = [f"spotify:track:{key}" for key in dict.fromkeys(ids)]
        if playlist_id == LIKES:
            # PUT is idempotent. MA can safely retry it, unlike playlist POSTs.
            try:
                await self.provider._put_data(
                    "me/library", uris=",".join(uris), use_global_session=True
                )
            except Exception:
                raise SyncError("Spotify could not confirm the new likes.") from None
            return
        try:
            await self._verify(playlist_id)
        except SyncError as exc:
            raise Rejected(str(exc)) from None
        result = await self._post(f"playlists/{playlist_id}/items", {"uris": uris})
        if not (version := _text(result.get("snapshot_id"))):
            raise SyncError("Spotify did not confirm the playlist snapshot.")
        self._owned[playlist_id] = replace(self._owned[playlist_id], version=version)
