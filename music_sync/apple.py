"""Apple Music metadata sync through Music Assistant's authenticated, throttled client."""

from __future__ import annotations

import re
from itertools import batched
from typing import Any
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientResponseError, ClientTimeout, ContentTypeError

from .model import LIKES, Library, Playlist, Rejected, SyncError, Track, normalize

_PLAYLIST = re.compile(r"p\.[a-zA-Z0-9_-]+")
_SONG = re.compile(r"[1-9][0-9]*")
_PLAYLISTS = "me/library/playlists"
_INCOMPLETE = "Apple Music returned incomplete data. Run a fresh scan before syncing."


class FavoritesRequired(SyncError):
    """The system playlist couldn't be distinguished from other read-only playlists."""

    def __init__(self, choices: tuple[Playlist, ...]):
        self.choices = choices
        super().__init__(
            "Choose your Apple Music Favorite Songs playlist, then scan again."
            if choices
            else "Star a song in Apple Music so Favorite Songs appears, then scan again."
        )


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _rows(result: dict) -> list:
    if not isinstance(_obj(result).get("data"), list):
        raise SyncError(_INCOMPLETE)
    return result["data"]


def _owned(attrs: dict) -> bool:
    return attrs.get("canEdit") is True and not any(
        attrs.get(k) for k in ("isCollaborative", "collaboration", "isShared", "isSmart")
    )


def _catalog_song(item: dict) -> tuple[str, dict]:
    """Resolve library IDs only via an explicit Apple catalog link."""
    if item.get("type") == "songs":
        return _text(item.get("id")), item
    if item.get("type") != "library-songs":
        return "", {}
    attrs = _obj(item.get("attributes"))
    ref = _text(_obj(attrs.get("playParams")).get("catalogId"))
    links = _obj(_obj(item.get("relationships")).get("catalog")).get("data")
    if isinstance(links, list) and len(links) == 1:
        song = _obj(links[0])
        if song.get("type") == "songs" and (not ref or ref == song.get("id")):
            return _text(song.get("id")), song
    return ref, {}


def _track(id_: str, song: dict, raw: dict | None = None) -> Track:
    # Preserve inaccessible tracks and unsupported items in the report, including uploads,
    # music videos and unavailable catalog editions. Never send library IDs to /favorites.
    catalog = _obj(song.get("attributes"))
    attrs = _obj(_obj(raw).get("attributes")) | catalog
    title = _text(attrs.get("name"))
    artist = _text(attrs.get("artistName"))
    duration = attrs.get("durationInMillis")
    playable = _obj(catalog.get("playParams")).get("id")
    return Track(
        id=id_,
        title=title or "Unavailable item",
        artist=artist,
        isrc=_text(attrs.get("isrc")),
        duration_ms=duration if type(duration) is int and duration > 0 else 0,
        explicit={"explicit": True, "clean": False}.get(_text(attrs.get("contentRating"))),
        album=_text(attrs.get("albumName")),
        available=bool(_SONG.fullmatch(id_) and playable and title and artist),
    )


