"""Conservative cross-catalog recording matching, independent of playlist titles."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from .model import Track, normalize


def metadata(t: Track) -> tuple[str, str]:
    return normalize(t.title), normalize(t.artist)


def compatible(a: Track, b: Track) -> bool:
    """Allow duplicate releases but avoid silently substituting a different recording."""
    if a.explicit is not None and b.explicit is not None and a.explicit != b.explicit:
        return False
    if a.isrc and b.isrc:
        if a.isrc != b.isrc:
            return False
        # A gross duration discrepancy can signal incorrect distributor metadata.
        return not (a.duration_ms and b.duration_ms) or abs(a.duration_ms - b.duration_ms) <= 5000
    return bool(
        a.title
        and a.artist
        and metadata(a) == metadata(b)
        and a.duration_ms
        and b.duration_ms
        and abs(a.duration_ms - b.duration_ms) <= 2000
    )


class Index:
    """Per-playlist index. Avoid library-wide nested comparisons."""

    def __init__(self, tracks: Iterable[Track] = ()):
        self.ids: dict[str, Track] = {}
        self.codes: dict[str, list[Track]] = defaultdict(list)
        self.names: dict[tuple[str, str], list[Track]] = defaultdict(list)
        for track in tracks:
            self.insert(track)

    def insert(self, track: Track) -> None:
        if not track.id or track.id in self.ids:
            return
        self.ids[track.id] = track
        if track.isrc:
            self.codes[track.isrc].append(track)
        if track.title and track.artist:
            self.names[metadata(track)].append(track)

    def find(self, track: Track, *, same_service: bool = False) -> Track | None:
        if same_service and track.id in self.ids:
            return self.ids[track.id]
        if track.isrc:
            for candidate in self.codes.get(track.isrc, ()):
                if compatible(track, candidate):
                    return candidate
        for candidate in self.names.get(metadata(track), ()):
            if compatible(track, candidate):
                return candidate
        return None

    def resolve(self, track: Track) -> Track | None:
        """Use the same edition and ambiguity rules for local and catalog matches."""
        candidates = [
            *self.codes.get(track.isrc, ()),
            *self.names.get(metadata(track), ()),
        ]
        return choose(track, candidates)[0]


def choose(track: Track, candidates: list[Track]) -> tuple[Track | None, str]:
    """Require one consistent recording. Album, duration and ID break release ties."""
    possible = {c.id: c for c in candidates if c.available and c.id and compatible(track, c)}
    exact = [c for c in possible.values() if c.isrc and c.isrc == track.isrc]
    if exact:
        return min(
            exact,
            key=lambda c: (
                normalize(track.album) != normalize(c.album),
                metadata(track) != metadata(c),
                abs(c.duration_ms - track.duration_ms),
                c.id,
            ),
        ), ""
    if len(possible) == 1:
        return next(iter(possible.values())), ""
    return None, "Multiple possible versions" if possible else "No reliable match"
