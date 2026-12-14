"""Provision the private Music Assistant instance inside its unpublished container."""

import json
import sys
import time
import urllib.error
import urllib.request

ROOT = "http://127.0.0.1:8095"


class LocalOnly(urllib.request.HTTPRedirectHandler):
    """Keep local administration requests on the expected loopback port."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


local = urllib.request.build_opener(urllib.request.ProxyHandler({}), LocalOnly())


def request(path, data=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        ROOT + path, json.dumps(data).encode() if data is not None else None, headers
    )
    with local.open(req, timeout=10) as response:
        body = response.read()
    return json.loads(body) if body else None


def setup(password):
    for _ in range(60):
        try:
            info = request("/info")
            break
        except urllib.error.URLError:
            time.sleep(1)
    else:
        raise RuntimeError("Music Assistant did not start")
    if info["server_version"] != "2.10.16" or len(password) != 48:
        raise RuntimeError("Unexpected image version or missing local login")
    credentials = {"username": "musicsync", "password": password}
    try:
        result = request("/setup", {**credentials, "device_name": "Local initialization"})
    except urllib.error.HTTPError as err:
        if err.code != 400:
            raise
        result = request("/auth/login", {"credentials": credentials, "device_name": "Local setup"})
    token = result["token"]
    if not info.get("onboard_done"):
        request("/api", {"command": "config/onboard_complete"}, token)
    request(
        "/api",
        {
            "command": "config/core/save",
            "args": {
                "domain": "webserver",
                "values": {"base_url": ROOT, "server_name": "Music Sync"},
            },
        },
        token,
    )
    info = request("/info")
    if info["base_url"] != ROOT or not info["onboard_done"]:
        raise RuntimeError("Check the advertised callback URL and local setup")
    request("/auth/logout", {}, token)
    return info["server_id"]


if __name__ == "__main__":
    print(setup(sys.stdin.read().strip()))
