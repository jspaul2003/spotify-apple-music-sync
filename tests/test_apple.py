"""Apple Music contract examples, with no credentials or live library mutations."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from aiohttp import ClientResponseError, ContentTypeError

from music_sync.apple import Apple, FavoritesRequired
from music_sync.model import LIKES, Playlist, Rejected, SyncError, Track

PLAYLISTS = "me/library/playlists"
FAVORITES = PLAYLISTS + "/p.star/tracks"
CODE = "USABC2600001"


def playlist(id_="p.star", name="Favorite Songs", *, editable=False, **extra):
    return {
        "id": id_,
        "type": "library-playlists",
        "attributes": {"name": name, "canEdit": editable, "isPublic": False, **extra},
    }


def song(id_="913", code=CODE):
    return {
        "id": id_,
        "type": "songs",
        "attributes": {
            "name": "Echo",
            "artistName": "Ember",
            "albumName": "After Hours",
            "isrc": code,
            "contentRating": "clean",
            "durationInMillis": 210515,
            "playParams": {"id": id_, "kind": "song"},
        },
    }


def library_song(id_="913"):
    return {
        "id": "i.42",
        "type": "library-songs",
        "attributes": {"name": "Edited", "playParams": {"id": "i.42", "catalogId": id_}},
    }


def provider(*results):
    return SimpleNamespace(
        instance_id="apple_music--test",
        available=True,
        _storefront="gb",
        get_setup_value=Mock(return_value=1797193200),
        api_client=SimpleNamespace(
            get_data=AsyncMock(side_effect=results), post_data=AsyncMock(return_value=None)
        ),
    )


@pytest.fixture
async def connected():
    p = provider({"data": [playlist(), playlist("p.run", "Running", editable=True)]}, {"data": []})
    apple = Apple(p)
    await apple.library()
    return apple, p


async def test_tagged_favorites_can_be_localized_and_catalog_backed_playlists_keep_library_ids():
    own = playlist(
        "p.hike", "Hike", editable=True, hasCatalog=True, playParams={"globalId": "pl.u-7"}
    )
    shared = playlist("p.share", "Shared", editable=True, isCollaborative=True)
    unknown = playlist("p.unknown", "Unknown visibility", editable=True)
    del unknown["attributes"]["isPublic"]
    first = [playlist("p.mix", "Favorites Mix", inFavorites=True), own, shared]
    fav = playlist("p.star", "Mes morceaux favoris", tags=["favorited"])
    p = provider(
        {"data": first, "next": "/v1/me/library/playlists?offset=3", "meta": {"total": 6}},
        {"data": [fav, unknown, playlist("pl.bad", "Invalid", editable=True)]},
        {"data": [song()]},
    )
    lib = await Apple(p).library()
    assert lib.playlists == [
        Playlist("p.hike", "Hike"),
        Playlist("p.unknown", "Unknown visibility", public=True),
    ]
    assert lib.choices == (
        Playlist("p.mix", "Favorites Mix"),
        Playlist("p.star", "Mes morceaux favoris"),
    )
    assert lib.account == "apple_music--test:1797193200:p.star"
    assert lib.likes == [Track("913", "Echo", "Ember", CODE, 210515, False, "After Hours")]
    assert len(lib.warnings) == 2
    assert all(c == call("music_user_token_timestamp") for c in p.get_setup_value.call_args_list)
    assert p.api_client.get_data.await_args_list == [
        call(PLAYLISTS, limit=100, offset=0),
        call(PLAYLISTS, limit=100, offset=3),
        call(FAVORITES, limit=100, offset=0, include="catalog"),
    ]


@pytest.mark.parametrize(
    ("rows", "choice", "offered"),
    [
        ([], "", []),
        ([playlist(editable=True)], "", []),
        ([playlist("p.x", "Favorites Mix", inFavorites=True)], "", ["p.x"]),
        ([playlist(), playlist("p.xy", "Favourite Songs")], "", ["p.star", "p.xy"]),
        ([playlist(), playlist("p.not", "Other", editable=True)], "p.not", ["p.star"]),
        ([playlist()], "p.gone", ["p.star"]),
    ],
)
async def test_never_guess_or_silently_replace_a_lost_selection(rows, choice, offered):
    p = provider({"data": rows})
    client = Apple(p, favorite_id=choice)
    with pytest.raises(FavoritesRequired) as error:
        await client.library()
    assert [item.id for item in error.value.choices] == offered
    with pytest.raises(Rejected):
        await client.add(LIKES, ["300"])
    p.api_client.post_data.assert_not_awaited()


async def test_explicit_localized_playlist_and_known_empty_favorites():
    fav = playlist("p.local", "Canciones favoritas")
    p = provider(
        {"data": [fav]},
        {},  # MA returns an empty mapping for a paged 404
        {"data": [{**fav, "relationships": {"tracks": {"data": []}}}]},
    )
    lib = await Apple(p, "p.local").library()
    assert lib.likes == []
    assert lib.account.endswith(":p.local")
    p.api_client.get_data.assert_awaited_with(PLAYLISTS + "/p.local", include="tracks")


@pytest.mark.parametrize(
    "pages",
    [
        [{"data": [song()], "next": "?offset=1"}, {}],
        [{"data": [song()], "next": "?offset=1"}, {"data": []}],
        [{"data": [song()], "next": "https://[broken?offset=1"}],
        [{"data": [song()], "next": "?offset=0"}],
        [{"data": [song()], "meta": {"total": 2}}],
        [{"data": [], "next": "?offset=0"}],
        [{}, {"data": [playlist()]}],
        [{}, {"data": [{**playlist(), "relationships": {"tracks": {"data": [song()]}}}]}],
        [{"errors": [{"detail": "private request URL"}]}],
    ],
)
async def test_incomplete_scan_fails_closed(pages):
    p = provider({"data": [playlist()]}, *pages)
    with pytest.raises(SyncError, match="incomplete"):
        await Apple(p).library()
    p.api_client.post_data.assert_not_awaited()


async def test_order_duplicates_hydration_and_unsupported_tracks_are_preserved():
    nested = library_song()
    nested["relationships"] = {"catalog": {"data": [song()]}}
    upload = {"id": "i.user", "type": "library-songs", "attributes": {"name": "My demo"}}
    video = {"id": "913", "type": "music-videos", "attributes": {"name": "Film"}}
    withdrawn = song("916")
    del withdrawn["attributes"]["playParams"]
    p = provider(
        {"data": [nested, upload], "next": "/v1/me/library/playlists/p.star/tracks?offset=2"},
        {
            "data": [
                library_song("915"),
                video,
                None,
                library_song("915"),
                withdrawn,
                library_song("917"),
            ]
        },
        {"data": [song("915")]},
    )
    tracks = await Apple(p).tracks("p.star")
    assert [t.id for t in tracks] == [
        "913",
        "i.user",
        "915",
        "unsupported:913",
        "p.star:unavailable:4",
        "915",
        "916",
        "917",
    ]
    assert [t.available for t in tracks] == [True, False, True, False, False, True, False, False]
    assert tracks[0].title == "Echo"
    assert tracks[1].title == "My demo"
    p.api_client.get_data.assert_awaited_with("catalog/gb/songs", ids="915,917")


async def test_batches_recording_codes_groups_multiple_editions_and_resolves_storefront():
    sources = [Track(f"s{i}", "Echo", "Ember", f"USABC26{i:05}") for i in range(26)]
    editions = [song(str(100 + i), track.isrc) for i, track in enumerate(sources)]
    p = provider(
        {"data": [{"id": "br", "type": "storefronts"}]},
        {"data": [*reversed(editions[:25]), song("222", sources[0].isrc)]},
        {"data": editions[25:]},
    )
    p._storefront = None
    out = await Apple(p).search_many([*sources, Track("alias", "Echo", "Ember", sources[0].isrc)])
    assert [t.id for t in out["s0"]] == ["100", "222"]
    assert out["alias"] == out["s0"]
    assert [t.id for t in out["s25"]] == ["125"]
    assert p.api_client.get_data.await_args_list == [
        call("me/storefront"),
        call("catalog/br/songs", **{"filter[isrc]": ",".join(t.isrc for t in sources[:25])}),
        call("catalog/br/songs", **{"filter[isrc]": sources[25].isrc}),
    ]


async def test_text_fallback_excludes_mismatched_isrc_and_missing_songs():
    p = provider(
        {"data": []},
        {"results": {"songs": {"data": [song("4", "USABC2600002"), song("6", "")]}}},
        {"results": {}},
    )
    apple = Apple(p)
    assert [x.id for x in await apple.search(Track("x", "Echo", "Ember", CODE))] == ["6"]
    assert await apple.search(Track("y", "Missing", "Band")) == []
    assert await apple.search(Track("z", "Missing", "Band", available=False)) == []
    assert p.api_client.get_data.await_count == 3


async def test_add_uses_true_stars_and_private_creation_accepts_documented_empty_responses(
    connected,
):
    apple, p = connected
    p.api_client.get_data.side_effect = [
        {"data": [playlist("p.new", "New", editable=True)]},
        {"data": [playlist("p.run", "Running", editable=True)]},
    ]
    post = p.api_client.post_data
    post.side_effect = [
        ContentTypeError(None, (), status=202),
        {"data": [playlist("p.new", "New", editable=True)]},
        ContentTypeError(None, (), status=204),
        None,
    ]
    with pytest.raises(Rejected, match="one Apple Music favorite"):
        await apple.add(LIKES, ["2", "1"])
    await apple.add(LIKES, ["2", "2"])
    created = await apple.create("New")
    await apple.add(created, ["2", "2", "3"])
    await apple.add("p.run", ["4"])
    assert post.await_args_list == [
        call("me/favorites", **{"ids[songs]": "2"}),
        call(PLAYLISTS, data={"attributes": {"name": "New", "isPublic": False}}),
        call(
            PLAYLISTS + "/p.new/tracks",
            data={"data": [{"type": "songs", "id": "2"}, {"type": "songs", "id": "3"}]},
        ),
        call(PLAYLISTS + "/p.run/tracks", data={"data": [{"type": "songs", "id": "4"}]}),
    ]


async def test_unverified_target_bad_ids_overlarge_batch_and_account_change(connected):
    apple, p = connected
    for dest, ids in [
        ("p.star", ["1"]),
        ("p.unknown", ["1"]),
        ("p.run", ["i.library"]),
        (LIKES, ["1,2"]),
        (LIKES, [str(i + 1) for i in range(26)]),
    ]:
        with pytest.raises(Rejected):
            await apple.add(dest, ids)
    await apple.add("p.run", [])
    p.get_setup_value.return_value += 1
    with pytest.raises(Rejected):
        await apple.create("Stale")
    p.api_client.post_data.assert_not_awaited()


@pytest.mark.parametrize(
    "result",
    [
        TimeoutError("sensitive"),
        ContentTypeError(None, (), status=201, message="sensitive"),
        ClientResponseError(None, (), status=500, message="sensitive"),
        {"data": [playlist("p.oops", "New", editable=True, isPublic=True)]},
        {"data": [playlist("p.run", "Reused", editable=True)]},
        {"data": [playlist("p.oops", "Read only")]},
        {"errors": ["sensitive"]},
        None,
    ],
)
async def test_ambiguous_writes_are_not_repeated_or_reported_as_definitely_rejected(
    connected, result
):
    apple, p = connected
    p.api_client.post_data.side_effect = [result]
    with pytest.raises(SyncError) as error:
        await apple.create("New")
    assert not isinstance(error.value, Rejected)
    assert "sensitive" not in str(error.value)
    with pytest.raises(Rejected):
        await apple.add("p.oops", ["1"])
    p.api_client.post_data.assert_awaited_once()


@pytest.mark.parametrize(
    ("code", "hint"),
    [(400, "HTTP 400"), (403, "reconnect"), (404, "HTTP 404"), (429, "rate limiting")],
)
async def test_favorite_rejections_explain_the_operation_without_revealing_ids(
    connected, code, hint
):
    apple, p = connected
    p.api_client.post_data.side_effect = ClientResponseError(
        None, (), status=code, message="private"
    )
    with pytest.raises(Rejected) as error:
        await apple.add(LIKES, ["123456"])
    assert hint in str(error.value) and "adding favorites" in str(error.value)
    assert "private" not in str(error.value) and "123456" not in str(error.value)
    p.api_client.post_data.assert_awaited_once()


@pytest.mark.parametrize(
    ("state", "control", "status", "code", "expected"),
    [
        (False, True, 200, CODE, True),
        (True, True, 200, CODE, False),
        (False, False, 200, CODE, False),
        (None, True, 200, CODE, False),
        (0, True, 200, CODE, False),
        (False, True, 429, CODE, False),
        (False, True, 200, "USABC2600002", False),
    ],
)
async def test_recovery_checks_the_exact_edition_and_personalized_flag(
    connected, state, control, status, code, expected
):
    apple, p = connected
    target = song("123", code)
    target["attributes"]["inFavorites"] = state
    other = song("456", "USABC2600003")
    other["attributes"]["inFavorites"] = control
    response = AsyncMock()
    response.status = status
    response.json.return_value = {"data": [other, target]}
    transport = AsyncMock()
    transport.__aenter__.return_value = response
    p.mass = SimpleNamespace(http_session=SimpleNamespace(get=Mock(return_value=transport)))
    p.api_client.throttler = SimpleNamespace(acquire=Mock(return_value=AsyncMock()))
    p.api_client._headers_for = Mock(return_value={})
    args = Track("123", "Echo", "Ember", CODE), Track("456", "Song", "Singer")
    assert await apple.missing_favorite(*args) is expected
    request = p.mass.http_session.get.call_args
    assert request.args == ("https://api.music.apple.com/v1/catalog/gb/songs",)
    assert request.kwargs["allow_redirects"] is False
    assert request.kwargs["params"] == {"ids": "123,456", "extend": "inFavorites"}
    p.api_client.post_data.assert_not_awaited()
    p.get_setup_value.return_value += 1
    assert not await apple.missing_favorite(*args)
    p.mass.http_session.get.assert_called_once()


async def test_rejected_and_read_errors_are_sanitized(connected):
    apple, p = connected
    p.api_client.get_data.side_effect = [{"data": [playlist("p.run", "Running", editable=True)]}]
    p.api_client.post_data.side_effect = ClientResponseError(
        None, (), status=403, message="private"
    )
    with pytest.raises(Rejected, match="rejected"):
        await apple.add("p.run", ["1"])
    p.api_client.get_data.side_effect = ClientResponseError(None, (), status=403, message="private")
    with pytest.raises(SyncError, match="Reconnect") as error:
        await apple.library()
    assert "private" not in str(error.value)
    with pytest.raises(Rejected):
        await apple.add("p.run", ["1"])
    p.api_client.post_data.assert_awaited_once()


@pytest.mark.parametrize(
    "detail",
    [
        {"data": []},
        {"data": [playlist("p.run", "Running", editable=True, isPublic=True)]},
        {"data": [playlist("p.run", "Running", editable=True, isShared=True)]},
        {"data": [playlist("p.run", "Running", editable=False)]},
        {"data": [playlist("p.run", "Repurposed", editable=True)]},
        {"data": [playlist("p.other", "Running", editable=True)]},
        TimeoutError(),
    ],
)
async def test_verify_before_sending_private_tracks(connected, detail):
    apple, p = connected
    p.api_client.get_data.side_effect = [detail]
    with pytest.raises(Rejected):
        await apple.add("p.run", ["913"])
    p.api_client.post_data.assert_not_awaited()


async def test_resolve_additional_apple_isrc_editions_returned_only_in_meta():
    # Same response structure as Apple's Get Multiple Catalog Songs by ISRC example.
    links = [{"id": id_, "type": "songs"} for id_ in ("913", "915", "918", "915")]
    p = provider(
        {"data": [song()], "meta": {"filters": {"isrc": {CODE: links}}}},
        {"data": [song("915"), song("918", "USXXX2600002")]},
    )
    hits = await Apple(p).search(Track("s", "Echo", "Ember", CODE))
    assert [t.id for t in hits] == ["913", "915"]
    p.api_client.get_data.assert_awaited_with("catalog/gb/songs", ids="915,918")


async def test_provider_lost_or_replaced_while_scanning_must_not_write():
    p = provider({"data": [playlist()]}, {"data": []})
    apple = Apple(p)
    p.get_setup_value.side_effect = [1797193200, 1797193412]
    with pytest.raises(SyncError, match="changed"):
        await apple.library()
    with pytest.raises(Rejected):
        await apple.add(LIKES, ["913"])
    p.available = False
    with pytest.raises(SyncError, match="Sign in"):
        await apple.library()
    p.api_client.post_data.assert_not_awaited()
