"""Mock the pinned Music Assistant provider boundary, including its retry wrapper."""

from contextlib import asynccontextmanager
from functools import wraps
from unittest.mock import AsyncMock, Mock, call

import pytest
from aiohttp import ClientResponseError

from music_sync.model import LIKES, Playlist, Rejected, SyncError, Track
from music_sync.spotify import Spotify

SONG = {
    "id": "a1",
    "name": "Train",
    "artists": [{"name": "First"}, {"name": "Guest"}],
    "external_ids": {"isrc": "us-abc-21-12345"},
    "duration_ms": 231000,
    "explicit": False,
    "album": {"name": "Music"},
    "type": "track",
}
TRACK = Track("a1", "Train", "First", "USABC2112345", 231000, False, "Music")
OWN = {
    "id": "one",
    "name": "For me",
    "owner": {"id": "user", "display_name": "Name"},
    "collaborative": False,
    "public": False,
    "snapshot_id": "v1",
}
EMPTY = {"items": [], "total": 0}
ONE = {"items": [OWN], "total": 1}


class MockProvider:
    instance_id = "spotify-test"
    account_id = "user"
    available = True

    def __init__(self, *responses):
        self._get_data = AsyncMock(side_effect=responses or [ONE, EMPTY])
        self._put_data = AsyncMock()
        self.post_once = AsyncMock()
        self.throttler = Mock(acquire=self.acquire)
        self.active = False

    @asynccontextmanager
    async def acquire(self):
        self.active = True
        try:
            yield
        finally:
            self.active = False

    async def post(self, endpoint, data=None, want_result=True, **kwargs):
        assert self.active
        return await self.post_once(endpoint, data=data, **kwargs)

    @wraps(post)
    async def _post_data(self, *args, **kwargs):
        pytest.fail("A retried POST could create duplicate songs or playlists.")


async def test_account_and_owned_playlists_only():
    rows = [
        OWN,
        OWN | {"id": "two", "owner": {"id": "other", "display_name": "Name"}},
        OWN | {"id": "three", "collaborative": True},
        OWN | {"id": "four", "public": None},
        OWN | {"id": "five", "public": True},
        OWN | {"id": "six", "owner": None},
        None,
    ]
    provider = MockProvider(
        {"items": rows, "total": len(rows)},
        {"items": [{"track": SONG}], "total": 1},
    )
    client = Spotify(provider)
    library = await client.library()
    assert library.account == "spotify-test:user"
    assert library.likes == [TRACK]
    assert library.playlists == [
        Playlist("one", "For me", "v1"),
        Playlist("four", "For me", "v1", public=True),
        Playlist("five", "For me", "v1", public=True),
    ]
    assert library.warnings
    for key in ["two", "three", "six", "../playlists/mine"]:
        with pytest.raises(Rejected):
            await client.add(key, ["abc"])
    provider.post_once.assert_not_awaited()


async def test_pagination_both_wrappers_and_tombstones():
    rows = [
        {"item": SONG},
        {"track": SONG},
        None,
        {"item": None},
        {"item": SONG, "is_local": True},
        {"item": SONG | {"is_local": True}},
        {"item": SONG | {"is_playable": False}},
        {"item": SONG | {"type": "episode"}},
        {"item": SONG | {"restrictions": {"reason": "market"}}},
        {"item": SONG | {"artists": [None]}},
    ]
    provider = MockProvider(
        ONE,
        EMPTY,
        {"items": rows[:3], "total": 10, "next": "https://other.invalid/?offset=3"},
        {"items": rows[3:], "total": 10, "offset": 3, "next": None},
        OWN,
    )
    client = Spotify(provider)
    await client.library()
    tracks = await client.tracks("one")
    assert tracks[:2] == [TRACK, TRACK]
    assert len(tracks) == 10
    assert all(not track.available for track in tracks[2:])
    assert tracks[2].id != tracks[3].id
    calls = provider._get_data.await_args_list
    assert all(c.kwargs["use_global_session"] for c in calls)
    assert calls[2:4] == [
        call(
            "playlists/one/items",
            use_global_session=True,
            offset=offset,
            limit=50,
            additional_types="track,episode",
        )
        for offset in (0, 3)
    ]
    assert calls[-1].args == ("playlists/one",)


