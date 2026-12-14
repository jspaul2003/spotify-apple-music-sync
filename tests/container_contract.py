"""Offline contract test. Run with deploy/check-container inside the pinned image."""

import asyncio
import logging
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from music_assistant.helpers.throttle_retry import ThrottlerManager
from music_assistant.providers.apple_music.api_client import AppleMusicAPIClient
from music_assistant.providers.spotify.provider import SpotifyProvider

from music_sync.apple import Apple
from music_sync.runner import Runner
from music_sync.spotify import Spotify
from music_sync.store import Store

LOGGER = logging.getLogger(__name__)


class Transport:
    """Send requests only to the local fixture. No service tokens, outbound traffic or audio."""

    def __init__(self, root, client):
        self.client = client
        self.root = root

    def _local(self, method, url, **kwargs):
        parsed = urlsplit(url)
        host = {"api.music.apple.com": "apple", "api.spotify.com": "spotify"}[parsed.hostname]
        assert parsed.scheme == "https" and parsed.path.startswith("/v1/")
        if (kwargs.get("params") or {}).get("extend") == "inFavorites":
            assert kwargs["headers"]["Music-User-Token"] == "fixture"
            assert kwargs["ssl"] and kwargs["allow_redirects"] is False
        kwargs.pop("headers", None)
        kwargs.pop("ssl", None)
        return self.client.request(method, f"{self.root}/{host}{parsed.path[3:]}", **kwargs)

    def get(self, url, **kwargs):
        return self._local("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._local("POST", url, **kwargs)

    def put(self, url, **kwargs):
        return self._local("PUT", url, **kwargs)


class FixtureSpotify:
    """Use Music Assistant's real handlers, including retries, parsing and response headers."""

    _get_data = SpotifyProvider._get_data
    _put_data = SpotifyProvider._put_data
    _post_data = SpotifyProvider._post_data
    account_id = "fixture"
    instance_id = "spotify-test"
    available = True
    logger = LOGGER
    throttler = ThrottlerManager(100, 1)

    def __init__(self, mass):
        self.mass = mass

    async def _get_auth_info(self, use_global_session=False):
        assert use_global_session
        return {"access_token": "fixture"}


def recording(key, apple):
    n = int(key.removeprefix("S"))
    code = f"USXYZ23{n:05d}"
    if apple:
        return {
            "id": str(n),
            "type": "songs",
            "attributes": {
                "name": f"Track {n}",
                "artistName": "Performer",
                "isrc": code,
                "playParams": {"id": str(n), "kind": "song"},
                "durationInMillis": 200000,
            },
        }
    return {
        "id": f"S{n}",
        "type": "track",
        "name": f"Track {n}",
        "artists": [{"name": "Performer"}],
        "external_ids": {"isrc": code},
        "duration_ms": 200000,
    }


class Accounts:
    def __init__(self):
        self.spotify = {"s1": ("Ocean", ["S1", "S2"])}
        self.apple = {"p.one": ("Forest", ["4"]), "p.stars": ("Favorite Songs", ["2", "4"])}
        self.liked = ["S1", "S3"]
        self.writes = []

    def sp(self, key):
        name, ids = self.spotify[key]
        return {
            "name": name,
            "id": key,
            "owner": {"id": "fixture"},
            "collaborative": False,
            "snapshot_id": f"v{len(ids)}",
            "public": False,
        }

    def am(self, key):
        return {
            "type": "library-playlists",
            "id": key,
            "attributes": {
                "name": self.apple[key][0],
                "canEdit": key != "p.stars",
                "isPublic": False,
            },
        }

    async def handle(self, req):
        path = req.path
        if req.method != "GET":
            self.writes.append((req.method, path))
        assert req.method in ("GET", "PUT", "POST")

        def page(items):
            return web.json_response(
                {"items": items, "total": len(items), "offset": 0, "next": None}
            )

        if path == "/spotify/me/playlists":
            if req.method == "GET":
                return page([self.sp(k) for k in self.spotify])
            obj = await req.json()
            assert not obj["public"]
            self.spotify["s2"] = (obj["name"], [])
            return web.json_response(self.sp("s2"), status=201)
        if path == "/spotify/me/tracks":
            return page([{"track": recording(i, False)} for i in self.liked])
        if path == "/spotify/me/library":
            self.liked.extend(i.split(":")[-1] for i in req.query["uris"].split(","))
            return web.Response(status=200)
        if path.startswith("/spotify/playlists/"):
            key = path.split("/")[3]
            if path.endswith("/items"):
                if req.method == "GET":
                    return page([{"item": recording(i, False)} for i in self.spotify[key][1]])
                obj = await req.json()
                self.spotify[key][1].extend(i.split(":")[-1] for i in obj["uris"])
                return web.json_response({"snapshot_id": self.sp(key)["snapshot_id"]}, status=201)
            return web.json_response(self.sp(key))
        if path == "/spotify/search":
            assert req.query["q"].startswith("isrc:")
            song = recording(req.query["q"][-5:], False)
            return web.json_response({"tracks": {"items": [song]}})
        if path == "/apple/me/library/playlists":
            if req.method == "GET":
                return web.json_response({"data": [self.am(k) for k in self.apple]})
            obj = await req.json()
            assert not obj["attributes"]["isPublic"]
            self.apple["p.two"] = (obj["attributes"]["name"], [])
            return web.json_response({"data": [self.am("p.two")]}, status=201)
        if path.startswith("/apple/me/library/playlists/"):
            key = path.split("/")[5]
            if path.endswith("/tracks"):
                if req.method == "GET":
                    return web.json_response(
                        {"data": [recording(i, True) for i in self.apple[key][1]]}
                    )
                obj = await req.json()
                self.apple[key][1].extend(i["id"] for i in obj["data"])
                return web.Response(status=204)
            return web.json_response({"data": [self.am(key)]})
        if path == "/apple/me/favorites":
            if not req.query["ids[songs]"].isdecimal():
                return web.Response(status=400)
            self.apple["p.stars"][1].append(req.query["ids[songs]"])
            return web.Response(status=202)
        if path == "/apple/catalog/us/songs":
            if req.query.get("extend") == "inFavorites":
                songs = [recording(key, True) for key in req.query["ids"].split(",")]
                for song in songs:
                    song["attributes"]["inFavorites"] = song["id"] in self.apple["p.stars"][1]
                return web.json_response({"data": songs})
            codes = req.query["filter[isrc]"].split(",")
            return web.json_response({"data": [recording(i[-5:], True) for i in codes]})
        raise AssertionError((req.method, path))


async def main():
    accounts = Accounts()
    app = web.Application()
    app.router.add_route("*", "/{any:.*}", accounts.handle)
    fixture = web.AppRunner(app, access_log=None)
    await fixture.setup()
    server = web.TCPSite(fixture, "127.0.0.1", 0)
    await server.start()
    async with aiohttp.ClientSession() as session:
        http = Transport(f"http://127.0.0.1:{fixture.addresses[0][1]}", session)
        mass = SimpleNamespace(http_session=http, metadata=SimpleNamespace(locale="en_US"))
        spotify = FixtureSpotify(mass)
        apple = SimpleNamespace(
            mass=mass,
            instance_id="apple-test",
            _storefront="us",
            available=True,
            logger=LOGGER,
            _music_app_token="fixture",
            _music_user_token="fixture",
            get_setup_value=lambda k: 123,
        )
        apple.api_client = AppleMusicAPIClient(apple)
        apple.api_client.throttler = ThrottlerManager(100, 1)

        async def connect(favorite_id):
            return {"apple": Apple(apple, favorite_id), "spotify": Spotify(spotify)}, lambda: True

        store = Store(Path("/tmp/fixture.sqlite"))
        runner = Runner(store, connect)
        runner.start("preview")
        await runner.job
        assert runner.preview and not accounts.writes, runner.error
        runner.start(
            "enable", preview=runner.preview, selected=[g["key"] for g in runner.report["lists"]]
        )
        await runner.job
        print("First completed run", runner.status()["last"])
        assert not runner.error, runner.error
        assert runner.status()["pending"] == 0 and runner.status()["last"]["confirmed"] == 7
        assert sorted(accounts.apple["p.stars"][1]) == ["1", "2", "3", "4"]
        assert sorted(accounts.liked) == ["S1", "S2", "S3", "S4"]
        reader = Apple(apple)
        likes = (await reader.library()).likes
        assert not await reader.missing_favorite(likes[0], likes[1])
        missing = replace(likes[0], id="5", isrc="USXYZ2300005")
        assert await reader.missing_favorite(missing, likes[0])
        assert accounts.apple["p.two"] == ("Ocean", ["1", "2"])
        assert accounts.spotify["s2"] == ("Forest", ["S4"])
        count = len(accounts.writes)
        runner.start("sync")
        await runner.job
        assert not runner.error and count == len(accounts.writes), runner.error
        accounts.spotify["s1"][1].append("S4")
        accounts.apple["p.one"][1].append("3")
        runner.start("sync")
        await runner.job
        assert not runner.error, runner.error
        assert accounts.apple["p.two"] == ("Ocean", ["1", "2", "4"])
        assert accounts.spotify["s2"] == ("Forest", ["S4", "S3"])
        assert len(accounts.writes) == count + 2
        print("Second-direction edits propagated, repeated scan produced no duplicates.")
        store.close()
    await fixture.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
