"""Type commands while the bot runs: stdin when there is a terminal, and the file channel
`python -m lbot.ctl <command>` (logs/console-in.txt -> logs/console-replies.txt) when there is not.

  status                     one line per engine
  pos                        positions (units, USD, average price, unrealised P&L)
  quotes                     our resting orders right now
  risk                       halts, day P&L vs the loss limit, vetoes, guards
  kill | pause               pause + cancel every resting order
  resume                     clear a pause / rate halt (NOT the daily-loss halt, NOT the STOP file)
  flatten                    pause + reduce-only exit of every position
  exit                       clean exit: flatten first when exit.flatten_on_exit is on (testnet/live default), then stop
  quote off|on <MARKET>      stop / restart quoting one market
  rebase <USD>               after YOU moved money (deposit +, withdrawal -): today's start equity moves by it
  engine <name> <command>    address one paper variant (default: the first engine)
  help

(Adapted from predictions-cup-bot: same file channel, same heartbeat, new command set.) The channel
never touches the STOP / FLATTEN files: they halt the bot whatever is typed here.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path

from .config import scrub

log = logging.getLogger("lbot.console")

ROTATE_BYTES = 1_000_000
ALIVE_EVERY_S = 2.0
BOM = chr(0xFEFF)
TAG = re.compile(r"[A-Za-z0-9_-]{1,32}")


def file_channel_wanted(app) -> bool:
    if not app.cfg["console"].get("file", True):
        return False
    if app.mode != "paper":
        return True
    try:
        isatty = getattr(sys.stdin, "isatty", None)
        return not (isatty() if isatty else False)
    except (ValueError, OSError):
        return True


class Console:
    def __init__(self, read_stdin: bool = True):
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.read_stdin = read_stdin

    async def run(self, app) -> None:
        loop = asyncio.get_running_loop()

        def reader():
            for line in sys.stdin:
                loop.call_soon_threadsafe(self.queue.put_nowait, line.strip())

        watcher = None
        if self.read_stdin:
            threading.Thread(target=reader, daemon=True).start()
            if file_channel_wanted(app):
                watcher = loop.create_task(self._file_watch(app))
        tasks: set[asyncio.Task] = set()
        try:
            while True:
                line = await self.queue.get()
                if not line:
                    continue
                t = loop.create_task(self._one(app, line))
                tasks.add(t)
                t.add_done_callback(tasks.discard)
        finally:
            if watcher is not None:
                watcher.cancel()
            for t in tasks:
                t.cancel()

    async def _file_watch(self, app) -> None:
        logs = Path(app.root) / "logs"
        ch = app.channel                      # one channel per mode (and per paper data source)
        inp, rep = logs / f"console-in-{ch}.txt", logs / f"console-replies-{ch}.txt"
        alive = logs / f"console-alive-{ch}.txt"
        try:
            poll = max(0.05, float(app.cfg["console"].get("poll_s", 0.1)))
        except (TypeError, ValueError):
            poll = 0.1
        try:
            logs.mkdir(parents=True, exist_ok=True)
        except OSError:
            log.exception("console file channel off: no logs folder")
            return
        for f in (inp, rep):
            try:
                if f.exists() and f.stat().st_size > ROTATE_BYTES:
                    f.replace(f.with_name(f.name + ".old"))
            except OSError:
                log.warning("console file %s not rotated", f)
        off = None
        for _ in range(50):
            try:
                off = inp.stat().st_size if inp.exists() else 0
                break
            except OSError:
                await asyncio.sleep(0.2)
        if off is None:
            log.error("console file channel off: %s cannot be read", inp)
            return
        log.info("console file channel on: `python -m lbot.ctl <command>` (reads %s, answers in %s)", inp, rep)
        buf, last_beat = b"", 0.0
        tasks: set[asyncio.Task] = set()
        try:
            while True:
                await asyncio.sleep(poll)
                now = time.time()
                if now - last_beat >= ALIVE_EVERY_S:
                    last_beat = now
                    try:
                        tmp = alive.with_name(alive.name + ".tmp")
                        tmp.write_text(f"{now:.0f} pid={os.getpid()} {app.mode}", encoding="utf-8")
                        os.replace(tmp, alive)
                    except OSError:
                        pass
                data = b""
                try:
                    size = inp.stat().st_size if inp.exists() else 0
                    if size < off:
                        off, buf = size, b""
                    if size > off:
                        with open(inp, "rb") as f:
                            f.seek(off)
                            data = f.read(size - off)
                        off += len(data)
                except OSError:
                    continue
                if not data:
                    continue
                buf += data
                *lines, buf = buf.split(b"\n")
                for raw in lines:
                    line = raw.decode("utf-8", "replace").lstrip(BOM).strip()
                    if line:
                        t = asyncio.get_running_loop().create_task(self._file_one(app, line, rep))
                        tasks.add(t)
                        t.add_done_callback(tasks.discard)
        finally:
            for t in tasks:
                t.cancel()

    @staticmethod
    async def _file_one(app, line: str, rep: Path) -> None:
        tag = "-"
        if line.startswith("@") and " " in line:
            head, rest = line[1:].split(" ", 1)
            if TAG.fullmatch(head):
                tag, line = head, rest.strip()
        if not line:
            return
        log.warning("console (file) command: %s", line)
        try:
            app.journal.write("console", source="file", line=line)
        except Exception:  # noqa: BLE001
            log.exception("console command not journaled")
        try:
            out = await handle(app, line)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            out = f"error: {e}"
        try:
            with open(rep, "a", encoding="utf-8", newline="\n") as f:
                f.write(f"<<{tag}>>\n{scrub(out or '(no output)')}\n<<end {tag}>>\n")
        except OSError:
            log.exception("console reply not written")

    @staticmethod
    async def _one(app, line: str) -> None:
        try:
            out = await handle(app, line)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            out = f"error: {e}"
        if out:
            print(scrub(out), flush=True)


def _pick(app, args: list[str]):
    """`engine <name> ...` selects a paper variant; otherwise the first engine."""
    if len(args) >= 2 and args[0].lower() == "engine":
        eng = app.engines.get(args[1])
        if eng is None:
            return None, args, True, f"no engine {args[1]!r}; have {sorted(app.engines)}"
        return eng, args[2:], True, None
    return next(iter(app.engines.values())), args, False, None


async def handle(app, line: str) -> str:
    parts = line.split()
    if not parts:
        return ""
    eng, parts, explicit, err = _pick(app, parts)
    if err:
        return err
    if not parts:
        return "engine selected, but no command; type help"
    cmd, args = parts[0].lower(), parts[1:]
    if cmd in ("help", "?"):
        return __doc__
    if cmd == "status":
        engines = [eng] if explicit else list(app.engines.values())
        return "\n".join(e.status_line() for e in engines)
    if cmd == "risk":
        r = eng.risk
        eq = eng.equity()
        h = r.halted()
        guards = {s: g for s, g in eng._guards.items() if g}
        return (f"halted: {h[0] if h else 'no'}\n"
                f"day pnl: {r.day_pnl(eq)} (limit -{eng.rp['daily_loss_usd']})\n"
                f"start equity: {r.start_equity}  equity: {eq}\n"
                f"loss_halt={r.loss_halt} rate_halt={r.rate_halt} paused={r.paused} "
                f"stop_file={r.stop_file()}\n"
                f"vetoes: {r.vetoes}\nguards: {guards}")
    if cmd in ("pause", "kill"):
        eng.risk.paused = "killed from console"
        eng.risk.flatten = False
        return "paused: the engine sends cancel-all on its next tick (within 0.2 s); check `quotes`"
    if cmd == "resume":
        return eng.risk.resume()
    if cmd == "flatten":
        eng.risk.paused = "flatten from console"
        eng.risk.flatten = True
        return "paused: cancel-all, then reduce-only exits of every position, from the next tick (watch `pos`)"
    if cmd == "exit":
        app.request_clean_exit("console")
        from .config import flatten_on_exit
        return ("clean exit requested: " + ("flattening every position first, then stopping"
                                            if flatten_on_exit(app.cfg, app.mode)
                                            else "cancelling every order and stopping (positions are kept)"))
    if cmd == "rebase":
        try:
            amount = float(args[0]) if args else None
        except ValueError:
            amount = None
        out = eng.risk.rebase(amount)
        app.journal.write("rebase", amount=amount, answer=out)
        return out
    if cmd == "pos":
        rows = []
        for s in eng.specs:
            u = eng.pos_units(s)
            m = eng.mark(s)
            if abs(u) < 1e-12:
                continue
            rows.append(f"  {s:<6} {u:>12.5f}  ${u * (m or 0):>10.2f}")
        return "positions:\n" + ("\n".join(rows) if rows else "  (flat)")
    if cmd == "quotes":
        rows = []
        for o in sorted(eng.live_orders(), key=lambda o: (o.symbol, o.is_ask)):
            rows.append(f"  {o.symbol:<5} {'ask' if o.is_ask else 'bid'} {o.size:>10.5f} @ {o.price:<12} "
                        f"{o.status:<10} age {time.time() - o.created:5.1f}s cid {o.cid}")
        return "resting orders:\n" + ("\n".join(rows) if rows else "  (none)")
    if cmd == "quote" and len(args) == 2 and args[0].lower() in ("on", "off"):
        sym = args[1].upper()
        if sym not in eng.specs:
            return f"unknown market {sym}; have {sorted(eng.specs)}"
        if args[0].lower() == "off":
            eng.disabled.add(sym)
            return f"quoting {sym} OFF (resting quotes will be cancelled)"
        eng.disabled.discard(sym)
        return f"quoting {sym} ON"
    return "unknown command; type help"