@pytest.mark.parametrize(
    "pages",
    [
        [{"items": [], "total": 1}],
        [{"items": [OWN], "total": 2, "next": None}],
        [{"items": [], "total": -1}],
        [{"items": [OWN], "total": 0}],
        [{"items": [OWN, OWN], "total": 2}],
        [{"items": [OWN], "total": 2}, {"items": [OWN], "total": 2, "offset": 0}],
        [{"items": [OWN], "total": 2}, {"items": [OWN], "total": 3, "offset": 1}],
        [{"items": []}],
        [{"total": 0}],
        [{}],
        [None],
    ],
)
async def test_malformed_or_partial_scan_never_enables_writes(pages):
    provider = MockProvider(ONE, EMPTY, *pages)
    client = Spotify(provider)
    await client.library()
    with pytest.raises(SyncError):
        await client.library()
    with pytest.raises(Rejected):
        await client.add(LIKES, ["a"])
    provider._put_data.assert_not_awaited()


async def test_isrc_search_and_fallback_exclude_mismatches():
    conflict = SONG | {"external_ids": {"isrc": "USAAA2311111"}}
    missing = SONG | {"id": "b2", "external_ids": None}
    unavailable = SONG | {"is_playable": False}
    provider = MockProvider(
        {"tracks": {"items": [None, SONG, conflict, unavailable]}},
        {"tracks": {"items": [unavailable]}},
        {"tracks": {"items": [conflict, missing]}},
        {"tracks": {"items": [SONG]}},
    )
    client = Spotify(provider)
    assert await client.search(TRACK) == [TRACK]
    assert [t.id for t in await client.search(TRACK)] == ["b2"]
    assert await client.search(Track("other", "Train", "First")) == [TRACK]
    assert not await client.search(Track("other", "Train", "First", available=False))
    isrc = call("search", use_global_session=True, q="isrc:USABC2112345", type="track", limit=10)
    title = call(
        "search", use_global_session=True, q='track:"Train" artist:"First"', type="track", limit=10
    )
    assert provider._get_data.await_args_list == [isrc, isrc, title, title]


async def test_create_private_and_append_in_order_with_shared_session():
    provider = MockProvider(EMPTY, EMPTY, OWN, OWN | {"snapshot_id": "v2"})
    provider.post_once.side_effect = [
        OWN | {"owner": {"id": "bad-creation-response"}},
        {"snapshot_id": "v2"},
        {"snapshot_id": "v3"},
    ]
    client = Spotify(provider)
    await client.library()
    assert await client.create("For me") == "one"
    await client.add("one", ["x", "y", "x"])
    await client.add("one", ["z"])
    await client.add(LIKES, ["x", "x", "z"])
    assert provider.post_once.await_args_list == [
        call("me/playlists", data={"name": "For me", "public": False}, use_global_session=True),
        call(
            "playlists/one/items",
            data={"uris": ["spotify:track:x", "spotify:track:y"]},
            use_global_session=True,
        ),
        call("playlists/one/items", data={"uris": ["spotify:track:z"]}, use_global_session=True),
    ]
    provider._put_data.assert_awaited_once_with(
        "me/library", uris="spotify:track:x,spotify:track:z", use_global_session=True
    )
    assert not provider.active


