"""Exercise the real dashboard plus Runner against isolated libraries. No network."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from test_engine import LIKES, Rejected, Service, track  # noqa: E402

ASSETS = {
    "/sync": ("index.html", "text/html"),
    "/sync.js": ("sync.js", "text/javascript"),
    "/sync.css": ("sync.css", "text/css"),
}


async def serve_asset(route, path):
    filename, content_type = ASSETS[path]
    return await route.fulfill(
        content_type=content_type + "; charset=utf-8",
        body=(PROJECT / "music_sync" / filename).read_bytes(),
    )


async def check_connections(browser, folder):
    """Exercise the continuation steps beyond the real providers' sign-in screens."""
    context = await browser.new_context(
        viewport={"width": 390, "height": 844}, service_workers="block"
    )
    page = await context.new_page()
    page.set_default_timeout(8000)
    services = {"apple": {"state": "new"}, "spotify": {"state": "new"}}
    playback = (
        "https://accounts.spotify.com/authorize?redirect_uri=http%3A%2F%2F127.0.0.1%3A5588%2Flogin"
    )
    sequence = [
        ("config/providers/setup", {"provider_domain": "spotify"}, "external", "authenticate"),
        ("music_sync/control", None, "form", "playback_backend"),
        ("config/flows/submit", {"playback_backend": "librespot"}, "form", "playback_auth"),
        (
            "config/flows/submit",
            {"playback_auth_method": "browser"},
            "external",
            "playback_browser_open",
        ),
        ("music_sync/control", None, "form", "playback_browser"),
        (
            "config/flows/submit",
            {"playback_callback_url": "http://127.0.0.1:5588/login?code=fixture"},
            "form",
            "developer_optin",
        ),
        ("config/flows/submit", {"use_developer_key": False}, "finish", "spotify"),
        ("config/providers/setup", {"provider_domain": "apple_music"}, "form", "user"),
        ("config/flows/submit", {}, "external", "musickit"),
        ("music_sync/control", None, "finish", "apple"),
    ]
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    async def serve(route):
        url = urlsplit(route.request.url)
        assert url.netloc == "127.0.0.1:8095"
        if url.path in ASSETS:
            return await serve_asset(route, url.path)
        assert url.path == "/api" and route.request.headers["authorization"] == "Bearer test"
        body = route.request.post_data_json
        args = body["args"]
        if body["command"] == "music_sync/control" and args.get("action") != "flow":
            return await route.fulfill(
                json={"services": services, "busy": False, "enabled": False, "choices": []}
            )
        command, expected, step_type, step_id = sequence.pop(0)
        assert body["command"] == command
        if command != "config/providers/setup":
            assert args["flow_id"] == "test-flow"
        if expected is not None:
            assert args.get("values", args) == expected
        if step_type == "finish":
            services[step_id]["state"] = "ready"
        return await route.fulfill(
            json={
                "flow_id": "test-flow",
                "type": step_type,
                "step_id": step_id,
                "url": "http://127.0.0.1:8095/apple_music_auth/start"
                if step_id == "musickit"
                else playback,
                "translation_params": [playback],
            }
        )

    await context.route("**/*", serve)
    await page.goto("http://127.0.0.1:8095/sync#session=test")
    await page.locator("#spotify button").click()
    await page.get_by_text("Sign in to Spotify", exact=True).wait_for()
    await page.get_by_role("button", name="Use librespot").click()
    await page.get_by_role("button", name="Continue").click()
    await page.get_by_text("Approve Spotify playback", exact=True).wait_for()
    await page.locator("#reopen").wait_for()
    await page.locator("#address").fill("http://example.invalid/login?code=fixture")
    await page.locator("#proceed").click()
    await page.get_by_text("Use the full local address", exact=False).wait_for()
    await page.locator("#address").fill("http://127.0.0.1:5588/login?code=fixture")
    assert not await page.locator("#flowError").is_visible()
    await page.screenshot(path=folder / "callback-390.png", full_page=True)
    await page.locator("#proceed").click()
    await page.get_by_role("button", name="Finish", exact=True).click()
    await page.locator("#spotify").get_by_text("Connected", exact=True).wait_for()
    assert await page.locator("#run").is_disabled()
    await page.locator("#apple button").click()
    await page.get_by_role("button", name="Continue").click()
    await page.get_by_role("button", name="Open Apple Music").wait_for()
    await page.locator("#apple").get_by_text("Connected", exact=True).wait_for()
    assert await page.locator("#run").is_enabled() and not sequence and not errors
    await context.close()
    print("Checked simulated sign-in continuations and the late browser callback")


