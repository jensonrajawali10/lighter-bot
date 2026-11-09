"""Small helpers for the slow paper/monitor processes that share this laptop with the live bot: public REST over urllib,
below-normal priority, and the available-memory reading the loops pause on (orchestrator rule: pause below 700 MB).
"""
from __future__ import annotations

import json
import sys
import time
import urllib.parse
import urllib.request

MIN_AVAIL_MB = 700


class Http:
    """Public REST over urllib (no aiohttp loop for a process that makes a few calls an hour). Retries, then raises."""

    def __init__(self, base: str, timeout: float = 15.0, tries: int = 3):
        self.base, self.timeout, self.tries = base.rstrip("/"), timeout, tries

    def get(self, path: str, params: dict | None = None) -> dict:
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        err = None
        for i in range(self.tries):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "lbot-public"})
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.loads(r.read().decode())
            except Exception as e:  # noqa: BLE001 - retried, then raised
                err = e
                time.sleep(2.0 * (i + 1))
        raise RuntimeError(f"GET {path} failed: {err}")


def set_below_normal() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetCurrentProcess.restype = ctypes.c_void_p      # the pseudo-handle is -1: 64 bits, or the call fails
        k.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k.SetPriorityClass.restype = ctypes.c_int
        return bool(k.SetPriorityClass(k.GetCurrentProcess(), 0x00004000))  # BELOW_NORMAL_PRIORITY_CLASS
    except Exception:  # noqa: BLE001
        return False


def avail_mb() -> float | None:
    if sys.platform != "win32":
        try:                                       # Linux: MemAvailable; other POSIX: unknown
            with open("/proc/meminfo", encoding="ascii") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        return int(line.split()[1]) / 1024
        except (OSError, ValueError, IndexError):
            pass
        return None
    try:
        import ctypes

        class MS(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = MS()
        m.dwLength = ctypes.sizeof(MS)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        return m.ullAvailPhys / 2 ** 20
    except Exception:  # noqa: BLE001
        return None
