"""One bot per mode per machine: a named Windows mutex (POSIX: an flock on a lock file) that the OS frees when
its process dies.

(Copied from predictions-cup-bot, mutex names changed.) Two bots on one account would double every
order, so a run refuses to start while another process holds the mutex, whoever launched it
(supervisor, terminal, by hand). Live and testnet have their own names so a testnet run can never
block, or be mistaken for, the live bot.

POSIX: the same names map to lock files `<runtime dir>/<sanitised name>.lock` held with fcntl.flock(LOCK_EX|LOCK_NB)
on a descriptor kept open for the life of the process; the kernel drops the lock when the process dies, so a
crash never leaves a stale lock. The directory is fixed (/run/lock/lbot, else /tmp/lbot-locks; world-writable with the
sticky bit, lock files mode 0666) and does NOT depend on any environment variable, so a bot started by hand and the
systemd service's bot always contend for the same lock, whoever runs them.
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


RUN_DIR: Path | None = None       # tests only; production never reads the environment for this


def runtime_dir() -> Path:
    """ONE fixed, machine-wide directory, independent of environment variables and of how the bot was launched
    (systemd, sudo -u lbot by hand, cron): /run/lock/lbot where /run/lock exists (Linux), else /tmp/lbot-locks."""
    if RUN_DIR is not None:
        return RUN_DIR
    return Path("/run/lock/lbot") if os.path.isdir("/run/lock") else Path("/tmp/lbot-locks")


def lock_path(name: str) -> Path:
    return runtime_dir() / (re.sub(r"[^A-Za-z0-9._-]", "_", name) + ".lock")


def _ensure_dir(d: Path) -> None:
    d.mkdir(parents=True, exist_ok=True)
    try:
        if d.stat().st_mode & 0o7777 != 0o1777:
            os.chmod(d, 0o1777)            # sticky + world-writable, like /tmp: every launcher can create its lock
    except OSError:
        pass


def _posix_acquire(name: str, fail_closed: bool) -> bool:
    import fcntl
    try:
        p = lock_path(name)
        _ensure_dir(p.parent)
        fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o666)
    except PermissionError:
        return False                       # the file exists and is not ours to open: someone else's lock
    except OSError:
        return not fail_closed
    try:
        os.fchmod(fd, 0o666)               # any user (service account, the operator by hand) must see the same lock
    except (OSError, AttributeError):
        pass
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
    except PermissionError:
        return True                        # exists but unreadable: held (as Windows access-denied)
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
