"""Provider-independent library records and the small, add-only sync interface."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Protocol

LIKES = "@likes"


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def recording_code(value: str | None) -> str:
    code = (value or "").replace("-", "").strip().upper()
    return code if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}", code) else ""


class SyncError(Exception):
    """Only pass safe, human-readable error descriptions to this exception."""


class Rejected(SyncError):
    """A write was definitely rejected and can safely be retried after a fresh scan."""


@dataclass(frozen=True, slots=True)
class Track:
    id: str
    title: str
    artist: str
    isrc: str = ""
    duration_ms: int = 0
    explicit: bool | None = None
    album: str = ""
    available: bool = True

    def __post_init__(self):
        object.__setattr__(self, "isrc", recording_code(self.isrc))


@dataclass(frozen=True, slots=True)
class Playlist:
    id: str
    name: str
    version: str = ""
    public: bool = False


@dataclass(slots=True)
class Library:
    account: str
    playlists: list[Playlist]
    likes: list[Track]
    warnings: list[str]
    # Read-only Apple playlists available for explicit selection in other locales.
    choices: tuple[Playlist, ...] = ()


class Provider(Protocol):
    side: str  # "apple" or "spotify"

    async def library(self) -> Library: ...
    async def tracks(self, playlist_id: str) -> list[Track]: ...
    async def search(self, track: Track) -> list[Track]: ...
    async def check_new(self, name: str) -> None: ...
    async def create(self, name: str) -> str: ...
    async def add(self, playlist_id: str, ids: list[str]) -> None: ...
