"""Two stateful sample libraries. There is deliberately no remove operation."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from music_sync.apple import FavoritesRequired
from music_sync.engine import Engine
from music_sync.matching import Index, choose
from music_sync.model import LIKES, Library, Playlist, Rejected, SyncError, Track
from music_sync.runner import INTERVAL, Runner
from music_sync.store import Store


def track(side, n):
    return Track(f"{side}{n}", f"Song {n}", "Performer", f"USABC26{n:05d}", 198000, False, "Album")


class Catalog:
    def __init__(self, side):
        self.account = self.side = side
        self.items = {LIKES: []}
        self.playlists = {}
        self.writes = []
        self.requests = []
        self.searches = []
        self.behavior = "success"
        self.versions = False
        self.library_error = None
        self.before = None

    def populate(self, key, tracks, name="", public=False):
        self.items[key] = [track(self.side, n) for n in tracks]
        if key != LIKES:
            self.playlists[key] = Playlist(key, name or key, "v1" if self.versions else "", public)

    async def library(self):
        if self.library_error:
            raise self.library_error
        return Library(self.account, list(self.playlists.values()), list(self.items[LIKES]), [])

    async def tracks(self, playlist_id):
        self.requests.append(playlist_id)
        return list(self.items[playlist_id])

    async def search(self, song):
        self.searches.append(song.id)
        if song.isrc.endswith("99999"):
            return []
        return [track(self.side, int(song.isrc[-5:]))]

    async def check_new(self, name):
        if self.behavior == "late-playlist":
            self.populate("manual", [21], name)
        if any(p.name == name for p in self.playlists.values()):
            raise Rejected("Another playlist appeared")

    async def create(self, name):
        key = self.side + str(len(self.playlists))
        self.writes.append(("create", name))
        self.populate(key, [], name)
        if self.behavior == "create-timeout":
            raise SyncError("Playlist timeout")
        return key

    async def add(self, playlist_id, ids):
        assert len(ids) <= 25
        self.writes.append((playlist_id, ids))
        if self.before:
            await self.before()
        if self.behavior == "reject":
            raise Rejected("Not accepted")
        if self.behavior == "delay":
            return
        songs = [track(self.side, int(i.removeprefix(self.side))) for i in ids]
        if playlist_id == LIKES:
            self.items[playlist_id][:0] = reversed(songs)
        else:
            self.items[playlist_id].extend(songs)
        if playlist_id in self.playlists and self.versions:
            p = self.playlists[playlist_id]
            self.playlists[playlist_id] = replace(p, version=p.version + "x")
        if self.behavior == "timeout":
            raise SyncError("Lost response")
        if self.behavior == "crash":
            raise asyncio.CancelledError

    def codes(self, key):
        return [int(t.isrc[-5:]) for t in self.items[key]]


class Service:
    def __init__(self, path):
        self.sp = Catalog("spotify")
        self.am = Catalog("apple")
        self.path = path
        self.connected = True
        self.restart()

    def restart(self):
        if hasattr(self, "db"):
            self.db.close()
        self.db = Store(self.path)
        self.runner = Runner(self.db, self.connect)

    async def connect(self, favorite_id):
        return {"spotify": self.sp, "apple": self.am}, lambda: self.connected

    async def run(self, action, **kwargs):
        self.runner.start(action, **kwargs)
        await self.runner.job

    async def enable(self, exclude=()):
        await self.run("preview")
        assert self.runner.preview, self.runner.error
        selected = [p["key"] for p in self.runner.report["lists"] if p["key"] not in exclude]
        await self.run("enable", preview=self.runner.preview, selected=selected)


@pytest.fixture
def svc(tmp_path):
    service = Service(tmp_path / "state.sqlite")
    yield service
    service.db.close()


async def test_match_union_then_only_new_additions_both_directions(svc):
    a, b = svc.sp, svc.am
    a.populate(LIKES, [1, 2, 3, 3])
    b.populate(LIKES, [2, 4, 5])
    a.populate("a", [1, 2, 3, 3], "Road")
    b.populate("b", [3, 4, 5], " ROAD ")
    a.populate("s", [6, 7], "Sunday")
    b.populate("i", [8, 9], "Night")
    await svc.run("preview")
    assert not a.writes and not b.writes
    assert len(svc.runner.report["proposed"]) == 12
    await svc.run(
        "enable",
        preview=svc.runner.preview,
        selected=[p["key"] for p in svc.runner.report["lists"]],
    )
    assert svc.runner.enabled and not svc.runner.error
    assert svc.db.get("last")["confirmed"] == 12
    assert a.codes(LIKES) == [4, 5, 1, 2, 3, 3]
    assert b.codes(LIKES) == [1, 3, 2, 4, 5]
    assert a.codes("a") == [1, 2, 3, 3, 4, 5] and b.codes("b") == [3, 4, 5, 1, 2]
    assert a.codes("spotify2") == [8, 9] and b.codes("apple2") == [6, 7]
    assert not svc.runner.status()["pending"]
    n = len(a.writes) + len(b.writes)
    svc.restart()
    await svc.run("sync")
    assert not svc.runner.error
    assert len(a.writes) + len(b.writes) == n
    a.items["a"].pop(0)
    b.items[LIKES].pop(0)
    b.items[LIKES].insert(0, track("apple", 10))
    a.items["a"].append(track("spotify", 11))
    b.items["b"].append(track("apple", 12))
    b.playlists["b"] = Playlist("b", "Sunday renamed")
    await svc.run("sync")
    assert a.codes("a") == [2, 3, 3, 4, 5, 11, 12]
    assert b.codes("b") == [3, 4, 5, 1, 2, 12, 11]
    assert a.codes(LIKES)[0] == 10
    assert 1 in a.codes(LIKES) and 1 not in b.codes(LIKES)
    assert len(a.writes) + len(b.writes) == n + 3


async def test_apple_stars_are_individually_journaled_and_resumed_in_order(svc):
    svc.sp.populate(LIKES, [1, 2, 3])
    svc.sp.populate("run", [1, 2, 3], "Running")

    async def reject_second():
        if len(svc.am.writes) == 2:
            svc.am.behavior = "reject"

    svc.am.before = reject_second
    await svc.enable()
    assert svc.runner.error == "Not accepted"
    assert svc.am.writes == [(LIKES, ["apple3"]), (LIKES, ["apple2"])]
    assert svc.runner.status()["pending"] == 1
    svc.am.before = None
    svc.am.behavior = "success"
    svc.restart()
    await svc.run("sync")
    assert not svc.runner.error
    assert svc.am.codes(LIKES) == [1, 2, 3]
    assert svc.am.writes[2:4] == [(LIKES, ["apple2"]), (LIKES, ["apple1"])]
    assert svc.am.writes[-1] == ("apple0", ["apple1", "apple2", "apple3"])
    assert svc.runner.status()["pending"] == 0


async def test_one_delayed_favorite_cannot_block_or_duplicate_other_stars(svc):
    svc.sp.populate(LIKES, [1, 2, 3])

    async def lose_reply():
        raise SyncError("No reply")

    svc.am.before = lose_reply
    await svc.enable()
    assert svc.am.writes == [(LIKES, ["apple3"])]
    svc.am.before = None
    svc.restart()
    await svc.run("sync")
    assert svc.am.codes(LIKES) == [1, 2]
    assert svc.runner.report["lists"][0]["held"]
    assert svc.runner.status()["pending"] == 1
    assert ("spotify", "id:spotify3") not in svc.db.known(svc.db.get("account"), LIKES)
    await svc.run("sync")
    assert len(svc.am.writes) == 3
    svc.am.items[LIKES].append(track("apple", 3))
    await svc.run("sync")
    assert not svc.runner.status()["pending"] and len(svc.am.writes) == 3
    assert ("spotify", "id:spotify3") in svc.db.known(svc.db.get("account"), LIKES)


async def interrupted_star(svc):
    svc.sp.populate(LIKES, [1, 2])
    svc.am.populate(LIKES, [2])

    async def lost():
        raise SyncError("No reply")

    svc.am.before = lost
    await svc.enable()
    assert svc.runner.status()["pending"] == 1
    svc.am.before = None
    svc.am.missing_favorite = AsyncMock(return_value=True)


def age_intent(svc, seconds=600):
    with svc.db.db:
        svc.db.db.execute("UPDATE pending SET started=started-?", (seconds,))


async def test_favorite_recovery_requires_a_fresh_negative_and_rechecks_before_writing(svc):
    await interrupted_star(svc)
    await svc.run("sync")
    svc.am.missing_favorite.assert_not_awaited()
    age_intent(svc)
    svc.am.missing_favorite.return_value = False
    await svc.run("sync")
    assert len(svc.am.writes) == 1 and svc.runner.status()["pending"] == 1
    svc.am.missing_favorite.return_value = True
    await svc.run("sync")
    assert svc.am.codes(LIKES) == [1, 2] and not svc.runner.status()["pending"]
    assert svc.runner.status()["last"]["confirmed"] == 1
    svc.am.items[LIKES].pop(0)
    await svc.run("sync")
    assert svc.am.codes(LIKES) == [2] and len(svc.am.writes) == 2


@pytest.mark.parametrize("scenario", ["unliked", "different", "old", "no-control", "disabled"])
async def test_never_resubmit_a_stale_or_unapproved_favorite(svc, scenario):
    await interrupted_star(svc)
    age_intent(svc, 90000 if scenario == "old" else 600)
    if scenario == "unliked":
        svc.sp.populate(LIKES, [2])
    if scenario == "different":
        svc.sp.items[LIKES][0] = replace(svc.sp.items[LIKES][0], isrc="USXYZ2300321")
    if scenario == "no-control":
        svc.am.populate(LIKES, [])
    if scenario == "disabled":
        svc.runner.start("pause")
        await svc.run("preview")
    else:
        await svc.run("sync")
    svc.am.missing_favorite.assert_not_awaited()
    assert len(svc.am.writes) == 1 and svc.runner.status()["pending"] == 1


async def test_acknowledged_but_delayed_favorite_stays_held(svc):
    svc.sp.populate(LIKES, [1, 2])
    svc.am.populate(LIKES, [2])
    svc.am.behavior = "delay"
    await svc.enable()
    svc.am.missing_favorite = AsyncMock(return_value=True)
    age_intent(svc)
    await svc.run("sync")
    svc.am.missing_favorite.assert_not_awaited()
    assert len(svc.am.writes) == 1 and svc.runner.status()["pending"] == 1


async def test_interrupted_favorite_is_retried_at_most_once_even_after_restart(svc):
    await interrupted_star(svc)
    age_intent(svc)

    async def lose_again():
        raise SyncError("No reply")

    svc.am.before = lose_again
    await svc.run("sync")
    svc.am.before = None
    svc.restart()
    await svc.run("sync")
    assert svc.runner.status()["pending"] == 1 and len(svc.am.writes) == 2
    assert svc.am.missing_favorite.await_count == 1


async def test_favorite_arriving_during_recheck_is_not_posted(svc):
    await interrupted_star(svc)
    age_intent(svc)

    async def arrive(target, control):
        svc.am.populate(LIKES, [1, 2])
        return True

    svc.am.missing_favorite = arrive
    await svc.run("sync")
    assert not svc.runner.status()["pending"] and len(svc.am.writes) == 1


async def test_large_sets_batch_caching_and_held_items(svc):
    svc.am.populate(LIKES, [*range(71), 99999])
    svc.am.populate("run", [*range(71), 99999], "Running")
    svc.am.items[LIKES].append(Track("x", "Voice memo", "Home", available=False))
    await svc.enable()
    assert not svc.runner.error
    assert svc.sp.codes(LIKES) == list(range(71))
    assert svc.sp.codes("spotify0") == list(range(71))
    assert len(svc.sp.searches) == 72
    assert len(svc.runner.report["skipped"]) == 3
    n = len(svc.sp.writes)
    await svc.run("sync")
    assert len(svc.sp.writes) == n and len(svc.sp.searches) == 72


async def test_excludes_ambiguous_names_public_and_opted_out(svc):
    svc.sp.populate("one", [1], "Mix")
    svc.sp.populate("two", [2], "mix ")
    svc.am.populate("three", [3], "Mix")
    svc.am.populate("four", [4], "Public", public=True)
    svc.sp.populate("five", [5], "Other")
    await svc.enable(exclude=("apple:four", "spotify:five"))
    assert not svc.am.writes and not svc.sp.writes
    assert any("duplicate" in w for w in svc.runner.report["warnings"])
    svc.sp.populate("new", [6], "Private after activation")
    svc.sp.populate("newpub", [7], "Public after activation", public=True)
    await svc.run("sync")
    assert svc.am.codes("apple2") == [6]
    assert len(svc.am.playlists) == 3
    assert any("sharing" in w for w in svc.runner.report["warnings"])


async def test_deleted_link_not_recreated_or_assigned_by_name(svc):
    svc.am.populate("m", [1], "Playlist")
    await svc.enable()
    original = svc.sp.playlists.pop("spotify0")
    svc.sp.populate("another", [44], original.name)
    await svc.run("sync")
    assert svc.am.codes("m") == [1]
    assert svc.sp.codes("another") == [44]
    assert "missing" in svc.runner.report["warnings"][0]


async def test_late_manual_playlist_and_new_pair_after_restart(svc):
    svc.sp.populate("source", [1], "Driving")
    svc.am.behavior = "late-playlist"
    await svc.enable()
    assert "appeared" in svc.runner.error
    assert not svc.am.writes and not svc.sp.writes
    assert not svc.runner.status()["pending"]
    svc.restart()
    svc.am.behavior = "success"
    await svc.run("sync")
    assert not svc.runner.error
    assert svc.am.codes("manual") == [21, 1]
    assert svc.sp.codes("source") == [1, 21]
    assert len(svc.am.playlists) == 1


async def test_skipped_apple_playlist_remains_excluded_when_it_gets_a_spotify_peer(svc):
    svc.am.populate("m", [22], "New playlist")
    await svc.enable(exclude=["apple:m"])
    svc.sp.populate("new", [23], "New Playlist")
    svc.restart()
    await svc.run("sync")
    assert not svc.sp.writes and not svc.am.writes
    svc.runner.start("pause")
    await svc.run("preview")
    paired = svc.runner.report["lists"][1]
    assert paired["key"] == "spotify:new"
    assert "apple:m" in paired["ids"] and "apple:m" in svc.runner.status()["excluded_ids"]


async def test_confirmation_rechecks_scope_and_fingerprint(svc):
    svc.am.populate(LIKES, [1])
    await svc.run("preview")
    with pytest.raises(SyncError):
        svc.runner.start("enable", preview="stale", selected=[LIKES])
    with pytest.raises(SyncError):
        svc.runner.start("enable", preview=svc.runner.preview, selected=["unknown"])
    svc.sp.populate(LIKES, [2])
    first = svc.runner.preview
    await svc.run("enable", preview=first, selected=[LIKES])
    assert svc.runner.preview != first and "changed" in svc.runner.error
    assert not svc.sp.writes and not svc.am.writes
    await svc.run("enable", preview=svc.runner.preview, selected=[LIKES])
    assert svc.runner.enabled and not svc.runner.error
    svc.am.account = "different"
    svc.am.populate(LIKES, [3])
    await svc.run("sync")
    assert not svc.runner.enabled
    assert 3 not in svc.sp.codes(LIKES)


@pytest.mark.parametrize("behavior", ["delay", "timeout", "reject", "crash"])
async def test_no_double_post_on_ambiguous_outcome_including_process_restart(svc, behavior):
    svc.am.populate("mine", [19], "Beach")
    svc.sp.behavior = behavior
    if behavior == "crash":
        with pytest.raises(asyncio.CancelledError):
            await svc.enable()
    else:
        await svc.enable()
    svc.restart()
    expected = 0 if behavior == "reject" else 1
    assert svc.runner.status()["pending"] == expected
    svc.sp.behavior = "success"
    await svc.run("sync")
    assert not svc.runner.error
    if behavior == "delay":
        assert svc.runner.status()["pending"] == 1
        svc.sp.populate("spotify0", [19], "Beach")
        await svc.run("sync")
    assert svc.sp.codes("spotify0") == [19]
    assert len(svc.sp.writes) == (3 if behavior == "reject" else 2)
    assert svc.runner.status()["pending"] == 0


async def test_unconfirmed_playlist_creation_never_repeated(svc):
    svc.am.populate("m", [7], "Rain")
    svc.sp.behavior = "create-timeout"
    await svc.enable()
    svc.restart()
    svc.sp.behavior = "success"
    await svc.run("sync")
    assert svc.runner.status()["pending"] == 1
    assert svc.sp.writes == [("create", "Rain")]
    assert any("Check whether" in w for w in svc.runner.report["warnings"])
    with pytest.raises(SyncError):
        svc.runner.start("recover", preview="unknown")
    svc.runner.start("pause")
    await svc.run("preview")
    assert svc.runner.status()["pending"] == 1
    await svc.run("recover", preview=svc.runner.preview)
    assert svc.runner.preview and not svc.runner.enabled
    assert svc.runner.status()["pending"] == 0
    assert svc.sp.writes == [("create", "Rain")]
    await svc.run(
        "enable",
        preview=svc.runner.preview,
        selected=[p["key"] for p in svc.runner.report["lists"]],
    )
    assert svc.sp.codes("spotify0") == [7]
    assert len(svc.sp.writes) == 2


async def test_error_in_second_service_blocks_all_writes_and_redacts(svc):
    svc.sp.populate(LIKES, [42])
    svc.am.library_error = ValueError("private token")
    await svc.run("preview")
    assert svc.runner.error and "private token" not in svc.runner.error
    assert not svc.runner.enabled and not svc.sp.writes and not svc.am.writes


async def test_switch_visibility_held_until_review(svc):
    svc.am.populate("1", [1], "Orchard")
    svc.sp.populate("s", [], "Orchard")
    await svc.enable()
    svc.sp.playlists["s"] = replace(svc.sp.playlists["s"], public=True)
    svc.am.populate("1", [1, 2], "Orchard")
    await svc.run("sync")
    assert svc.sp.codes("s") == [1]
    svc.runner.start("pause")
    await svc.enable()
    assert svc.sp.codes("s") == [1, 2]


async def test_clock_prevents_overlap_and_pause_is_persistent(svc):
    assert INTERVAL == 900
    svc.sp.populate(LIKES, [*range(30)])
    svc.sp.versions = True
    await svc.run("preview")
    busy, resume = asyncio.Event(), asyncio.Event()

    async def block():
        busy.set()
        await resume.wait()

    svc.am.before = block
    svc.runner.start("enable", preview=svc.runner.preview, selected=[LIKES])
    await asyncio.wait_for(busy.wait(), timeout=2)
    with pytest.raises(SyncError, match="already running"):
        svc.runner.start("sync")
    svc.runner.start("pause")
    resume.set()
    await svc.runner.job
    assert len(svc.am.writes) == 1
    svc.restart()
    assert not svc.runner.enabled
    with pytest.raises(SyncError, match="Review"):
        svc.runner.start("sync")
    await svc.enable()
    assert len(svc.am.items[LIKES]) == 30
    svc.runner.interval = 0.05
    svc.runner.timer = asyncio.create_task(svc.runner.run_forever())
    await asyncio.sleep(0)
    svc.runner.next_at = 0
    svc.runner.wake.set()
    svc.am.populate(LIKES, [30, *range(30)])
    finished = asyncio.Event()

    async def observe_write():
        finished.set()

    svc.sp.before = observe_write
    await asyncio.wait_for(finished.wait(), 2)
    await svc.runner.job
    assert 30 in svc.sp.codes(LIKES)
    await svc.runner.shutdown()


async def test_interactive_selection_and_offline_guard(svc):
    svc.am.library_error = FavoritesRequired((Playlist("p.foo", "Musique"),))
    await svc.run("preview")
    assert svc.runner.choices == [{"id": "p.foo", "name": "Musique"}]
    with pytest.raises(SyncError):
        svc.runner.start("preview", favorite_id="bogus")
    svc.am.library_error = None
    await svc.run("preview", favorite_id="p.foo")
    assert svc.db.get("favorite_id") == "p.foo"
    svc.connected = False
    await svc.run("enable", preview=svc.runner.preview, selected=[LIKES])
    assert not svc.runner.enabled and "changed" in svc.runner.error


async def test_snapshots_cache_and_unchanged_songs_do_not_requery(svc):
    svc.sp.versions = True
    svc.sp.populate("s", [1], "Road")
    svc.am.populate("a", [1], "Road")
    await svc.enable()
    count = len(svc.sp.requests)
    await svc.run("sync")
    assert len(svc.sp.requests) == count
    assert not svc.am.searches and not svc.sp.searches


async def test_explicit_edition_mismatch_not_matched(svc):
    original = track("spotify", 1)
    different = replace(original, id="a", explicit=True)
    assert not choose(original, [different])[0]
    another = replace(original, id="b", isrc="", duration_ms=original.duration_ms + 1200)
    assert choose(original, [another])[0] == another
    assert not choose(original, [another, replace(another, id="c")])[0]
    assert not Index([another, replace(another, id="c")]).resolve(original)
    assert Index([another, original]).resolve(original) == original
    assert not choose(original, [replace(another, title="Song 1 (live)")])[0]
    assert not choose(original, [replace(another, duration_ms=210000)])[0]
    assert not choose(original, [replace(another, isrc="USABC2600099")])[0]
    assert (
        choose(original, [replace(original, id="z", album="Later"), replace(original, id="a")])[
            0
        ].id
        == "a"
    )


async def test_read_only_preview_has_no_ledger_side_effects(svc):
    svc.am.populate(LIKES, [1, 2])
    svc.sp.populate(LIKES, [1])
    providers, _ = await svc.connect("")
    plan = await Engine(svc.db, providers).scan()
    assert not svc.db.known(plan.account, LIKES)
    assert not svc.db.get("enabled") and not svc.db.get("pairs")
