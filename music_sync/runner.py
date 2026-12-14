"""A single worker inside the Music Assistant process with a persistent activation gate."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from contextlib import suppress

from .apple import FavoritesRequired
from .engine import AccountChanged, Engine, Paused
from .model import SyncError
from .store import Store

INTERVAL = 15 * 60
LOG = logging.getLogger(__name__)


class Runner:
    def __init__(self, store: Store, connect, interval=INTERVAL):
        self.store = store
        self.connect = connect
        self.interval = interval
        self.busy = False
        self.cancel = False
        self.progress = ""
        self.error = store.get("error", "")
        self.preview = ""
        self.review_account = None
        self.choices = []
        self.report = store.get("report", {})
        self.next_at = 0
        self.timer = self.job = None
        self.wake = asyncio.Event()

    @property
    def enabled(self):
        return self.store.get("enabled", False)

    def status(self, details=False):
        account = self.store.get("account")
        return {
            "busy": self.busy,
            "enabled": self.enabled,
            "progress": self.progress,
            "preview": self.preview,
            "error": self.error,
            "choices": self.choices,
            "next": self.next_at if self.enabled else 0,
            "pending": self.store.pending_count(account),
            "excluded": self.store.get("excluded", []),
            "excluded_ids": self.store.get("excluded_ids", []),
            "public_ok": self.store.get("public_ok", {}),
            "last": self.store.get("last", None),
            "at": self.report.get("at"),
            "report": self.report if details else None,
        }

    async def shutdown(self):
        for task in (self.timer, self.job):
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    async def run_forever(self):
        self.next_at = max(time.time() + 15, self.store.get("next_at", 0))
        while True:
            self.wake.clear()
            if self.enabled and not self.busy:
                remaining = self.next_at - time.time()
                if remaining <= 0:
                    self.start("sync")
                    continue
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=remaining)
                except TimeoutError:
                    continue
            else:
                await self.wake.wait()

    def start(self, mode, *, preview="", selected=None, favorite_id=""):
        if mode == "pause":
            self.cancel = True
            self.preview = ""
            self.store.save(enabled=False)
            self.progress = "Pausing after this request" if self.busy else ""
            self.wake.set()
            return
        if self.busy:
            raise SyncError("A scan is already running.")
        if mode == "recover":
            if (
                self.enabled
                or not self.preview
                or preview != self.preview
                or self.review_account != self.store.get("account")
            ):
                raise SyncError("Pause and preview the current account before reviewing holds.")
            keys = {item["key"] for item in self.report["lists"] if item["held"]}
            if not keys:
                raise SyncError("There are no held changes in this preview.")
            self.store.release_holds(self.review_account, keys)
            mode = "preview"
        if mode not in ("sync", "preview", "enable"):
            raise SyncError("Unknown action.")
        if mode == "sync" and not self.enabled:
            raise SyncError("Review the preview before enabling sync.")
        if mode in ("enable", "preview") and self.enabled:
            raise SyncError("Pause synchronization to change the selection.")
        if mode == "enable":
            if not self.preview or preview != self.preview:
                raise SyncError("The preview expired. Preview again.")
            valid = {p["key"] for p in self.report["lists"]}
            if not selected or not set(selected) <= valid:
                raise SyncError("Choose at least one listed collection.")
        elif mode == "preview" and favorite_id:
            if not any(c["id"] == favorite_id for c in self.choices):
                raise SyncError("Choose an available Favorite Songs list.")
            self.store.save(favorite_id=favorite_id)
        self.cancel = False
        self.preview = ""
        self.busy = True
        self.error = ""
        self.choices = []
        self.progress = "Connecting"
        self.next_at = 0
        self.job = asyncio.create_task(
            self._run(mode, preview, selected), name="music-sync-run", context=contextvars.Context()
        )

    def _progress(self, text):
        if not self.cancel:
            self.progress = text

    async def _run(self, mode, preview, selected):
        start = time.time()
        try:
            providers, connected = await self.connect(self.store.get("favorite_id", ""))

            def guard():
                if self.cancel:
                    raise Paused("Paused")
                if not connected():
                    raise AccountChanged("The music connections changed. Preview again.")

            engine = Engine(self.store, providers, self._progress, guard)
            plan = await engine.scan(automatic=mode == "sync", fresh=mode == "preview")
            guard()
            self.report = plan.report()
            self.report["mode"] = "preview" if mode != "sync" else "scan"
            self.store.save(report=self.report)
            if mode == "preview" or (mode == "enable" and preview != plan.fingerprint()):
                self.review_account = plan.account
                self.preview = plan.fingerprint()
                if mode == "enable":
                    self.error = "The libraries changed. Review this updated preview."
                return
            if mode == "enable":
                options = {c.pair.key: c.pair.public() for c in plan.changes}
                excluded = sorted(set(options) - set(selected))
                public_ok = {k: options[k] for k in selected if options[k]}
                self.store.save(
                    account=plan.account,
                    enabled=True,
                    excluded=excluded,
                    pairs=plan.previous,
                    excluded_ids=sorted(
                        {
                            f"{s}:{i}"
                            for c in plan.changes
                            if c.pair.key in excluded
                            for s, i in c.pair.ids().items()
                            if i
                        }
                    ),
                    public_ok=public_ok,
                )
            self.report["mode"] = "scan"
            result = await engine.apply(
                plan, set(self.store.get("excluded", [])), self.store.get("public_ok", {})
            )
            guard()
            self.report["warnings"] = plan.warnings
            self.report["mode"] = "sync"
            self.store.save(report=self.report, last={"at": time.time(), **result})
        except Paused:
            self.error = ""
        except FavoritesRequired as exc:
            self.store.save(enabled=False, favorite_id="")
            self.choices = [{"id": p.id, "name": p.name} for p in exc.choices]
            self.error = str(exc)
        except AccountChanged as exc:
            self.store.save(enabled=False)
            self.error = str(exc)
        except SyncError as exc:
            self.error = str(exc)
        except Exception as exc:
            LOG.error("Music sync stopped (%s)", type(exc).__name__)
            self.error = "The scan stopped unexpectedly. Check the connections and retry."
        finally:
            self.busy = False
            self.progress = ""
            # Long first scans never overlap. Leave a small gap even when a full interval elapsed.
            self.next_at = max(time.time() + min(60, self.interval), start + self.interval)
            self.store.save(error=self.error, next_at=self.next_at)
            self.wake.set()