@pytest.mark.parametrize(
    "change",
    [
        {"id": "different"},
        {"snapshot_id": "v2"},
        {"public": None},
        {"public": True},
        {"owner": {"id": "other"}},
        {"collaborative": True},
    ],
)
async def test_check_playlist_after_read_and_before_append(change):
    provider = MockProvider(ONE, EMPTY, EMPTY, OWN | change, OWN | change)
    client = Spotify(provider)
    await client.library()
    with pytest.raises(SyncError):
        await client.tracks("one")
    with pytest.raises(Rejected):
        await client.add("one", ["x"])
    provider.post_once.assert_not_awaited()


async def test_invalid_batches_and_account_changes_rejected():
    provider = MockProvider()
    client = Spotify(provider)
    await client.library()
    for ids in (["a,b"], ["spotify:artist:x"], ["a"] * 26):
        with pytest.raises(Rejected):
            await client.add(LIKES, ids)
    provider.account_id = "other"
    with pytest.raises(Rejected):
        await client.add(LIKES, ["x"])
    with pytest.raises(Rejected):
        await client.create("private")
    provider._put_data.assert_not_awaited()
    provider.post_once.assert_not_awaited()


@pytest.mark.parametrize(
    ("err", "rejected"),
    [
        (TimeoutError("secret"), False),
        (ClientResponseError(None, (), status=502), False),
        (ClientResponseError(None, (), status=403), True),
    ],
)
async def test_post_failed_once_without_leaking_provider_error(err, rejected):
    provider = MockProvider()
    client = Spotify(provider)
    await client.library()
    provider.post_once.side_effect = err
    with pytest.raises(SyncError) as info:
        await client.create("private")
    assert isinstance(info.value, Rejected) is rejected
    assert "secret" not in str(info.value)
    provider.post_once.assert_awaited_once()


async def test_429_honors_across_all_ma_callers_without_repeating_post():
    class RateLimited(Exception):
        translation_key = "rate_limited"
        backoff_time = 300

    provider = MockProvider()
    client = Spotify(provider)
    await client.library()
    provider.post_once.side_effect = RateLimited()
    with pytest.raises(Rejected):
        await client.create("private")
    provider.throttler.set_cooldown.assert_called_once_with(300)
    provider.post_once.assert_awaited_once()


async def test_malformed_creation_is_uncertain_and_future_adapter_fails_closed():
    provider = MockProvider()
    client = Spotify(provider)
    await client.library()
    provider.post_once.return_value = {"id": "new", "public": True}
    with pytest.raises(SyncError) as info:
        await client.create("private")
    assert not isinstance(info.value, Rejected)
    with pytest.raises(Rejected):
        await client.add("new", ["x"])
    provider._post_data = AsyncMock()
    with pytest.raises(Rejected):
        await client.create("private")
    provider._post_data.assert_not_awaited()


async def test_unloaded_provider_cannot_write_after_a_scan():
    provider = MockProvider()
    client = Spotify(provider)
    await client.library()
    provider.available = False
    with pytest.raises(Rejected):
        await client.add(LIKES, ["x"])
    with pytest.raises(Rejected):
        await client.create("private")
    provider._put_data.assert_not_awaited()
    provider.post_once.assert_not_awaited()


async def test_snapshot_supplied_by_detail_when_absent_from_listing():
    summary = {"items": [OWN | {"snapshot_id": None}], "total": 1}
    provider = MockProvider(summary, EMPTY, EMPTY, OWN, OWN | {"snapshot_id": "v2"})
    client = Spotify(provider)
    await client.library()
    assert await client.tracks("one") == []
    with pytest.raises(Rejected):
        await client.add("one", ["x"])
    provider.post_once.assert_not_awaited()


async def test_malformed_append_response_requires_review():
    provider = MockProvider(ONE, EMPTY, OWN)
    provider.post_once.return_value = {}
    client = Spotify(provider)
    await client.library()
    with pytest.raises(SyncError) as info:
        await client.add("one", ["x"])
    assert not isinstance(info.value, Rejected)
    provider.post_once.assert_awaited_once()


