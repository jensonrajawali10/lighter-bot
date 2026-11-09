"""The POSIX half of lbot/singleton.py (flock lock files) and awake.py's no-op off Windows.

On Linux/macOS this exercises the real fcntl. On Windows there is no fcntl, so a small shim built on
msvcrt.locking (byte-range lock on byte 0: exclusive, cross-process, released when the process dies) stands in
for it; the code under test is the same `_posix_acquire` / `_posix_held_elsewhere`.
"""
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

import pytest

from lbot import awake, singleton

ROOT = Path(__file__).resolve().parent.parent

SHIM = textwrap.dedent('''
    import msvcrt, os, sys, types
    m = types.ModuleType("fcntl")
    m.LOCK_SH, m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 1, 2, 4, 8
    def flock(fd, op):
        os.lseek(fd, 0, 0)
        try:
            if op & m.LOCK_UN:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as e:
            raise BlockingIOError(11, "locked") from e
    m.flock = flock
    sys.modules["fcntl"] = m
''')


@pytest.fixture
def posix_env(tmp_path, monkeypatch):
    monkeypatch.setattr(singleton, "RUN_DIR", tmp_path / "run")
    if sys.platform == "win32":
        exec(SHIM, {})
        yield tmp_path
        sys.modules.pop("fcntl", None)
    else:
        yield tmp_path


def child_code(name: str, hold: bool) -> str:
    pre = SHIM if sys.platform == "win32" else ""
    return pre + textwrap.dedent(f'''
        import sys, time
        sys.path.insert(0, {str(ROOT)!r})
        import os
        from pathlib import Path
        from lbot import singleton
        singleton.RUN_DIR = Path(os.environ["LBOT_TEST_RUN_DIR"])
        ok = singleton._posix_acquire({name!r}, True)
        print("ACQ", ok, flush=True)
        if ok and {hold!r}:
            sys.stdin.readline()          # hold the lock until the parent closes our stdin / kills us
    ''')


def test_lock_paths_are_sanitised_and_independent_of_the_environment(monkeypatch, tmp_path):
    monkeypatch.setattr(singleton, "RUN_DIR", tmp_path)
    p = singleton.lock_path("Global\\lbot-live-bot")
    assert p.parent == tmp_path and p.name == "Global_lbot-live-bot.lock"
    monkeypatch.setattr(singleton, "RUN_DIR", None)
    before = singleton.runtime_dir()
    monkeypatch.setenv("LBOT_RUN_DIR", str(tmp_path / "x"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "y"))
    assert singleton.runtime_dir() == before                         # the environment is never consulted
    assert str(before).replace("\\", "/") in ("/run/lock/lbot", "/tmp/lbot-locks")


def test_same_process_second_acquire_fails_and_held_elsewhere(posix_env):
    name = f"Global\\lbot-test-{uuid.uuid4().hex}"
    assert singleton._posix_held_elsewhere(name) is False          # no lock file yet: not held, and none created
    assert not singleton.lock_path(name).exists()
    assert singleton._posix_acquire(name, True) is True
    assert singleton._posix_acquire(name, True) is False
    assert singleton._posix_held_elsewhere(name) is True


def test_lock_is_held_across_processes_and_freed_when_it_dies(posix_env):
    name = f"Global\\lbot-test-{uuid.uuid4().hex}"
    env = {**__import__("os").environ, "LBOT_TEST_RUN_DIR": str(posix_env / "run")}
    holder = subprocess.Popen([sys.executable, "-c", child_code(name, True)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, env=env)
    try:
        assert holder.stdout.readline().strip() == "ACQ True"
        assert singleton._posix_held_elsewhere(name) is True
        assert singleton._posix_acquire(name, True) is False       # second instance refused
        r = subprocess.run([sys.executable, "-c", child_code(name, False)], capture_output=True, text=True, env=env)
        assert "ACQ False" in r.stdout
    finally:
        holder.kill()
        holder.wait()
    assert singleton._posix_held_elsewhere(name) is False          # the kernel freed it with the process
    assert singleton._posix_acquire(name, True) is True


def test_unwritable_runtime_dir_fails_closed_only_when_asked(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setattr(singleton, "RUN_DIR", blocker / "sub")      # a path under a file: cannot be created
    if sys.platform == "win32":
        exec(SHIM, {})
    try:
        assert singleton._posix_acquire("Global\\x", fail_closed=True) is False
        assert singleton._posix_acquire("Global\\x", fail_closed=False) is True
    finally:
        sys.modules.pop("fcntl", None) if sys.platform == "win32" else None


def test_public_api_dispatches_by_platform(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(singleton.sys, "platform", "linux")
    monkeypatch.setattr(singleton, "_posix_acquire", lambda n, fc: calls.append(("a", n, fc)) or True)
    monkeypatch.setattr(singleton, "_posix_held_elsewhere", lambda n: calls.append(("h", n)) or False)
    assert singleton.acquire("Global\\y", fail_closed=True) is True
    assert singleton.held_elsewhere("Global\\y") is False
    assert calls == [("a", "Global\\y", True), ("h", "Global\\y")]


def test_awake_is_a_noop_off_windows(monkeypatch):
    monkeypatch.setattr(awake.sys, "platform", "linux")
    assert awake.hold() is False
    awake.release()
