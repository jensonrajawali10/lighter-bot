"""One bot per mode per machine: a named Windows mutex (POSIX: an flock on a lock file) that the OS frees when
its process dies.

(Copied from predictions-cup-bot, mutex names changed.) Two bots on one account would double every
order, so a run refuses to start while another process holds the mutex, whoever launched it
(supervisor, terminal, by hand). Live and testnet have their own names so a testnet run can never
block, or be mistaken for, the live bot.

POSIX: the same names map to lock files `<runtime dir>/<sanitised name>.lock` held with fcntl.flock(LOCK_EX|LOCK_NB)
on a descriptor kept open for the life of the process; the kernel drops the lock when the process dies, so a
crash never leaves a stale lock. Runtime dir: $LBOT_RUN_DIR, else $XDG_RUNTIME_DIR/lbot, else
<tmp>/lbot-<uid>. The systemd units set LBOT_RUN_DIR=/run/lbot so every service sees the same directory.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

BOT = {"live": "Global\\lbot-live-bot", "testnet": "Global\\lbot-testnet-bot",
       "paper": "Global\\lbot-paper-bot"}
SUPERVISOR = {"live": "Global\\lbot-live-supervisor", "testnet": "Global\\lbot-testnet-supervisor",
              "paper": "Global\\lbot-paper-supervisor"}
_ERROR_ALREADY_EXISTS = 183
_ERROR_ACCESS_DENIED = 5
_SYNCHRONIZE = 0x00100000
_held: list[int] = []        # handles stay open for the life of the process
_held_fds: list[int] = []    # POSIX lock-file descriptors, same lifetime


def runtime_dir() -> Path:
    d = os.environ.get("LBOT_RUN_DIR")
    if d:
        return Path(d)
    x = os.environ.get("XDG_RUNTIME_DIR")
    if x:
        return Path(x) / "lbot"
    return Path(tempfile.gettempdir()) / f"lbot-{os.getuid() if hasattr(os, 'getuid') else 0}"


def lock_path(name: str) -> Path:
    return runtime_dir() / (re.sub(r"[^A-Za-z0-9._-]", "_", name) + ".lock")


def _posix_acquire(name: str, fail_closed: bool) -> bool:
    import fcntl
    try:
        p = lock_path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return not fail_closed
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return False
    except OSError:
        os.close(fd)
        return not fail_closed
    _held_fds.append(fd)
    return True


def _posix_held_elsewhere(name: str) -> bool:
    import fcntl
    try:
        fd = os.open(lock_path(name), os.O_RDONLY)
    except OSError:
        return False                       # no lock file: never taken
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _kernel32():
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.restype = ctypes.c_void_p
    k.OpenMutexW.restype = ctypes.c_void_p
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    return k, ctypes


def acquire(name: str, fail_closed: bool = False) -> bool:
    """True when this process now holds `name`; False when another holder exists. `Global\\` names are
    machine-wide (every logon session, RDP included). If the call itself fails: access denied means a
    holder exists (an elevated process made it); anything else returns `not fail_closed` (paper bots
    run anyway, testnet/live bots refuse)."""
    if sys.platform != "win32":
        return _posix_acquire(name, fail_closed)
    k, ctypes = _kernel32()
    h = k.CreateMutexW(None, False, name)
    if not h:
        if ctypes.get_last_error() == _ERROR_ACCESS_DENIED:
            return False
        return not fail_closed
    if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
        k.CloseHandle(h)
        return False
    _held.append(h)
    return True


def held_elsewhere(name: str) -> bool:
    """True when some process holds `name` (for the supervisor, which never takes BOT)."""
    if sys.platform != "win32":
        return _posix_held_elsewhere(name)
    k, ctypes = _kernel32()
    h = k.OpenMutexW(_SYNCHRONIZE, False, name)
    if not h:
        # access denied means it exists but belongs to an elevated process: held (as in acquire())
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
    k.CloseHandle(h)
    return True
