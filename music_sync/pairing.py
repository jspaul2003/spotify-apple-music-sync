"""Bind two personal libraries by playlist ID, preserving each service's local edits."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from .model import LIKES, Library, Playlist, normalize

SIDES = ("spotify", "apple")
TITLES = {"apple": "Apple Music", "spotify": "Spotify"}
OTHER = {"spotify": "apple", "apple": "spotify"}


@dataclass
class Pair:
    key: str
    name: str
    lists: dict[str, Playlist | None]

    def ids(self):
        return {side: p.id if p else "" for side, p in self.lists.items()}

    def record(self):
        return {"name": self.name, **self.ids()}

    def public(self):
        return [side for side, p in self.lists.items() if p and p.public]


def pair_lists(libraries: dict[str, Library], bound: dict, warnings: list[str]) -> list[Pair]:
    """A missing linked list is left alone, even when another list takes its name."""
    groups = [
        Pair(LIKES, "Liked Songs ↔ Favorite Songs", {s: Playlist(LIKES, "Likes") for s in SIDES})
    ]
    unclaimed = {s: {p.id: p for p in libraries[s].playlists} for s in SIDES}
    reserved = set()
    for key, record in bound.items():
        lists = {s: unclaimed[s].pop(record[s], None) for s in SIDES}
        reserved.add(normalize(record["name"]))
        reserved.update(normalize(p.name) for p in lists.values() if p)
        if any(record[s] and not lists[s] for s in SIDES):
            warnings.append(
                f"“{record['name']}” is missing or no longer editable. Its link is paused."
            )
            continue
        names = list(dict.fromkeys(p.name for p in lists.values() if p))
        groups.append(Pair(key, " ↔ ".join(names), lists))
    buckets = defaultdict(lambda: {s: [] for s in SIDES})
    for s in SIDES:
        for p in unclaimed[s].values():
            buckets[normalize(p.name)][s].append(p)
    for name, bucket in sorted(buckets.items()):
        original = next((s, p) for s in SIDES for p in bucket[s])
        if not name or name in reserved or any(len(bucket[s]) > 1 for s in SIDES):
            warnings.append(f"Skipped duplicate playlist name “{original[1].name}”.")
            continue
        key = f"{original[0]}:{original[1].id}"
        groups.append(
            Pair(key, original[1].name, {s: bucket[s][0] if bucket[s] else None for s in SIDES})
        )
    return groups
