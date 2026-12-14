"""Manage a dedicated, loopback-only Music Assistant instance as the current user."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.error import URLError

import status

DEPLOY = Path(__file__).resolve().parent
ROOT = DEPLOY.parent
HOME = Path.home()
DATA = HOME / ".spotify-apple-music-sync"
STORAGE = DATA / "share"
UNIT = "spotify-apple-music-sync.service"
SERVICE = HOME / ".config/systemd/user" / UNIT
MARKER = "# Managed by spotify-apple-music-sync"
IMAGE = (DEPLOY / "image").read_text().strip()
LAUNCHER = DATA / "Music-Sync.html"
PLUGIN = DATA / "plugin"
IMAGE_PYTHON = "/app/venv/bin/python"


class SetupError(Exception):
    """A safe message for the terminal."""


def run(*command, check=True, **options):
    if command[0] == "/usr/bin/podman":
        options["env"] = {**os.environ, "XDG_DATA_HOME": str(STORAGE)}
    return subprocess.run(command, check=check, **options)


def systemctl(*args, check=True):
    return run("systemctl", "--user", *args, check=check).returncode == 0


def write_private(target, content):
    with tempfile.NamedTemporaryFile(dir=target.parent, mode="w", delete=False) as handle:
        handle.write(content)
    try:
        os.replace(handle.name, target)
    finally:
        Path(handle.name).unlink(missing_ok=True)


def check_identity():
    if sys.platform != "linux" or os.geteuid() == 0:
        raise SetupError("Use a normal Linux desktop account without sudo.")
    if DATA.is_symlink() or (
        DATA.exists()
        and (not DATA.is_dir() or DATA.stat().st_uid != os.getuid() or DATA.stat().st_mode & 0o077)
    ):
        raise SetupError(f"Expected a private directory owned by you at {DATA}.")
    if SERVICE.is_symlink() or (
        SERVICE.exists() and not SERVICE.read_text().startswith(MARKER + "\n")
    ):
        raise SetupError(f"An unrelated systemd unit already exists at {SERVICE}.")
    if not re.fullmatch(r"ghcr\.io/music-assistant/server@sha256:[a-f0-9]{64}", IMAGE):
        raise SetupError("Invalid Music Assistant image pin.")
    os.environ["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"


def check_ports():
    blocked = []
    for port in (8095, 5588):
        with socket.socket() as listener:
            try:
                listener.bind(("127.0.0.1", port))
            except OSError:
                blocked.append(str(port))
    if blocked:
        raise SetupError(
            "Busy loopback ports " + ", ".join(blocked) + ". Leave other services intact."
        )


def prerequisites():
    missing = [name for name in ("/usr/bin/podman", "pasta", "systemctl") if not shutil.which(name)]
    if missing:
        raise SetupError("Install these prerequisites first — " + ", ".join(missing))
    if run(
        "systemctl",
        "--user",
        "show",
        "--property=Version",
        "--value",
        check=False,
        stdout=subprocess.DEVNULL,
    ).returncode:
        raise SetupError("A running systemd user manager is required.")
    active = SERVICE.exists() and systemctl("is-active", "--quiet", UNIT, check=False)
    if not active:
        check_ports()
    if (DATA / "data/settings.json").exists() and not (DATA / "local-login").is_file():
        raise SetupError("Existing settings found without the local login. Restore your backup.")
    return active


def provision():
    """Initialize the administrator inside a temporary container with no published ports."""
    identity = DATA / "server-id"
    credentials = DATA / "local-login"
    settings = DATA / "data/settings.json"
    if identity.is_file():
        if not settings.is_file() or not credentials.is_file():
            raise SetupError("Incomplete installation. Restore the missing files from a backup.")
        return
    if not credentials.exists():
        write_private(credentials, secrets.token_urlsafe(36) + "\n")
    tag = "music-sync-init-" + secrets.token_hex(8)
    run(
        "/usr/bin/podman",
        "run",
        "--name",
        tag,
        "--rm",
        "--detach",
        "--pull=never",
        "--network=pasta:-t,none,-u,none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--volume",
        f"{DATA}/data:/data:Z",
        IMAGE,
        stdout=subprocess.DEVNULL,
    )
    try:
        if run("/usr/bin/podman", "port", tag, capture_output=True).stdout.strip():
            raise SetupError("Provisioning requires an isolated container.")
        with credentials.open("rb") as handle:
            result = run(
                "/usr/bin/podman",
                "exec",
                "-i",
                tag,
                IMAGE_PYTHON,
                "-c",
                (DEPLOY / "bootstrap.py").read_text(),
                stdin=handle,
                stdout=subprocess.PIPE,
                timeout=150,
            )
        server_id = result.stdout.decode().strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", server_id):
            raise SetupError("Music Assistant did not return a valid server ID.")
    finally:
        run("/usr/bin/podman", "stop", "--ignore", "--time=30", tag)
    if not settings.is_file():
        raise SetupError("Music Assistant did not save its settings.")
    write_private(identity, server_id + "\n")


def make_launcher():
    secret = (DATA / "local-login").read_text().strip()
    identity = (DATA / "server-id").read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{48}", secret) or not re.fullmatch(
        r"[A-Za-z0-9_-]{1,128}", identity
    ):
        raise SetupError("Invalid local login or server ID. Check your installation.")
    template = (DEPLOY / "launcher.html").read_text()
    output = template.replace("EXPECTED_SERVER", json.dumps(identity)).replace(
        "LOCAL_PASSWORD", json.dumps(secret)
    )
    write_private(LAUNCHER, output)


def install():
    active = prerequisites()
    DATA.mkdir(mode=0o700, exist_ok=True)
    for path in (DATA / "data", DATA / "share", SERVICE.parent):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if run("/usr/bin/podman", "image", "exists", IMAGE, check=False).returncode:
        print("Downloading the pinned Music Assistant image…", flush=True)
        run("/usr/bin/podman", "pull", IMAGE)
    if active and not (DATA / "server-id").is_file():
        raise SetupError("The existing service has no saved server ID. Restore your backup.")
    provision()
    if active:
        state = status.check(DATA)
        if state["busy"] or state["signing_in"] or state["preview"]:
            raise SetupError("Finish the current scan, sign-in or preview before updating.")
    # Stage the plugin on the same filesystem and replace it only after the service stops.
    plugin = Path(tempfile.mkdtemp(prefix="plugin-", dir=DATA))
    for src in (ROOT / "music_sync").iterdir():
        if src.suffix in (".py", ".json", ".js", ".html", ".css") and src.is_file():
            shutil.copyfile(src, plugin / src.name)
    unit = (DEPLOY / UNIT).read_text().replace("IMAGE_TO_PIN", IMAGE)
    if active:
        systemctl("stop", UNIT)
    if PLUGIN.exists():
        PLUGIN.rename(plugin.with_suffix(".previous"))
    plugin.rename(PLUGIN)
    write_private(SERVICE, unit)
    systemctl("daemon-reload")
    systemctl("enable", "--now", UNIT)
    status.ready(DATA)
    make_launcher()
    print("Music Sync is ready. Run ./music-sync open to connect your accounts.")


def main():
    parser = argparse.ArgumentParser(prog="./music-sync", description=__doc__)
    parser.add_argument(
        "action", choices=["check", "install", "open", "status", "start", "stop", "uninstall"]
    )
    args = parser.parse_args()
    check_identity()
    if args.action == "check":
        prerequisites()
        print("Prerequisites and loopback ports look good. Run ./music-sync install.")
    elif args.action == "install":
        install()
    elif not SERVICE.is_file():
        raise SetupError("Music Sync is not installed for this user. Run ./music-sync install.")
    elif args.action == "open":
        status.check(DATA)
        make_launcher()
        if shutil.which("xdg-open"):
            run("xdg-open", str(LAUNCHER))
        else:
            print("Open this private file in a browser on this computer:", LAUNCHER.as_uri())
    elif args.action == "status":
        if systemctl("is-active", "--quiet", UNIT, check=False):
            status.display(status.check(DATA))
        else:
            print("Music Sync is stopped. Run ./music-sync start to resume.")
    elif args.action == "start":
        if not systemctl("is-active", "--quiet", UNIT, check=False):
            check_ports()
        systemctl("enable", "--now", UNIT)
        status.display(status.ready(DATA))
    elif args.action in ("stop", "uninstall"):
        systemctl("disable", "--now", UNIT)
        if args.action == "uninstall":
            SERVICE.unlink()
            systemctl("daemon-reload")
            LAUNCHER.unlink(missing_ok=True)
            print(f"Service removed. Private account data and history remain in {DATA}.")


if __name__ == "__main__":
    try:
        main()
    except SetupError as exc:
        raise SystemExit(str(exc)) from None
    except (
        OSError,
        URLError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        RuntimeError,
    ) as exc:
        raise SystemExit(
            f"Music Sync could not complete the request ({type(exc).__name__}). "
            "See the troubleshooting section of README.md."
        ) from None
