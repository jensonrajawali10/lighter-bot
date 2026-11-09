"""Soak drills: freeze a running bot process to rehearse a laptop sleep or a RAM stall, and find bot processes.

    python tools/drill.py find [--match dn-soak-xmr]          list bot processes (pid, command line)
    python tools/drill.py freeze --pid 1234 --seconds 90      suspend that process, then resume it
    python tools/drill.py freeze --match dn-soak-xmr --seconds 90
                                                              suspend every BOT process (not the supervisor) whose
                                                              command line contains the text, then resume them

On Windows a venv's python.exe is a launcher that starts the real interpreter as a child: both show up with the
same command line, and `--match` freezes both (freezing only the launcher would freeze nothing that matters).

A frozen process stops every loop at once, which is what a sleep does. The bot should log a `stall` with about the
frozen seconds, re-sync with the venue, alert, and carry on (no FATAL restart, no lost positions). Keep `--seconds`
under the supervisor's quiet-log limit (120 s for the pair bot) unless the drill is about that watchdog.

PAPER RUNS ONLY. The tool refuses a process whose command line contains `--live` or `--mode live`.
Windows: NtSuspendProcess / NtResumeProcess. POSIX: SIGSTOP / SIGCONT.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

PROCESS_SUSPEND_RESUME = 0x0800
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def bot_processes(match: str = "") -> list[tuple[int, str]]:
    """Python processes whose command line looks like an lbot bot or supervisor (and contains `match`)."""
    if sys.platform == "win32":
        ps = ("Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
              "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }")
        out = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                             timeout=60).stdout
    else:
        out = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True, timeout=60).stdout
        out = "\n".join("\t".join(line.strip().split(None, 1)) for line in out.splitlines() if line.strip())
    rows = []
    for line in out.splitlines():
        if "\t" not in line:
            continue
        pid_s, cmd = line.split("\t", 1)
        if not pid_s.strip().isdigit():
            continue
        if ("-m lbot" in cmd or "run_bot.py" in cmd or "run_dn.py" in cmd) and match in cmd:
            rows.append((int(pid_s), cmd.strip()))
    return rows


def _command_line(pid: int) -> str:
    for p, cmd in bot_processes():
        if p == pid:
            return cmd
    return ""


def _check(pid: int) -> None:
    cmd = _command_line(pid)
    if not cmd:
        raise SystemExit(f"pid {pid} is not an lbot bot process (see `drill.py find`)")
    if "--live" in cmd or "--mode live" in cmd:
        raise SystemExit("refused: that process is a LIVE bot")


def freeze_many(pids: list[int], seconds: float) -> None:
    """Freeze several processes for the same window (a venv launcher and its interpreter child)."""
    for pid in pids:
        _check(pid)
    if sys.platform != "win32":
        import signal
        for pid in pids:
            os.kill(pid, signal.SIGSTOP)
        t0 = time.time()
        print(f"froze pids {pids} for {seconds:.0f} s", flush=True)
        try:
            time.sleep(seconds)
        finally:
            for pid in pids:
                os.kill(pid, signal.SIGCONT)
            print(f"resumed pids {pids} after {time.time() - t0:.1f} s", flush=True)
        return
    import ctypes
    k32, nt = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("ntdll")
    k32.OpenProcess.restype = ctypes.c_void_p
    handles = []
    try:
        for pid in pids:
            h = k32.OpenProcess(PROCESS_SUSPEND_RESUME | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                raise SystemExit(f"OpenProcess({pid}) failed (error {ctypes.get_last_error()})")
            handles.append(h)
        for h in handles:
            nt.NtSuspendProcess(ctypes.c_void_p(h))
        t0 = time.time()
        print(f"froze pids {pids} at {time.strftime('%H:%M:%S')} for {seconds:.0f} s", flush=True)
        try:
            time.sleep(seconds)
        finally:
            for h in handles:
                nt.NtResumeProcess(ctypes.c_void_p(h))
            print(f"resumed pids {pids} after {time.time() - t0:.1f} s", flush=True)
    finally:
        for h in handles:
            k32.CloseHandle(ctypes.c_void_p(h))


def freeze(pid: int, seconds: float) -> None:
    _check(pid)
    if sys.platform == "win32":
        import ctypes
        k32, nt = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("ntdll")
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(PROCESS_SUSPEND_RESUME | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            raise SystemExit(f"OpenProcess failed (error {ctypes.get_last_error()})")
        try:
            st = nt.NtSuspendProcess(ctypes.c_void_p(h))
            if st != 0:
                raise SystemExit(f"NtSuspendProcess failed (status {st:#x})")
            t0 = time.time()
            print(f"froze pid {pid} at {time.strftime('%H:%M:%S')} for {seconds:.0f} s", flush=True)
            try:
                time.sleep(seconds)
            finally:
                nt.NtResumeProcess(ctypes.c_void_p(h))
                print(f"resumed pid {pid} after {time.time() - t0:.1f} s", flush=True)
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    else:
        import signal
        os.kill(pid, signal.SIGSTOP)
        t0 = time.time()
        print(f"froze pid {pid} for {seconds:.0f} s", flush=True)
        try:
            time.sleep(seconds)
        finally:
            os.kill(pid, signal.SIGCONT)
            print(f"resumed pid {pid} after {time.time() - t0:.1f} s", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find")
    f.add_argument("--match", default="")
    z = sub.add_parser("freeze")
    z.add_argument("--pid", type=int)
    z.add_argument("--match", default=None, help="freeze every bot process (-m lbot) whose command line has this")
    z.add_argument("--seconds", type=float, default=90.0)
    a = ap.parse_args()
    if a.cmd == "find":
        for pid, cmd in bot_processes(a.match):
            print(f"{pid}\t{cmd[:200]}")
        return 0
    if not 1 <= a.seconds <= 3600:
        raise SystemExit("--seconds must be within 1..3600")
    if (a.pid is None) == (a.match is None):
        raise SystemExit("give exactly one of --pid or --match")
    if a.match is not None:
        pids = [p for p, cmd in bot_processes(a.match) if "-m lbot" in cmd]
        if not pids:
            raise SystemExit(f"no bot process matches {a.match!r}")
        freeze_many(pids, a.seconds)
    else:
        freeze(a.pid, a.seconds)
    return 0


if __name__ == "__main__":
    sys.exit(main())