class Apple:
    side = "apple"

    def __init__(self, provider: Any, favorite_id: str = ""):
        self._provider = provider
        self._api = provider.api_client
        self._storefront = getattr(provider, "_storefront", None)
        self._selection = favorite_id
        self._editable: dict[str, Playlist] = {}
        self._favorite = ""
        self._binding = ""

    def _identity(self) -> str:
        # Apple's API has no /me account ID. Include the provider's auth epoch so a
        # new MusicKit sign-in invalidates approval even on the same MA instance.
        stamp = self._provider.get_setup_value("music_user_token_timestamp") or 0
        if not str(stamp).isascii() or not str(stamp).isdecimal():
            raise SyncError("Invalid Apple Music sign-in date. Reconnect in Music Assistant.")
        return f"{self._provider.instance_id}:{stamp}"

    async def _get(self, path: str, **params) -> dict:
        try:
            result = await self._api.get_data(path, **params)
        except Exception as exc:
            if type(exc).__name__ == "LoginFailed" or getattr(exc, "status", 0) in (401, 403):
                raise SyncError("Reconnect Apple Music in Music Assistant.") from None
            raise SyncError("Could not read Apple Music. Try a fresh scan later.") from None
        if not isinstance(result, dict) or result.get("errors"):
            raise SyncError(_INCOMPLETE)
        return result

    async def _post(self, path: str, status: int, **params) -> dict:
        if not self._binding or self._binding != self._identity() or not self._provider.available:
            raise Rejected("Apple Music connection changed. Scan your library again.")
        try:
            result = await self._api.post_data(path, **params)
        except Exception as exc:
            # MA 2.10.16 tries response.json() even for documented empty responses.
            # Never repeat a POST on transport failure or malformed create response.
            if isinstance(exc, ContentTypeError) and status in (202, 204) and exc.status == status:
                return {}
            # Never include the provider exception, URL, title or catalog IDs in diagnostics.
            action = {
                "me/favorites": "adding favorites",
                _PLAYLISTS: "creating a private playlist",
            }.get(path, "adding songs to a playlist")
            reason = type(exc).__name__
            code = exc.status if isinstance(exc, ClientResponseError) else 0
            if reason == "LoginFailed" or code in (401, 403):
                raise Rejected(
                    f"Apple Music rejected access while {action}. Pause and reconnect Apple Music."
                ) from None
            if reason in ("RateLimited", "RetriesExhausted") or code == 429:
                raise Rejected(
                    f"Apple Music is rate limiting requests while {action}. "
                    "Sync will retry after a fresh scan."
                ) from None
            if reason == "MediaNotFoundError":
                code = 404
            if code in (400, 404, 405, 413, 415, 422):
                raise Rejected(
                    f"Apple Music rejected the request while {action} (HTTP {code}). "
                    "The next scan will check what was saved before retrying."
                ) from None
            raise SyncError("Apple Music did not confirm the change. Check the library.") from None
        if result is None and status in (202, 204):
            return {}
        if not isinstance(result, dict) or result.get("errors"):
            raise SyncError("Apple Music did not confirm the change. Check the library.")
        return result

    async def _pages(self, path: str, **params) -> list:
        out = []
        total = None
        while True:
            result = await self._get(path, limit=100, offset=len(out), **params)
            # MA translates a paged 404 to {}. Confirm empty playlists explicitly
            # instead of treating an absent resource as safe to append to.
            if result == {} and not out and path == _PLAYLISTS:
                raise FavoritesRequired(())
            if result == {} and not out and path.endswith("/tracks"):
                detail = await self._get(path.removesuffix("/tracks"), include="tracks")
                if len(_rows(detail)) == 1:
                    item = _obj(detail["data"][0])
                    relation = _obj(_obj(item.get("relationships")).get("tracks"))
                    if (
                        item.get("id") == path.split("/")[-2]
                        and relation.get("data") == []
                        and not relation.get("next")
                        and not _obj(relation.get("meta")).get("total")
                    ):
                        return []
            batch = _rows(result)
            reported = _obj(result.get("meta")).get("total")
            if reported is not None:
                if type(reported) is not int or (total is not None and reported != total):
                    raise SyncError(_INCOMPLETE)
                total = reported
            if out and not batch:
                raise SyncError(_INCOMPLETE)
            out.extend(batch)
            if not result.get("next"):
                if total is not None and total != len(out):
                    raise SyncError(_INCOMPLETE)
                return out
            # Follow only the expected numeric offset. No link can redirect the MA
            # client or supply a different playlist, storefront or field selection.
            try:
                offset = parse_qs(urlsplit(_text(result["next"])).query).get("offset")
            except ValueError:
                raise SyncError(_INCOMPLETE) from None
            if not batch or offset != [str(len(out))] or (total is not None and len(out) >= total):
                raise SyncError(_INCOMPLETE)

    async def library(self) -> Library:
        self._binding = self._favorite = ""
        self._editable.clear()
        if not self._provider.available or not self._provider.instance_id:
            raise SyncError("Sign in to Apple Music in Music Assistant before syncing.")
        identity = self._identity()
        playlists, readonly, named, tagged, warnings = [], [], [], [], []
        seen: set[str] = set()
        for row in await self._pages(_PLAYLISTS):
            item = _obj(row)
            id_ = _text(item.get("id"))
            attrs = _obj(item.get("attributes"))
            name = _text(attrs.get("name"))
            if not _PLAYLIST.fullmatch(id_) or item.get("type") != "library-playlists" or not name:
                warnings.append("Skipped an unrecognized Apple Music playlist.")
                continue
            if id_ in seen:
                raise SyncError(_INCOMPLETE)
            seen.add(id_)
            playlist = Playlist(id_, name, public=attrs.get("isPublic") is not False)
            if attrs.get("canEdit") is False:
                readonly.append(playlist)
                tags = attrs.get("tags")
                if isinstance(tags, list) and "favorited" in tags:
                    tagged.append(id_)
                if normalize(name) in ("favorite songs", "favourite songs"):
                    named.append(id_)
            elif _owned(attrs):
                playlists.append(playlist)
            else:
                warnings.append(f"Skipped shared or unverified Apple Music playlist “{name}”.")
        choices = tuple(readonly)
        candidates = [self._selection] if self._selection else tagged or named
        if len(candidates) != 1 or not any(p.id == candidates[0] for p in choices):
            raise FavoritesRequired(choices)
        favorite = candidates[0]
        likes = await self.tracks(favorite)
        if self._identity() != identity:
            raise SyncError("Apple Music changed during the scan. Scan again.")
        self._favorite = favorite
        self._editable = {p.id: p for p in playlists}
        self._binding = identity
        return Library(f"{identity}:{favorite}", playlists, likes, warnings, choices)

    async def _songs(self, **params) -> dict[str, dict]:
        path = await self._catalog_path()
        result = await self._get(f"{path}/songs", **params)
        songs = {
            item["id"]: item
            for item in _rows(result)
            if _obj(item).get("type") == "songs" and _SONG.fullmatch(_text(item.get("id")))
        }
        # Apple's ISRC response can list other editions only in meta.filters.isrc.
        # Fetch their full metadata so the matcher can prefer the original album.
        if codes := params.get("filter[isrc]"):
            filters = _obj(_obj(_obj(result.get("meta")).get("filters")).get("isrc"))
            missing = {}
            for code in codes.split(","):
                links = filters.get(code)
                if not isinstance(links, list):
                    continue
                for link in links:
                    id_ = _text(_obj(link).get("id"))
                    if _SONG.fullmatch(id_) and link.get("type") == "songs" and id_ not in songs:
                        missing[id_] = None
            for group in batched(missing, 100, strict=False):
                songs.update(await self._songs(ids=",".join(group)))
        return songs

    async def _catalog_path(self) -> str:
        if not self._storefront:
            data = _rows(await self._get("me/storefront"))
            if len(data) == 1:
                self._storefront = _obj(data[0]).get("id")
        if not re.fullmatch(r"[a-zA-Z]{2}", _text(self._storefront)):
            raise SyncError("Apple Music did not provide a valid storefront.")
        return f"catalog/{self._storefront}"

    async def missing_favorite(self, target: Track, control: Track) -> bool:
        """Require an explicit negative for the same edition and a known positive control."""
        if not (
            self._binding
            and self._binding == self._identity()
            and self._provider.available
            and target.isrc
            and _SONG.fullmatch(target.id)
            and _SONG.fullmatch(control.id)
            and target.id != control.id
        ):
            return False
        # MA omits the user header for ordinary catalog lookups. The personalized
        # inFavorites attribute needs both headers on Apple's own HTTPS endpoint.
        try:
            path = await self._catalog_path()
            async with (
                self._api.throttler.acquire(),
                self._provider.mass.http_session.get(
                    f"https://api.music.apple.com/v1/{path}/songs",
                    headers=self._api._headers_for("me/favorites"),
                    params={"ids": f"{target.id},{control.id}", "extend": "inFavorites"},
                    allow_redirects=False,
                    ssl=True,
                    timeout=ClientTimeout(total=20),
                ) as response,
            ):
                if response.status != 200:
                    return False
                result = await response.json()
            items = _rows(result)
            if result.get("errors") or len(items) != 2:
                return False
            songs = {item["id"]: item for item in items if _obj(item).get("type") == "songs"}
            edition = _track(target.id, songs[target.id])
            return (
                self._binding == self._identity()
                and edition.available
                and edition.isrc == target.isrc
                and songs[control.id]["attributes"].get("inFavorites") is True
                and songs[target.id]["attributes"].get("inFavorites") is False
            )
        except Exception:
            # A failed or incomplete check must leave the hold intact.
            return False

    async def tracks(self, playlist_id: str) -> list[Track]:
        if playlist_id == LIKES:
            playlist_id = self._favorite
        if not _PLAYLIST.fullmatch(playlist_id):
            raise SyncError("Invalid Apple Music library playlist.")
        items = await self._pages(f"{_PLAYLISTS}/{playlist_id}/tracks", include="catalog")
        catalog = {}
        ids = []
        for index, raw in enumerate(items):
            item = _obj(raw)
            id_, song = _catalog_song(item)
            if _SONG.fullmatch(id_):
                if song.get("attributes"):
                    catalog[id_] = song
            else:
                id_ = _text(item.get("id")) or f"{playlist_id}:unavailable:{index}"
                if _SONG.fullmatch(id_):  # A music video may also have a numeric ID.
                    id_ = f"unsupported:{id_}"
            ids.append(id_)
        missing = [id_ for id_ in dict.fromkeys(ids) if _SONG.fullmatch(id_) and id_ not in catalog]
        for group in batched(missing, 100, strict=False):
            catalog.update(await self._songs(ids=",".join(group)))
        return [
            _track(id_, catalog.get(id_, {}), item) for id_, item in zip(ids, items, strict=True)
        ]

    async def search(self, track: Track) -> list[Track]:
        return (await self.search_many([track]))[track.id]

    async def search_many(self, tracks: list[Track]) -> dict[str, list[Track]]:
        """Return every edition matching a recording. The engine decides among them."""
        songs: dict[str, list[Track]] = {}
        codes = dict.fromkeys(t.isrc for t in tracks if t.isrc and t.available)
        for group in batched(codes, 25, strict=False):
            matches = await self._songs(**{"filter[isrc]": ",".join(group)})
            for id_, item in matches.items():
                song = _track(id_, item)
                if song.isrc in group and song.available:
                    songs.setdefault(song.isrc, []).append(song)
        out = {}
        for track in tracks:
            out[track.id] = songs.get(track.isrc, [])
            if out[track.id] or not track.available or not track.title or not track.artist:
                continue
            path = await self._catalog_path()
            result = await self._get(
                f"{path}/search", types="songs", term=f"{track.title} {track.artist}", limit=10
            )
            if not isinstance(result.get("results"), dict):
                raise SyncError(_INCOMPLETE)
            for item in _rows(result["results"].get("songs", {"data": []})):
                id_, raw = _catalog_song(_obj(item))
                candidate = _track(id_, raw)
                if candidate.available and not (
                    track.isrc and candidate.isrc and candidate.isrc != track.isrc
                ):
                    out[track.id].append(candidate)
        return out

    async def check_new(self, name: str) -> None:
        for row in await self._pages(_PLAYLISTS):
            attrs = _obj(_obj(row).get("attributes"))
            if _owned(attrs) and normalize(_text(attrs.get("name"))) == normalize(name):
                raise Rejected("A matching Apple Music playlist appeared. Scan again.")

    async def create(self, name: str) -> str:
        if not name.strip():
            raise Rejected("Apple Music needs a playlist name.")
        result = await self._post(
            _PLAYLISTS, 201, data={"attributes": {"name": name, "isPublic": False}}
        )
        rows = _rows(result)
        item = _obj(rows[0]) if len(rows) == 1 else {}
        attrs = _obj(item.get("attributes"))
        id_ = _text(item.get("id"))
        if (
            item.get("type") != "library-playlists"
            or not _PLAYLIST.fullmatch(id_)
            or id_ in self._editable
            or id_ == self._favorite
            or not _owned(attrs)
            or attrs.get("isPublic") is not False
        ):
            raise SyncError(
                "Apple Music did not confirm a new private playlist. Check the library."
            )
        self._editable[id_] = Playlist(id_, name)
        return id_

    async def _verify(self, previous: Playlist) -> None:
        # A playlist can be shared or renamed after preview, especially during
        # a slow first import. Check before sending any private song choices.
        try:
            rows = _rows(await self._get(f"{_PLAYLISTS}/{previous.id}"))
        except SyncError as exc:
            raise Rejected(str(exc)) from None
        item = _obj(rows[0]) if len(rows) == 1 else {}
        attrs = _obj(item.get("attributes"))
        if (
            item.get("id") != previous.id
            or item.get("type") != "library-playlists"
            or not _owned(attrs)
            or _text(attrs.get("name")) != previous.name
            or (attrs.get("isPublic") is not False) != previous.public
        ):
            raise Rejected("Apple Music playlist changed. Scan again before syncing.")

    async def add(self, playlist_id: str, ids: list[str]) -> None:
        if not ids:
            return
        if len(ids) > 25 or not all(_SONG.fullmatch(id_) for id_ in ids):
            raise Rejected("Expected up to 25 Apple Music catalog song IDs.")
        unique = list(dict.fromkeys(ids))
        if playlist_id == LIKES:
            if len(unique) != 1:
                raise Rejected("Send one Apple Music favorite per request.")
            await self._post("me/favorites", 202, **{"ids[songs]": unique[0]})
        elif playlist_id in self._editable:
            await self._verify(self._editable[playlist_id])
            data = [{"type": "songs", "id": id_} for id_ in unique]
            await self._post(f"{_PLAYLISTS}/{playlist_id}/tracks", 204, data={"data": data})
        else:
            raise Rejected("Apple Music playlist was not verified as editable.")
