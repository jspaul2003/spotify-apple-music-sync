"""Check the private plugin without exposing credentials, identities or library content."""

import time
import urllib.error

from bootstrap import ROOT, local, request


def check(directory):
    info = request("/info")
    if info["base_url"] != ROOT or not info["onboard_done"] or info["server_version"] != "2.10.16":
        raise RuntimeError("Unexpected service")
    if info["server_id"] != (directory / "server-id").read_text().strip():
        raise RuntimeError("Unexpected Music Assistant instance")
    with local.open(ROOT + "/sync", timeout=4) as page:
        if b"<title>Music Sync" not in page.read(1024):
            raise RuntimeError("Missing dashboard")
    command = {"command": "music_sync/control", "args": {}}
    try:
        request("/api", command)
    except urllib.error.HTTPError as exc:
        if exc.code != 401:
            raise
    else:
        raise RuntimeError("Unauthenticated status call accepted")
    secret = (directory / "local-login").read_text().strip()
    token = request(
        "/auth/login",
        {
            "credentials": {"username": "musicsync", "password": secret},
            "device_name": "Music Sync readiness",
        },
    )["token"]
    try:
        state = request("/api", command, token)
        if set(state["services"]) != {"apple", "spotify"}:
            raise RuntimeError("Unexpected plugin response")
        return state
    finally:
        request("/auth/logout", {}, token)


def ready(directory):
    deadline = time.monotonic() + 60
    while True:
        try:
            return check(directory)
        except (OSError, ValueError, KeyError, RuntimeError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def display(state):
    for key, label in (("spotify", "Spotify"), ("apple", "Apple Music")):
        print(f"{label} — {state['services'][key]['state']}")
    print("Sync enabled" if state["enabled"] else "Sync off")
    if state["busy"]:
        print("Scan in progress")
    if state["pending"]:
        print("Batches awaiting confirmation", state["pending"])
    if state["error"]:
        print("Open the dashboard to review the last error.")
