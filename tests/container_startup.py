"""Start a clean account-free instance in a disposable container without host ports."""

import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "deploy"))
import manage  # noqa: E402


def smoke(work):
    data = work / "data"
    data.mkdir()
    plugin = work / "plugin"
    checks = work / "checks"
    checks.mkdir()
    shutil.copytree(PROJECT / "music_sync", plugin, ignore=shutil.ignore_patterns("__pycache__"))
    manage.DATA = work
    manage.STORAGE = Path(os.environ["XDG_DATA_HOME"])
    manage.LAUNCHER = work / "Music-Sync.html"
    manage.provision()
    manage.make_launcher()
    assert manage.LAUNCHER.stat().st_mode & 0o777 == 0o600
    for src in ("status.py", "bootstrap.py"):
        shutil.copyfile(PROJECT / "deploy" / src, checks / src)
    for src in ("local-login", "server-id"):
        shutil.copyfile(work / src, checks / src)
    tag = "music-sync-test-" + secrets.token_hex(8)
    target = "/app/venv/lib/python3.14/site-packages/music_assistant/providers/music_sync"
    manage.run(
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
        f"{data}:/data:Z",
        "--volume",
        f"{plugin}:{target}:ro,Z",
        "--volume",
        f"{checks}:/checks:ro,Z",
        manage.IMAGE,
        stdout=subprocess.DEVNULL,
    )
    try:
        assert not manage.run("/usr/bin/podman", "port", tag, capture_output=True).stdout.strip()
        verify = """from pathlib import Path
import sys
sys.path.insert(0, '/checks')
import status
state=status.ready(Path('/checks'))
assert all(s['state']=='new' for s in state['services'].values())
assert not any(state[k] for k in ('enabled','busy','preview','pending','signing_in','error'))
"""
        manage.run("/usr/bin/podman", "exec", tag, manage.IMAGE_PYTHON, "-c", verify, timeout=120)
        print("Clean startup, authenticated dashboard and disabled sync verified.")
    finally:
        manage.run(
            "/usr/bin/podman", "stop", "--ignore", "--time=30", tag, stdout=subprocess.DEVNULL
        )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        smoke(Path(tmp))
