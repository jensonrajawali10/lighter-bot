"""Supervisor: keeps `python -m lbot run --mode <mode>` up. Adapted from predictions-cup-bot/run_live.py.

    pythonw.exe run_bot.py --mode paper [--hours 2.5]     (Linux: .venv/bin/python run_bot.py --mode paper ...)
    pythonw.exe run_bot.py --mode testnet
    pythonw.exe run_bot.py --mode live           (also passes --live to the bot; the bot STILL refuses
                                                  unless config.yaml has `live: true`)

Start it ONLY through Explorer (double-click the .lnk that tools/make_shortcuts.py creates, or
`explorer.exe lbot-<mode>.lnk`) so it is not a child of a Claude process: the Claude app kills the
processes its sessions started when it restarts. Plain Python on purpose: Defender audits scheduled
tasks and -ExecutionPolicy Bypass shells on this laptop.

It restarts the bot 30 s after a crash, kills and restarts a bot whose logs/bot.log has been quiet for
5 minutes (the bot logs a status line every 30 s), never starts a second bot (the bot's own named
mutex), and stops when a STOP file exists, when the bot exits cleanly (exit 0: requested stop, or
--hours reached), or when the bot reports a config/credential problem (exit 2).
Notes go to logs/supervisor-<mode>.log; bot output to logs/console-<mode>-out.txt / -err.txt.

--hours is an ABSOLUTE deadline fixed once when the supervisor starts: every respawn is given only the REMAINING
hours, and the supervisor exits cleanly once the deadline has passed (a crash restart never pushes the end out).

Kill files in the repo root (names from risk.kill_file / risk.flatten_file for the market maker; the pair bot's are
fixed STOP / FLATTEN): STOP = never start a bot. FLATTEN = the bot closes every position, writes
logs/flattened-<channel>.json {"t": epoch} and exits 0; while FLATTEN exists the supervisor keeps (re)starting the
bot (even with STOP present, even past --hours, even after exit 2) until that file is newer than FLATTEN, then
stays down. Exit 1 (e.g. venues unreachable at boot) is a plain restart.

Alerts (lbot/alerts.py, destinations in .env): crit on a crash loop (>= 3 restarts in an hour) and on exit 2,
warn on a quiet-log kill, info when the supervisor exits. The BOT sends the heartbeat, not the supervisor.
Portable: Linux/macOS use sys.executable and flock lock files (lbot/singleton.py); SIGTERM stops the bot too.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from lbot import alerts, singleton

ROOT = Path(__file__).resolve().parent
QUIET_S = 300
RESTART_S = 30
TICK_S = 10
CREATE_NO_WINDOW = 0x08000000
CRASH_LOOP_N = 3                  # restarts ...
CRASH_LOOP_WINDOW_S = 3600        # ... within this many seconds = crit alert
WAIT_ALERT_N = 10                 # tries (30 s each) waiting on a foreign bot lock before a crit alert
FLATTEN_STUCK_N = 3               # FLATTEN pending + bot exit 0 without a marker, this many times: crit alert
MIN_REMAINING_S = 10              # a deadline closer than this counts as reached
QUIET_KILL = "killed (quiet log)"
_now = time.time                  # tests replace these two to move the clock
_sleep = time.sleep


def console_python() -> Path:
    """Windows: the console interpreter next to pythonw (stdio redirection needs it). POSIX: this interpreter."""
    if sys.platform == "win32":
        c = Path(sys.executable).with_name("python.exe")
        return c if c.exists() else Path(sys.executable)
    return Path(sys.executable)


PY = console_python()


def popen_kwargs() -> dict:
    return {"creationflags": CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def note(mode: str, msg: str) -> None:
    with open(ROOT / "logs" / f"supervisor-{mode}.log", "a", encoding="utf-8") as f:
        f.write(f"{dt.datetime.now():%Y-%m-%dT%H:%M:%S} {msg}\n")


BOT_LOG = ROOT / "logs" / "bot.log"          # set in main() to logs/bot-<channel>.log


def log_age(now: float, started: float | None = None) -> float:
    """Seconds since the bot log was last written. A MISSING log counts as written at `started` (the bot's launch),
    so a bot that hangs before its first line, or whose log name does not match, is still caught."""
    try:
        return now - BOT_LOG.stat().st_mtime
    except OSError:
        return 0.0 if started is None else now - started


def flatten_state(root: Path, channel: str, name: str = "FLATTEN") -> str:
    """"none" (no FLATTEN file), "pending" (FLATTEN present, not confirmed) or "done" (logs/flattened-<channel>.json
    holds a `t` newer than FLATTEN's mtime)."""
    try:
        mtime = (root / name).stat().st_mtime
    except OSError:
        return "none"
    try:
        t = float(json.loads((root / "logs" / f"flattened-{channel}.json").read_text(encoding="utf-8"))["t"])
    except (OSError, ValueError, KeyError, TypeError):
        return "pending"
    return "done" if t > mtime else "pending"


def watch(mode: str, p: subprocess.Popen) -> int | str:
    started = last = time.time()
    grace_until = started + QUIET_S
    while True:
        code = p.poll()
        if code is not None:
            return code
        time.sleep(TICK_S)
        now = time.time()
        if now - last > 6 * TICK_S:          # the laptop slept: give the bot time to write again
            grace_until = now + 120
        last = now
        if now > grace_until and log_age(now, started) > QUIET_S:
            note(mode, f"bot.log quiet for {log_age(now, started):.0f} s; killing pid {p.pid} for a restart")
            p.kill()
            p.wait()
            return QUIET_KILL


_child: subprocess.Popen | None = None


TERM_WAIT_S = 150.0               # >= the pair bot's flatten_timeout_s (120) + margin; run_loop raises it from config


def _on_sigterm(signum, frame) -> None:               # POSIX: systemd stop takes the bot down with us
    p = _child
    if p is not None and p.poll() is None:
        p.terminate()                                 # the bot may flatten on exit: give it its whole timeout
        try:
            p.wait(TERM_WAIT_S)
        except Exception:  # noqa: BLE001
            p.kill()
    raise SystemExit(0)


def run_loop(*, label: str, mode: str, channel: str, build_cmd: Callable[[float | None], list[str]],
             hours: float | None, bot_mutex: str | None = None, quiet_restart_s: float | None = None,
             bot_kind: str = "bot", stop_name: str = "STOP", flatten_name: str = "FLATTEN",
             flatten_timeout_s: float = 120.0) -> int:
    """The shared supervise loop (run_bot.py and run_dn.py). `label` names logs/supervisor-<label>.log;
    build_cmd(remaining_hours) returns the bot command line (remaining_hours None = no --hours).
    stop_name / flatten_name are the kill files (the MM's risk.kill_file / flatten_file may be renamed)."""
    global _child, TERM_WAIT_S
    TERM_WAIT_S = max(150.0, float(flatten_timeout_s) + 30.0)
    deadline = _now() + hours * 3600 if hours else None       # fixed ONCE: respawns get what is left
    alerts.configure("lbot-supervisor", channel, mode)
    if sys.platform != "win32":
        try:
            signal.signal(signal.SIGTERM, _on_sigterm)
        except ValueError:                                         # not the main thread
            pass
    restarts: collections.deque[float] = collections.deque()
    reason = "unknown"
    waits = 0                      # consecutive waits on a foreign bot's lock
    flat_restarts = 0              # consecutive "FLATTEN pending, bot exited 0 without the marker"
    try:
        while True:
            fl = flatten_state(ROOT, channel, flatten_name)
            if fl == "done":
                note(label, f"{flatten_name} done (logs/flattened-{channel}.json is newer); not starting the bot")
                reason = "flatten done"
                return 0
            stop = (ROOT / stop_name).exists()
            if stop and fl == "none":
                note(label, f"{stop_name} file present; not starting the bot")
                reason = "STOP file"
                return 0
            if stop:
                note(label, f"{stop_name} and {flatten_name} both present; flatten is not done, so the bot starts to flatten")
            remaining = None
            if deadline is not None:
                remaining = (deadline - _now()) / 3600
                if remaining * 3600 < MIN_REMAINING_S:
                    if fl == "none":
                        note(label, "--hours deadline reached; supervisor exits")
                        reason = "--hours deadline reached"
                        return 0
                    note(label, f"--hours deadline reached but {flatten_name} is pending: starting the bot to flatten")
                    remaining = None                              # no --hours: the flatten must not be cut short
            if bot_mutex and singleton.held_elsewhere(bot_mutex):       # Global\ name: any session
                waits += 1
                note(label, f"a {mode} {bot_kind} is already running outside this supervisor; waiting")
                if waits >= WAIT_ALERT_N:
                    alerts.alert("crit", f"sup-wait:{channel}",
                                 f"{channel}: still waiting on another {bot_kind}'s lock after {waits} tries "
                                 f"({waits * RESTART_S / 60:.0f} min); nothing of ours is running")
                _sleep(RESTART_S)
                continue
            waits = 0
            cmd = build_cmd(remaining)
            with open(ROOT / "logs" / f"console-{channel}-out.txt", "ab") as out, \
                    open(ROOT / "logs" / f"console-{channel}-err.txt", "ab") as err:
                p = _child = subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                              **popen_kwargs())
                note(label, f"bot started, pid {p.pid}: {' '.join(cmd[1:])}")
                code = watch(label, p)
            _child = None
            note(label, f"bot exited ({code})")
            pending = flatten_state(ROOT, channel, flatten_name) == "pending"
            if code == 0:
                if pending:
                    flat_restarts += 1
                    note(label, f"bot exited 0 but {flatten_name} is not confirmed done; restarting it")
                    if flat_restarts >= FLATTEN_STUCK_N:
                        alerts.alert("crit", f"sup-flatten-stuck:{channel}",
                                     f"{channel}: {flatten_name} pending, the bot exited 0 {flat_restarts} times "
                                     f"without writing logs/flattened-{channel}.json; positions may still be open")
                    _sleep(RESTART_S)
                    continue
                note(label, "clean exit (requested stop or --hours reached); supervisor exits")
                reason = "clean exit of the bot"
                return 0
            flat_restarts = 0
            if code == 2:
                alerts.alert("crit", f"sup-exit2:{channel}",
                             f"{channel}: bot exit 2 (config/key problem)"
                             + ("; FLATTEN is pending, so the supervisor keeps retrying" if pending
                                else "; supervisor stopped, NOT restarting"))
                if not pending:                       # a pending flatten is never given up on
                    note(label, "bot reports a config/key problem (exit 2); supervisor exits")
                    reason = "bot exit 2 (config/key problem)"
                    return 0
                note(label, f"bot exit 2 but {flatten_name} is pending: retrying")
            now = _now()
            restarts.append(now)
            while restarts and now - restarts[0] > CRASH_LOOP_WINDOW_S:
                restarts.popleft()
            if code == QUIET_KILL:
                alerts.alert("warn", f"sup-quiet:{channel}", f"{channel}: bot log quiet, bot killed and restarted")
            if len(restarts) >= CRASH_LOOP_N:                # includes repeated exit 1 (e.g. no connectivity at boot)
                alerts.alert("crit", f"sup-crashloop:{channel}",
                             f"{channel}: crash loop, {len(restarts)} restarts in the last hour (last exit: {code})")
            _sleep(quiet_restart_s if (code == QUIET_KILL and quiet_restart_s is not None) else RESTART_S)
    finally:
        _child = None
        alerts.alert("info", f"sup-exit:{channel}", f"{channel}: supervisor exit ({reason})")
        alerts.flush(3.0)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["paper", "testnet", "live"], required=True)
    ap.add_argument("--hours", type=float, default=None)
    ap.add_argument("--config", default=None, help="config file (default config.yaml)")
    a = ap.parse_args()
    mode = a.mode
    (ROOT / "logs").mkdir(exist_ok=True)
    global BOT_LOG
    from lbot import config as cfgmod
    stop_name, flatten_name, flat_to = "STOP", "FLATTEN", 120.0
    try:
        cfg = cfgmod.load_config(a.config)
        channel = cfgmod.channel_name(cfg, mode)
        stop_name = cfg["risk"].get("kill_file", stop_name)          # risk.kill_file / flatten_file may be renamed
        flatten_name = cfg["risk"].get("flatten_file", flatten_name)
        flat_to = float(cfg.get("exit", {}).get("flatten_timeout_s", flat_to))
    except Exception:                                    # the bot itself will report the config problem
        channel = mode
    BOT_LOG = ROOT / "logs" / f"bot-{channel}.log"
    tag = f"-{Path(a.config).stem}" if a.config else ""
    if not singleton.acquire(singleton.SUPERVISOR[mode] + tag):
        note(mode, "another supervisor is running; this one exits")
        return 0
    note(mode, f"supervisor up (python {sys.executable})")

    def build(remaining: float | None) -> list[str]:
        cmd = [str(PY), "-m", "lbot"] + (["--config", a.config] if a.config else []) + ["run", "--mode", mode]
        if mode == "live":
            cmd.append("--live")
        if remaining is not None:
            cmd += ["--hours", f"{remaining:.4f}"]
        return cmd

    return run_loop(label=mode, mode=mode, channel=channel, build_cmd=build, hours=a.hours,
                    bot_mutex=singleton.BOT[mode] if mode != "paper" else None, bot_kind="bot",
                    stop_name=stop_name, flatten_name=flatten_name, flatten_timeout_s=flat_to)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:                         # pythonw has no console: leave the reason behind
        import traceback
        note("crash", "supervisor crashed:\n" + traceback.format_exc())
        alerts.alert("crit", "sup-crashed", "run_bot supervisor crashed (see logs/supervisor-crash.log)")
        alerts.flush(3.0)
        raise