@pytest.mark.parametrize("missing", [0, 26, 49, 50, 53, 58, None])
async def test_sparse_playlist_directory_checks_each_range_without_overlap(missing):
    provider = MockProvider()
    calls = []

    async def page(path, *, offset, limit, **kwargs):
        if path == "me/tracks":
            return EMPTY
        assert path == "me/playlists"
        calls.append((offset, limit))
        end = min(59, offset + limit)
        items = [
            OWN | {"id": f"p{n}", "name": f"List {n}"}
            for n in range(offset, end)
            if n != missing and not (missing is None and n == 54 and limit == 50)
        ]
        return {
            "items": items,
            "total": 59,
            "offset": offset,
            "limit": limit,
            "next": f"https://other.invalid/?offset={end}" if end < 59 else None,
        }

    provider._get_data = AsyncMock(side_effect=page)
    library = await Spotify(provider).library()
    assert [p.id for p in library.playlists] == [f"p{n}" for n in range(59) if n != missing]
    assert (50, 50) in calls
    if missing is not None:
        assert (missing, 1) in calls
        assert len(library.warnings) == 1 and "unavailable" in library.warnings[0]
    else:
        assert not library.warnings
    assert len(calls) <= 15
    provider.post_once.assert_not_awaited()


@pytest.mark.parametrize(
    "delta",
    [
        {"total": 3},
        {"offset": 1},
        {"next": None},
        {"next": "https://other.invalid/?offset=2"},
        {"items": [OWN | {"snapshot_id": "v2"}]},
        {"items": []},
    ],
)
async def test_sparse_playlist_scan_requires_consistent_rechecks(delta):
    provider = MockProvider(
        ONE,
        EMPTY,
        {"items": [OWN], "total": 2, "offset": 0, "limit": 50, "next": None},
        {"items": [OWN], "total": 2, "offset": 0, "limit": 1, "next": "?offset=1"} | delta,
        {"items": [], "total": 2, "offset": 1, "limit": 1, "next": None},
        EMPTY,
    )
    client = Spotify(provider)
    await client.library()
    with pytest.raises(SyncError):
        await client.library()
    with pytest.raises(Rejected):
        await client.add(LIKES, ["a"])


async def test_short_song_pages_still_block_writes():
    provider = MockProvider(
        ONE, {"items": [{"track": SONG}], "total": 2, "offset": 0, "limit": 50, "next": None}
    )
    client = Spotify(provider)
    with pytest.raises(SyncError, match="Liked Songs"):
        await client.library()
    with pytest.raises(Rejected):
        await client.add(LIKES, ["a"])


@pytest.mark.parametrize("repeat", [0, 54, 57])
async def test_sparse_page_recycles_existing_id_without_adding_a_duplicate(repeat):
    def entry(n):
        return OWN | {"id": f"p{n}", "name": f"Playlist {n}"}

    async def page(path, *, offset, limit, **kwargs):
        if path == "me/tracks":
            return EMPTY
        end = min(59, offset + limit)
        items = [entry(n) for n in range(offset, min(end, 58))]
        if end == 59 and limit != 50:
            items.append(entry(repeat))
        return {
            "items": items,
            "total": 59,
            "offset": offset,
            "limit": limit,
            "next": f"?offset={end}" if end < 59 else None,
        }

    provider = MockProvider()
    provider._get_data = AsyncMock(side_effect=page)
    lib = await Spotify(provider).library()
    assert [p.id for p in lib.playlists] == [f"p{n}" for n in range(58)]
    assert lib.warnings == ["1 Spotify playlist entry was unavailable after rechecking."]


async def test_sparse_recheck_changed_underneath_us():
    short = {"items": [OWN], "limit": 50, "offset": 0, "total": 2, "next": None}
    provider = MockProvider(
        short,
        {**short, "limit": 1, "next": "?offset=1"},
        {**short, "limit": 1, "offset": 1},
        {**short, "items": [OWN | {"public": True}]},
    )
    with pytest.raises(SyncError, match="changed"):
        await Spotify(provider).library()
