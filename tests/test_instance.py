"""One window without the session bus: the lock and the socket in the runtime directory."""

import os
import re
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from vless_vpn import __version__, app
from vless_vpn.instance import Instance

ROOT = Path(__file__).resolve().parent.parent
OWN_SNAP = {"SNAP": "/snap/vless-vpn/x1", "SNAP_NAME": "vless-vpn", "SNAP_INSTANCE_NAME": "vless-vpn"}
OTHER_SNAP = {"SNAP": "/snap/code/1", "SNAP_NAME": "code", "SNAP_INSTANCE_NAME": "code"}


@pytest.fixture
def make(tmp_path, monkeypatch):
    """Instances as separate launches would create them; everything is closed after the test."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    made = []

    def _make(wait=5.0):
        made.append(Instance("test.App", wait=wait))
        return made[-1]

    yield _make
    for i in made:
        i.close()


def serve(instance, seen):
    """What the main loop does: answer every launch that comes to the socket."""

    def run():
        while True:
            try:
                instance.answer(seen.append)
            except (OSError, ValueError, AttributeError):
                return

    threading.Thread(target=run, daemon=True).start()


def test_second_launch_hands_over_its_token(make):
    first, seen = make(), []
    assert first.claim() is True
    serve(first, seen)
    assert make().claim("token-1") is False
    assert make().claim() is False
    assert seen == ["token-1", ""]


def test_only_this_user_can_reach_the_socket(make, tmp_path):
    assert make().claim()
    files = sorted(tmp_path.iterdir())
    assert [f.name for f in files] == ["test.App.lock", "test.App.sock"]
    assert [stat.S_IMODE(f.stat().st_mode) for f in files] == [0o600, 0o600]


def test_socket_left_by_a_killed_window_does_not_block_the_start(make, tmp_path):
    code = (
        "import sys, time; from vless_vpn.instance import Instance; i = Instance('test.App');"
        "print(i.claim(), flush=True); time.sleep(60)"
    )
    p = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "True"
    p.send_signal(signal.SIGKILL)
    p.wait()
    p.stdout.close()
    assert (tmp_path / "test.App.sock").exists()  # nobody cleaned up

    first, seen = make(), []
    started = time.monotonic()
    assert first.claim() is True
    assert time.monotonic() - started < 1
    serve(first, seen)
    assert make().claim("again") is False and seen == ["again"]


def test_simultaneous_launches_give_one_window(make):
    launches, results, seen = [make() for _ in range(8)], [], []
    barrier = threading.Barrier(len(launches))

    def launch(instance):
        barrier.wait()
        mine = instance.claim("t")
        if mine:
            time.sleep(0.2)  # the window is being built, the others wait
            serve(instance, seen)
        results.append(mine)

    threads = [threading.Thread(target=launch, args=(i,)) for i in launches]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(results) == [False] * 7 + [True] and seen == ["t"] * 7


def test_launch_while_the_window_is_closing_opens_a_new_one(make):
    closing, late, result = make(), make(), []
    assert closing.claim()
    t = threading.Thread(target=lambda: result.append(late.claim()))
    t.start()
    time.sleep(0.2)  # the launch waits for an answer that will not come
    closing.close()
    t.join(5)
    assert result == [True]


def test_window_that_does_not_answer_does_not_block_the_start(make):
    assert make().claim()
    started = time.monotonic()
    assert make(wait=0.3).claim() is True
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("value", [None, "", "relative", "/nonexistent/dir"])
def test_no_runtime_directory_still_opens_the_window(monkeypatch, value):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    if value is not None:
        monkeypatch.setenv("XDG_RUNTIME_DIR", value)
    i = Instance("test.App")
    assert i.claim() is True
    i.watch(lambda token: None)
    i.close()


@pytest.mark.parametrize("mode", [0o500, 0o777])
def test_unusable_or_shared_runtime_directory_still_opens_the_window(make, tmp_path, mode):
    tmp_path.chmod(mode)
    try:
        assert make().claim() is True
        assert not list(tmp_path.iterdir())
    finally:
        tmp_path.chmod(0o700)


def test_garbage_in_the_socket_does_not_stop_the_answers(make, tmp_path):
    first, seen = make(), []
    assert first.claim()
    for data in (b"", b"\xff\xfe\n", b"x" * 100000):
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(str(tmp_path / "test.App.sock"))
            try:
                s.sendall(data)
                s.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            t = threading.Thread(target=first.answer, args=(seen.append,))
            t.start()
            t.join(5)
            assert not t.is_alive()
    assert seen == []
    serve(first, seen)
    assert make().claim("ok") is False and seen == ["ok"]


def in_app(code, env):
    clean = {k: v for k, v in os.environ.items() if not k.startswith("SNAP")}
    r = subprocess.run(
        [sys.executable, "-c", "from vless_vpn import app, store\n" + code],
        env={**clean, **env}, cwd=ROOT, capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.mark.parametrize("env, unique", [({}, True), (OWN_SNAP, False), (OTHER_SNAP, True)])
def test_session_bus_is_not_used_only_inside_our_snap(env, unique, tmp_path):
    code = (
        "from gi.repository import Gio\n"
        "f = app.App(store.Settings()).get_flags()\n"
        "print(not f & Gio.ApplicationFlags.NON_UNIQUE, app.SNAP_NAME)"
    )
    assert in_app(code, {**env, "XDG_CONFIG_HOME": str(tmp_path)}) == f"{unique} vless-vpn"


def test_second_launch_in_the_snap_exits_with_zero_and_opens_nothing(make, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_ACTIVATION_TOKEN", "wayland-token")
    monkeypatch.setattr(app, "IN_SNAP", True)
    monkeypatch.setattr(app, "APP_ID", "test.App")
    monkeypatch.setattr(app, "App", lambda *a: pytest.fail("a second window"))
    first, seen = make(), []
    assert first.claim()
    serve(first, seen)
    assert app.main(["vless-vpn"]) == 0
    assert seen == ["wayland-token"]
    assert app.main(["vless-vpn", "--version"]) == 0
    assert len(seen) == 1  # --version does not touch the window


def test_snap_asks_for_no_name_on_the_bus():
    text = (ROOT / "snap" / "snapcraft.yaml").read_text()
    assert "dbus" not in text and "slots:" not in text


def test_version_is_the_same_everywhere():
    def first(pattern, name):
        return re.search(pattern, (ROOT / name).read_text(), re.M).group(1)

    assert first(r'^version = "(.+)"', "pyproject.toml") == __version__
    assert first(r"^## (\S+)", "CHANGELOG.md") == __version__
    metainfo = "data/io.github.AlionaVarec.VlessVpn.metainfo.xml"
    assert first(r'<release version="(.+?)"', metainfo) == __version__
