"""Exercise the user installer in a temporary home, without systemd calls or real accounts."""

import ast
import stat
import sys
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))
import manage  # noqa: E402
import status  # noqa: E402


@pytest.fixture
def home(tmp_path, monkeypatch):
    data = tmp_path / ".spotify-apple-music-sync"
    unit = tmp_path / ".config/systemd/user" / manage.UNIT
    for key, value in {
        "DATA": data,
        "STORAGE": data / "share",
        "LAUNCHER": data / "Music-Sync.html",
        "PLUGIN": data / "plugin",
        "SERVICE": unit,
        "HOME": tmp_path,
    }.items():
        monkeypatch.setattr(manage, key, value)
    monkeypatch.setattr(manage.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(manage.os, "environ", manage.os.environ.copy())
    monkeypatch.setattr(
        manage, "run", Mock(side_effect=AssertionError("Unexpected system command"))
    )
    yield data


def action(monkeypatch, command):
    monkeypatch.setattr(sys, "argv", ["music-sync", command])
    manage.main()


def test_install_update_launch_and_retire(home, monkeypatch):
    started = False
    commands = []
    login = "f" * 48
    state = {"busy": False, "preview": "", "signing_in": False}
    monkeypatch.setattr(status, "check", lambda directory: state)
    monkeypatch.setattr(status, "ready", lambda directory: state)
    monkeypatch.setattr(manage, "check_ports", lambda: None)
    monkeypatch.setattr(manage.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(manage.secrets, "token_urlsafe", lambda n: login)

    def command(*args, **kwargs):
        nonlocal started
        commands.append(args)
        assert all(login not in arg for arg in args)
        rc = 0
        output = b""
        if args[0] == "systemctl":
            if args[2] == "is-active":
                rc = 0 if started else 3
            if args[2] in ("disable", "stop"):
                started = False
            if args[2] == "enable":
                started = True
        if args[0] == "/usr/bin/podman":
            if args[1] == "run":
                assert "--network=pasta:-t,none,-u,none" in args
                assert not any("--publish" in arg for arg in args)
            if args[1] == "exec":
                assert kwargs["stdin"].read().strip() == login.encode()
                (home / "data/settings.json").write_text("{}")
                output = b"fixture-id\n"
        return CompletedProcess(args, rc, stdout=output)

    monkeypatch.setattr(manage, "run", command)
    action(monkeypatch, "install")
    assert started and manage.PLUGIN.is_dir()
    unit = manage.SERVICE.read_text()
    assert manage.IMAGE in unit and "IMAGE_TO_PIN" not in unit
    assert unit.count("--publish=") == unit.count("--publish=127.0.0.1:") == 2
    assert login not in unit and login in manage.LAUNCHER.read_text()
    for path in [home / "local-login", home / "server-id", manage.LAUNCHER, manage.SERVICE]:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert "LOCAL_PASSWORD" in (manage.DEPLOY / "launcher.html").read_text()
    action(monkeypatch, "open")
    assert commands[-1] == ("xdg-open", str(manage.LAUNCHER))
    for field in ("busy", "preview", "signing_in"):
        state[field] = True
        with pytest.raises(manage.SetupError, match="Finish"):
            action(monkeypatch, "install")
        assert started
        state[field] = False
    action(monkeypatch, "install")
    assert len([cmd for cmd in commands if cmd[:2] == ("/usr/bin/podman", "exec")]) == 1
    assert started and len(list(home.glob("plugin-*.previous"))) == 1
    action(monkeypatch, "stop")
    assert not started
    action(monkeypatch, "uninstall")
    assert not manage.SERVICE.exists() and not manage.LAUNCHER.exists()
    assert (home / "local-login").is_file() and (home / "data/settings.json").is_file()


def test_refuse_unrelated_unit_or_symlink(home):
    manage.SERVICE.parent.mkdir(parents=True)
    manage.SERVICE.write_text("Unrelated user service")
    with pytest.raises(manage.SetupError, match="unrelated"):
        manage.check_identity()
    assert manage.SERVICE.read_text() == "Unrelated user service"
    manage.SERVICE.unlink()
    home.symlink_to(home.parent, target_is_directory=True)
    with pytest.raises(manage.SetupError, match="private"):
        manage.check_identity()


def test_refuse_public_directory_and_unexpected_service(home, monkeypatch):
    home.mkdir()
    home.chmod(0o755)
    with pytest.raises(manage.SetupError, match="private"):
        manage.check_identity()
    home.chmod(0o700)
    (home / "server-id").write_text("expected")
    get = Mock(
        return_value={
            "server_id": "unrelated",
            "base_url": status.ROOT,
            "onboard_done": True,
            "server_version": "2.10.16",
        }
    )
    monkeypatch.setattr(status, "request", get)
    with pytest.raises(RuntimeError, match="instance"):
        status.check(home)
    get.assert_called_once_with("/info")


def test_refuse_root(home, monkeypatch):
    monkeypatch.setattr(manage.os, "geteuid", lambda: 0)
    with pytest.raises(manage.SetupError, match="without sudo"):
        action(monkeypatch, "install")
    assert not home.exists()


def test_host_tools_parse_with_python_310():
    for path in (ROOT / "deploy").glob("*.py"):
        ast.parse(path.read_text(), feature_version=(3, 10))


def test_untrusted_launcher_content_is_rejected(home):
    home.mkdir(mode=0o700)
    (home / "local-login").write_text("A" * 48)
    (home / "server-id").write_text("</script>")
    with pytest.raises(manage.SetupError):
        manage.make_launcher()
    assert not manage.LAUNCHER.exists()
