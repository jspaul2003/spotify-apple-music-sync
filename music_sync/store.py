"""Atomic sync checkpoints. Never store service credentials in the sync database."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path

from .model import Track


def pack(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value: object) -> str:
    return hashlib.sha256(pack(value).encode()).hexdigest()


class Store:
    """One writer in the plugin. No network operation is performed inside a transaction."""

    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cache (
                key TEXT PRIMARY KEY, expires INTEGER NOT NULL, value TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS cache_expiry ON cache(expires);
            CREATE TABLE IF NOT EXISTS ledger (
                account TEXT, pair TEXT, side TEXT, ref TEXT,
                PRIMARY KEY (account, pair, side, ref)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS pending (
                id INTEGER PRIMARY KEY, account TEXT NOT NULL, pair TEXT NOT NULL,
                side TEXT NOT NULL, started REAL NOT NULL, payload TEXT NOT NULL
            );
        """)
        with self.db:
            self.db.execute("DELETE FROM cache WHERE expires < ?", (time.time(),))

    def close(self):
        self.db.close()

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def save(self, **entries):
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO settings VALUES(?,?)",
                ((key, pack(value)) for key, value in entries.items()),
            )

    def cached(self, key):
        row = self.db.execute(
            "SELECT value FROM cache WHERE key=? AND expires>?", (key, time.time())
        ).fetchone()
        return json.loads(row[0]) if row else None

    def cache(self, items: list[tuple[str, object, int]]):
        now = int(time.time())
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO cache VALUES(?,?,?)",
                ((k, now + seconds, pack(value)) for k, value, seconds in items),
            )
            self.db.execute("DELETE FROM cache WHERE expires < ?", (now,))

    def known(self, account, pair):
        return set(
            self.db.execute(
                "SELECT side,ref FROM ledger WHERE account=? AND pair=?", (account, pair)
            )
        )

    def remember(self, account, pair, refs, *, finish=None):
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO ledger VALUES(?,?,?,?)",
                ((account, pair, side, ref) for side, ref in refs),
            )
            if finish is not None:
                self.db.execute("DELETE FROM pending WHERE id=?", (finish,))

    def prepare(self, account, pair, side, rows):
        # Commit before sending, so a crash cannot lead to a second blind POST.
        with self.db:
            cur = self.db.execute(
                "INSERT INTO pending(account,pair,side,started,payload) VALUES(?,?,?,?,?)",
                (account, pair, side, time.time(), pack(rows)),
            )
            return cur.lastrowid

    def outstanding(self, account, pair):
        return [
            (ident, side, started, json.loads(payload))
            for ident, side, started, payload in self.db.execute(
                "SELECT id,side,started,payload FROM pending WHERE account=? AND pair=?",
                (account, pair),
            )
        ]

    def forget_intent(self, ident):
        with self.db:
            self.db.execute("DELETE FROM pending WHERE id=?", (ident,))

    def update_intent(self, ident, payload):
        """Checkpoint the outcome of an individual request without clearing its hold."""
        with self.db:
            changed = self.db.execute(
                "UPDATE pending SET payload=? WHERE id=?", (pack(payload), ident)
            )
            if changed.rowcount != 1:
                raise RuntimeError("Pending request changed")

    def confirm_create(self, ident, pairs):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('pairs',?)", (pack(pairs),))
            self.db.execute("DELETE FROM pending WHERE id=?", (ident,))

    def release_holds(self, account, keys):
        """Only release visible, reviewed batches. The next operation is a fresh preview."""
        pairs = self.get("pairs", {})
        with self.db:
            for key in keys:
                for ident, _, _, payload in self.outstanding(account, key):
                    if "create" in payload:
                        pairs.pop(key, None)
                    self.db.execute("DELETE FROM pending WHERE id=?", (ident,))
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('pairs',?)", (pack(pairs),))

    def pending_count(self, account):
        return self.db.execute(
            "SELECT COUNT(*) FROM pending WHERE account=?", (account,)
        ).fetchone()[0]


def cache_tracks(tracks: list[Track]):
    return [asdict(t) for t in tracks]
