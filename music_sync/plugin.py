"""Music Assistant provider lifecycle, admin-only controls, and local static assets."""

from __future__ import annotations

import asyncio
from pathlib import Path

from aiohttp import ClientError, ClientTimeout, web
from music_assistant.models.plugin import PluginProvider
from music_assistant_models.auth import Scope
from music_assistant_models.enums import EventType

from .apple import Apple
from .engine import AccountChanged
from .model import SyncError
from .runner import Runner
from .spotify import Spotify
from .store import Store

DOMAIN = {"apple": "apple_music", "spotify": "spotify"}
ASSETS = {"/sync": "index.html", "/sync.js": "sync.js", "/sync.css": "sync.css"}


class MusicSync(PluginProvider):
    async def loaded_in_mass(self):
        self.store = Store(Path(self.mass.storage_path) / "music-sync.sqlite")
        self.runner = Runner(self.store, self._connect)
        self.active_playback = None
        self.finished = {}
        self.cleanup = [
            self.mass.register_api_command(
                "music_sync/control", self.control, required_scope=Scope.ALL
            ),
            self.mass.subscribe(self._step, EventType.SETUP_FLOW_UPDATED),
        ]
        for asset in ASSETS:
            self.cleanup.append(
                self.mass.webserver.register_dynamic_route(asset, self._asset, "GET")
            )
        # Spotify's optional browser step binds inside the container on loopback.
        # Podman publishes 5589 as 127.0.0.1:5588 on the host. Accept only a live
        # browser callback for that one endpoint, with no access log or redirects.
        app = web.Application(client_max_size=8192)
        app.router.add_get("/login", self._callback, allow_head=False)
        self.relay = web.AppRunner(app, access_log=None)
        await self.relay.setup()
        await web.TCPSite(self.relay, "0.0.0.0", 5589).start()
        self.runner.timer = asyncio.create_task(self.runner.run_forever(), name="music-sync-clock")

    async def unload(self, is_removed=False):
        if hasattr(self, "runner"):
            await self.runner.shutdown()
            for remove in getattr(self, "cleanup", []):
                remove()
            if hasattr(self, "relay"):
                await self.relay.cleanup()
            self.store.close()
        await super().unload(is_removed)

    async def _asset(self, request):
        if request.host != "127.0.0.1:8095":
            raise web.HTTPNotFound()
        return web.FileResponse(
            Path(__file__).with_name(ASSETS[request.path]),
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; object-src 'none'",
            },
        )

    def _step(self, event):
        step = event.data
        if step.step_id == "playback_browser_open" and step.translation_owner == "provider.spotify":
            self.active_playback = step.flow_id
        elif self.active_playback == step.flow_id:
            self.active_playback = None
        if step.type in ("finish", "abort"):
            self.finished[step.flow_id] = {
                "type": str(step.type),
                "reason": (
                    step.reason
                    if step.reason in ("premium_required", "timed_out", "auth_cancelled")
                    else ""
                ),
            }
            if len(self.finished) > 10:
                self.finished.pop(next(iter(self.finished)))

    async def _callback(self, request):
        if request.host != "127.0.0.1:5588" or not request.query.get("code"):
            raise web.HTTPNotFound()
        private = {"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}
        if not self.active_playback:
            return web.Response(
                text=(
                    "Return to the Music Sync tab. If it asks for the local callback "
                    "address, copy this page's full address into that form. Keep it out of chat."
                ),
                headers=private,
            )
        try:
            async with self.mass.http_session.get(
                "http://127.0.0.1:5588/login",
                params={"code": request.query["code"]},
                allow_redirects=False,
                timeout=ClientTimeout(total=5),
            ) as response:
                if response.status != 200:
                    raise web.HTTPBadGateway()
        except ClientError, TimeoutError:
            return web.Response(
                text="Return to Music Sync and use the browser address option.",
                status=409,
                headers=private,
            )
        return web.Response(
            text="Authorization received. Return to the Music Sync tab.",
            headers=private,
        )

    async def _connections(self):
        # get_provider(instance_id) may fall back to another streaming account.
        # Pin a single configured ID and match the exact instance on every scan.
        states, providers = {}, {}
        loaded = {
            p.instance_id: p for p in self.mass.get_providers() if p.available and not p.unloading
        }
        for side, domain in DOMAIN.items():
            configs = await self.mass.config.get_provider_configs(provider_domain=domain)
            if len(configs) > 1:
                states[side] = {"state": "multiple"}
                continue
            if not configs:
                states[side] = {"state": "new"}
                continue
            config = configs[0]
            provider = loaded.get(config.instance_id)
            ready = provider is not None and provider.domain == domain and config.enabled
            states[side] = {"state": "ready" if ready else "offline", "id": config.instance_id}
            if ready:
                providers[side] = provider
        return states, providers

    async def _connect(self, favorite_id):
        states, providers = await self._connections()
        if any(item["state"] == "multiple" for item in states.values()):
            raise AccountChanged("Choose one account per service in Music Assistant.")
        if len(providers) != 2:
            raise SyncError("Both accounts must be connected. Check the services above.")

        def still_connected():
            current = self.mass.get_providers()
            return all(
                p in current
                and p.available
                and not p.unloading
                and sum(other.domain == p.domain for other in current) == 1
                for p in providers.values()
            )

        return {
            "apple": Apple(providers["apple"], favorite_id),
            "spotify": Spotify(providers["spotify"]),
        }, still_connected

    async def control(
        self,
        action: str = "status",
        details: bool = False,
        preview: str = "",
        selected: list[str] | None = None,
        favorite_id: str = "",
        flow_id: str = "",
    ) -> dict:
        """Return progress or start a single authenticated Music Assistant sync operation."""
        if action == "flow":
            if flow_id in self.finished:
                return self.finished[flow_id]
            try:
                step = await self.mass.config.get_setup_flow(flow_id)
                return step.to_dict()
            except Exception:
                return self.finished.get(flow_id, {"type": "abort"})
        try:
            if action != "status":
                self.runner.start(
                    action, preview=preview, selected=selected, favorite_id=favorite_id
                )
            states, _ = await self._connections()
            return {
                **self.runner.status(details),
                "services": states,
                "signing_in": bool(self.mass.config._setup_flows),
            }
        except SyncError as exc:
            return {"message": str(exc)}