async def check(browser, folder, width, height, scratch, *, demo=False):
    context = await browser.new_context(
        viewport={"width": width, "height": height}, service_workers="block"
    )
    page = await context.new_page()
    page.set_default_timeout(10000)
    service = Service(scratch / f"state{width}.sqlite")
    runner = service.runner
    service.sp.populate(LIKES, [1, 2, 3, 99999])
    service.am.populate(LIKES, [2, 4, 5])
    service.am.populate("am1", [4, 3, 5], "Morning commute")
    service.sp.populate("sp1", [1, 2], "Morning commute")
    service.am.populate("am2", [7, 8], "Quiet hours")
    service.sp.populate("sp2", [9, 10], "Running", public=True)
    service.sp.populate("sp3", [4, 5], "Piano & strings")
    service.sp.populate("sp4", [6], "Late-night drive" if demo else "<img src=x onerror=alert(0)>")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    async def serve(route):
        url = urlsplit(route.request.url)
        assert url.netloc == "127.0.0.1:8095"
        if url.path in ASSETS:
            return await serve_asset(route, url.path)
        assert url.path == "/api" and route.request.method == "POST"
        assert route.request.headers["authorization"] == "Bearer test"
        body = route.request.post_data_json
        assert body["command"] == "music_sync/control"
        args = body["args"]
        action = args.pop("action", "status")
        details = args.pop("details", False)
        if action != "status":
            runner.start(action, **args)
        return await route.fulfill(
            json={
                **runner.status(details),
                "services": {"spotify": {"state": "ready"}, "apple": {"state": "ready"}},
            }
        )

    await context.route("**/*", serve)
    await page.goto("http://127.0.0.1:8095/sync#session=test")
    await page.locator("#run").click()
    await page.evaluate("refresh()")
    await page.locator("#enable").wait_for()
    assert not service.am.writes and not service.sp.writes
    assert not await page.get_by_label("Include Running").is_checked()
    assert await page.get_by_label("Include Quiet hours").is_checked()
    await page.get_by_label("Include Quiet hours").uncheck()
    assert await page.locator("#lists img").count() == 0
    if demo:
        # Only the synthetic preview is used in the README. Never capture a real session.
        await page.mouse.move(0, 0)
        await page.evaluate("document.activeElement.blur()")
        box = await page.locator("#summary").bounding_box()
        assert box and box["y"] + box["height"] < height - 30
        await page.screenshot(
            path=folder / "dashboard.png",
            clip={"x": 0, "y": 0, "width": width, "height": int(box["y"] + box["height"] + 30)},
        )
    await page.locator("#skipped summary").click()
    await page.locator("#proposed summary").click()
    assert "12 song additions" in await page.locator("#summaryText").inner_text()
    assert "Recording matches (12)" in await page.locator("#proposed summary").inner_text()
    assert "Quiet hours" not in await page.locator("#proposed").inner_text()
    assert "Running" not in await page.locator("#proposed").inner_text()
    assert not await page.evaluate("document.body.scrollWidth > innerWidth")
    assert "No reliable match" in await page.locator("#skipped").inner_text()
    await page.screenshot(path=folder / f"preview-{width}.png", full_page=True)
    on_second = asyncio.Event()
    resume = asyncio.Event()

    async def hold_second_star():
        if len(service.am.writes) == 2:
            on_second.set()
            await asyncio.wait_for(resume.wait(), timeout=15)

    service.am.before = hold_second_star
    await page.locator("#enable").click()
    await asyncio.wait_for(on_second.wait(), timeout=5)
    await page.evaluate("refresh()")
    await page.get_by_text("Apple Music favorites · 1 of 2 submitted", exact=True).wait_for()
    assert await page.locator("#last").is_hidden()
    assert await page.locator("#run").is_disabled()
    assert not await page.evaluate("document.body.scrollWidth > innerWidth")
    await page.screenshot(path=folder / f"import-{width}.png", full_page=True)
    resume.set()
    await runner.job
    await page.evaluate("refresh()")
    await page.get_by_text("Two-way sync is on").wait_for()
    await page.screenshot(path=folder / f"active-{width}.png", full_page=True)
    assert runner.enabled and not runner.error
    assert len(service.sp.items["sp1"]) == 5 and len(service.am.items["am1"]) == 5
    assert not any(p.name == "Quiet hours" for p in service.sp.playlists.values())
    assert not any(p.name == "Running" for p in service.am.playlists.values())

    async def rejected_star():
        raise Rejected("Apple Music rejected the request while adding favorites (HTTP 400).")

    service.am.before = rejected_star
    service.sp.items[LIKES].insert(0, track("spotify", 42))
    await page.locator("#run").click()
    await page.evaluate("refresh()")
    await page.get_by_text("The last sync stopped early").wait_for()
    assert await page.locator("#state").inner_text() == "Needs attention"
    assert "HTTP 400" in await page.locator("#error").inner_text()
    assert "Last completed sync" in await page.locator("#last").inner_text()
    assert not await page.evaluate("document.body.scrollWidth > innerWidth")
    await page.screenshot(path=folder / f"interrupted-{width}.png", full_page=True)
    service.am.before = None
    await page.locator("#run").click()
    await page.evaluate("refresh()")
    await page.get_by_text("Two-way sync is on").wait_for()
    assert await page.locator("#error").is_hidden()
    assert service.am.codes(LIKES).count(42) == 1
    await page.locator("#pause").click()
    await page.get_by_text("Sync off", exact=True).wait_for()
    assert not runner.enabled
    assert not errors, errors
    await runner.shutdown()
    service.db.close()
    await context.close()
    print("Checked preview, selection, two-way enablement and pause at", width)


async def run():
    with TemporaryDirectory() as temporary:
        folder = Path(os.environ.get("SYNC_TEST_ARTIFACTS", temporary))
        await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
        async with async_playwright() as manager:
            browser = await manager.chromium.launch(
                headless=True, executable_path=os.environ.get("CHROMIUM_BIN")
            )
            await check_connections(browser, folder)
            await check(browser, folder, 1080, 1600, Path(temporary), demo=True)
            for width, height in ((1320, 900), (390, 844), (320, 680)):
                await check(browser, folder, width, height, Path(temporary))
            await browser.close()


if __name__ == "__main__":
    asyncio.run(run())
