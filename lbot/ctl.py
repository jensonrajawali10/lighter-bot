"""Type into the running bot when it has no terminal (the supervised bot reads stdin from NUL).

(Adapted from predictions-cup-bot.) Appends your command to logs/console-in.txt, which the bot tails,
and prints the bot's answer from logs/console-replies.txt:

    python -m lbot.ctl status
    python -m lbot.ctl pos
    python -m lbot.ctl quotes
    python -m lbot.ctl kill             pause + cancel every resting order
    python -m lbot.ctl resume
    python -m lbot.ctl flatten          pause + reduce-only exit of every position
    python -m lbot.ctl exit             clean exit (flattens first on testnet/live, see exit.flatten_on_exit)
    python -m lbot.ctl quote off BTC

Exit code 0 on an answer, 1 when the bot did not answer within --wait seconds. The STOP file is
separate: create it to halt the bot whatever this does (cancel everything, keep positions, exit 0). A FLATTEN
file beats STOP: the bot closes every position with reduce-only orders, writes logs/flattened-<channel>.json and
exits 0.
"""
from __future__ import annotations

import argparse
import sys
import time
import uuid
from pathlib import Path

from .config import ROOT


def channels(logs: Path) -> dict[str, float]:
    """channel -> heartbeat age (s) for every bot that has run the file channel in this folder."""
    out = {}
    for f in logs.glob("console-alive-*.txt"):
        ch = f.name[len("console-alive-"):-len(".txt")]
        a = _alive(logs, ch)
        if a is not None:
            out[ch] = a[0]
    return out


def _alive(logs: Path, ch: str) -> tuple[float, str] | None:
    try:
        parts = (logs / f"console-alive-{ch}.txt").read_text(encoding="utf-8").split()
        return time.time() - float(parts[0]), " ".join(parts[1:])
    except (OSError, ValueError, IndexError):
        return None


def _append(path: Path, text: str) -> None:
    """Windows O_APPEND is not atomic across processes, so retry a locked file; main checks it landed."""
    for attempt in range(5):
        try:
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                f.write(text)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.2)


def _landed(path: Path, line: str) -> bool:
    try:
        return line in path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    except FileNotFoundError:
        return False
    except OSError:
        return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="lbot.ctl", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--wait", type=float, default=15.0, help="seconds to wait for the answer")
    ap.add_argument("--dir", default=None, help="the bot's folder (default: this one)")
    ap.add_argument("--to", default=None, help="which bot: live, testnet, paper-rh, paper-testnet "
                                                "(default: the only one running)")
    ap.add_argument("command", nargs="+")
    a = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    cmd = " ".join(a.command).strip()
    if "\n" in cmd or "\r" in cmd or not cmd:
        print("one command per call", file=sys.stderr)
        return 2
    logs = (Path(a.dir) if a.dir else ROOT) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    ch = a.to
    if ch is None:
        live = sorted(c for c, age in channels(logs).items() if age <= 10)
        if len(live) != 1:
            print(f"say which bot with --to (running now: {live or 'none'})", file=sys.stderr)
            return 2
        ch = live[0]
    inp, rep = logs / f"console-in-{ch}.txt", logs / f"console-replies-{ch}.txt"
    tag = uuid.uuid4().hex[:8]
    line = f"@{tag} {cmd}\n"
    start = rep.stat().st_size if rep.exists() else 0
    _append(inp, line)
    head, tail = f"<<{tag}>>\n", f"<<end {tag}>>"
    t0 = time.time()
    deadline = t0 + a.wait
    checked = False
    while time.time() < deadline:
        time.sleep(0.3)
        if not checked and time.time() - t0 >= 1.0:
            checked = True
            if not _landed(inp, line):
                _append(inp, line)
        if not rep.exists():
            continue
        with open(rep, "rb") as f:
            f.seek(start)
            text = f.read().decode("utf-8", "replace").replace("\r\n", "\n")
        if head in text and tail in text:
            print(text.split(head, 1)[1].split(tail, 1)[0].rstrip())
            return 0
    hb = _alive(logs, ch)
    if hb is None:
        why = "the bot has never run the file channel in this folder (not running from here, or console.file is off)"
    elif hb[0] > 10:
        why = f"the bot stopped reading the file {hb[0]:.0f} s ago (down or hung)"
    else:
        why = (f"the bot is reading ({hb[1]}, heartbeat {hb[0]:.0f} s ago) but has not answered: try "
               "--wait 60; its answer will still land in console-replies.txt")
    print(f"no answer within {a.wait:.0f} s: {why}. The command stays in {inp} but will NOT run if the bot "
          "restarts (lines present at startup are ignored): re-send it once `status` answers.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
