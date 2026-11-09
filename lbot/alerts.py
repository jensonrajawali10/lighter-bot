"""Outside alerts: a heartbeat to a dead-man switch, and push alerts to Jenson's phone.

STABLE CONTRACT. Strategy and engine code call only these four functions; the transports behind them can change.

    configure(bot, channel, mode, env=None)   once at start; reads the destinations from the environment (.env)
    heartbeat(ok=True, note="")               from the main loop, every iteration; rate-limited inside
    alert(level, key, text)                   level "info" | "warn" | "crit"; repeats of one key are deduplicated
    flush(timeout_s=3.0)                      best effort at shutdown, so the last alert gets out

Rules every implementation keeps:
- Never blocks the caller and never raises (a dead network must not stop a bot or its kill path).
- Does nothing until configure() is called; configure() with no destination still keeps the local journal.
- Never sends a key, a private key or any .env value other than the destination itself.
- Every heartbeat and alert is also written to a local journal (logs/alerts-<channel>.jsonl) whether or not a
  destination is set, so a soak run can show the cadence and the alerts it would have sent.

Destinations (all optional, set by Jenson in .env; see .env.example):
    ALERT_HEARTBEAT_URL        dead-man switch ping URL (e.g. a healthchecks.io check); silence = alarm. "{channel}"
                               in it becomes the bot's channel, so several bots on one .env get one check each
                               ok=True: GET url (POST the note if there is one); ok=False: <url>/fail
    ALERT_NTFY_URL             ntfy topic URL; POST text with Title / Priority / Tags headers
    ALERT_TELEGRAM_BOT_TOKEN   + ALERT_TELEGRAM_CHAT_ID: Telegram sendMessage
    ALERT_WEBHOOK_URL          generic JSON webhook, body {"content": ..., "text": ...} (Discord / Slack)
Tuning (optional): ALERT_HEARTBEAT_EVERY_S (60), ALERT_COOLDOWN_S (900), ALERT_CRIT_COOLDOWN_S (300),
ALERT_MAX_PER_HOUR (30), ALERT_LOG_DIR (default <repo>/logs), ALERT_TELEGRAM_API_BASE
(default https://api.telegram.org).

Implementation: one daemon thread behind a bounded queue, urllib only, 5 s timeouts, 3 tries with backoff on
transient errors (connection, timeout, 5xx, 429). It works from asyncio and from sync code; no event loop needed.

    python -m lbot.alerts test [--channel X]     sends one info alert + one heartbeat, prints each HTTP status
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Mapping

LEVELS = ("info", "warn", "crit")
_RANK = {"info": 0, "warn": 1, "crit": 2}
ROOT = Path(__file__).resolve().parent.parent
TIMEOUT_S = 5.0
TRIES = 3
BACKOFF_S = (0.5, 1.5)            # sleeps between the tries
QUEUE_MAX = 500
MAX_TEXT = 1500
_clock = time.time                # tests replace these
_mono = time.monotonic
_sleep = time.sleep

# ---------------------------------------------------------------- redaction
_PATTERNS = [
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b"), "[redacted-token]"),                       # Telegram bot token
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [redacted]"),
    (re.compile(r"\b(?:0x)?[0-9a-fA-F]{32,}\b"), "[redacted-hex]"),                           # keys, hashes, signatures
    (re.compile(r"(?i)\b([A-Za-z0-9_]*(?:key|token|secret|passw(?:or)?d|auth)[A-Za-z0-9_]*)\s*[=:]\s*\S{6,}"),
     r"\1=[redacted]"),
    (re.compile(r"(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{32,}"), "[redacted-token]"),
]


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    s = str(text)
    for sec in secrets:
        if sec and len(sec) >= 6:
            s = s.replace(sec, "[redacted]")
    for pat, rep in _PATTERNS:
        s = pat.sub(rep, s)
    return s


# ---------------------------------------------------------------- transports
def _transient(status: int | None) -> bool:
    return status is None or status >= 500 or status == 429


def _http(method: str, url: str, body: bytes | None, headers: dict[str, str]) -> tuple[int | None, str]:
    """One request with retries. Returns (status or None, short error text). Never raises."""
    err = ""
    status: int | None = None
    for i in range(TRIES):
        try:
            req = urllib.request.Request(url, data=body, method=method,
                                         headers={"User-Agent": "lbot-alerts", **headers})
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
                r.read(256)
                return r.status, ""
        except urllib.error.HTTPError as e:
            status, err = e.code, f"HTTP {e.code}"
            try:
                e.close()
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001 - connection refused, DNS, timeout, bad URL
            status, err = None, type(e).__name__
        if not _transient(status) or i == TRIES - 1:
            break
        _sleep(BACKOFF_S[min(i, len(BACKOFF_S) - 1)])
    return status, err


def _latin1(s: str) -> str:
    return s.encode("latin-1", "replace").decode("latin-1")


class _Cfg:
    def __init__(self, bot: str, channel: str, mode: str, env: Mapping[str, str]):
        def g(k: str, d: str = "") -> str:
            v = env.get(k)
            return v.strip() if isinstance(v, str) and v.strip() else d

        self.bot, self.channel, self.mode = bot, channel, mode
        # one dead-man check PER BOT: bots sharing a checkout share one .env, so "{channel}" in the URL becomes this
        # bot's channel (healthchecks.io slug URLs: https://hc-ping.com/<ping-key>/{channel}?create=1). One shared URL
        # would let a live bot's pings hide a dead one.
        self.heartbeat_url = g("ALERT_HEARTBEAT_URL").replace("{channel}", _safe(channel).lower())
        self.ntfy_url = g("ALERT_NTFY_URL")
        self.tg_token = g("ALERT_TELEGRAM_BOT_TOKEN")
        self.tg_chat = g("ALERT_TELEGRAM_CHAT_ID")
        self.tg_base = g("ALERT_TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
        self.webhook_url = g("ALERT_WEBHOOK_URL")
        self.hb_every = _num(g("ALERT_HEARTBEAT_EVERY_S"), 60.0)
        self.cooldown = _num(g("ALERT_COOLDOWN_S"), 900.0)
        self.crit_cooldown = _num(g("ALERT_CRIT_COOLDOWN_S"), 300.0)
        self.cap = int(_num(g("ALERT_MAX_PER_HOUR"), 30))
        logdir = g("ALERT_LOG_DIR")
        self.journal = (Path(logdir) if logdir else ROOT / "logs") / f"alerts-{_safe(channel)}.jsonl"
        secs: list[str] = []
        for x in (self.heartbeat_url, self.ntfy_url, self.tg_token, self.webhook_url):
            if x:
                secs.append(x)
                secs += [seg for seg in urllib.parse.urlsplit(x).path.split("/") if len(seg) >= 6]   # topic / check id
        self.secrets = tuple(secs)
        if self.tg_token and self.tg_chat:
            self.tg_url = f"{self.tg_base}/bot{self.tg_token}/sendMessage"
        else:
            self.tg_url = ""

    def alert_destinations(self) -> list[str]:
        d = []
        if self.ntfy_url:
            d.append("ntfy")
        if self.tg_url:
            d.append("telegram")
        if self.webhook_url:
            d.append("webhook")
        return d

    def any_destination(self) -> bool:
        return bool(self.heartbeat_url or self.alert_destinations())


def _num(s: str, default: float) -> float:
    try:
        v = float(s)
        return v if v >= 0 else default
    except (TypeError, ValueError):
        return default


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", s) or "x"


def _text(c: _Cfg, level: str, text: str) -> str:
    return redact(f"[{level.upper()}] {c.bot}/{c.channel} ({c.mode}): {text}", c.secrets)[:MAX_TEXT]


def send_heartbeat(c: _Cfg, ok: bool, note: str) -> dict[str, str]:
    if not c.heartbeat_url:
        return {}
    url = c.heartbeat_url if ok else c.heartbeat_url.rstrip("/") + "/fail"
    note = redact(note, c.secrets)[:200]
    body = note.encode("utf-8") if note else None
    st, err = _http("POST" if body else "GET", url, body, {"Content-Type": "text/plain; charset=utf-8"})
    return {"heartbeat": _fmt(st, err)}


def send_alert(c: _Cfg, level: str, text: str) -> dict[str, str]:
    msg = _text(c, level, text)
    out: dict[str, str] = {}
    if c.ntfy_url:
        hdr = {"Title": _latin1(f"{c.bot}/{c.channel} {level.upper()}"),
               "Priority": {"info": "default", "warn": "high", "crit": "urgent"}[level],
               "Tags": {"info": "information_source", "warn": "warning", "crit": "rotating_light"}[level],
               "Content-Type": "text/plain; charset=utf-8"}
        out["ntfy"] = _fmt(*_http("POST", c.ntfy_url, msg.encode("utf-8"), hdr))
    if c.tg_url:
        body = json.dumps({"chat_id": c.tg_chat, "text": msg}).encode("utf-8")
        out["telegram"] = _fmt(*_http("POST", c.tg_url, body, {"Content-Type": "application/json"}))
    if c.webhook_url:
        body = json.dumps({"content": msg, "text": msg}).encode("utf-8")
        out["webhook"] = _fmt(*_http("POST", c.webhook_url, body, {"Content-Type": "application/json"}))
    return out


def _fmt(status: int | None, err: str) -> str:
    return str(status) if status is not None else f"error:{err or 'unknown'}"


# ---------------------------------------------------------------- the alerter
class _Alerter:
    def __init__(self, c: _Cfg):
        self.c = c
        self.lock = threading.Lock()
        self.q: queue.Queue = queue.Queue(maxsize=QUEUE_MAX)
        self.last_hb = -1e18
        self.last_ok: bool | None = None
        self.hb_calls = 0
        self.last_alert: dict[str, tuple[float, int]] = {}
        self.sent: collections.deque[float] = collections.deque()
        self.cap_noted = False
        self.dropped = 0
        self.t = threading.Thread(target=self._run, name="lbot-alerts", daemon=True)
        self.t.start()

    # ---- caller side (never blocks, never raises)
    def heartbeat(self, ok: bool, note: str) -> None:
        with self.lock:
            self.hb_calls += 1
            now = _mono()
            if ok == self.last_ok and now - self.last_hb < self.c.hb_every:
                return
            self.last_hb, self.last_ok = now, ok
            calls, self.hb_calls = self.hb_calls, 0
        self._put({"kind": "heartbeat", "ok": ok, "note": note, "calls": calls})

    def alert(self, level: str, key: str, text: str) -> None:
        if level not in _RANK:
            level = "warn"
        decision = "sent"
        with self.lock:
            now = _mono()
            last = self.last_alert.get(key)
            cd = min(self.c.cooldown, self.c.crit_cooldown) if level == "crit" else self.c.cooldown
            if last and now - last[0] < cd and _RANK[level] <= last[1]:
                decision = "deduped"
            else:
                while self.sent and now - self.sent[0] > 3600:
                    self.sent.popleft()
                if len(self.sent) >= self.c.cap:
                    decision = "capped"
                    if not self.cap_noted:
                        self.cap_noted = True
                        self.sent.append(now)
                        self._put({"kind": "alert", "level": "warn", "key": "alerts-suppressed",
                                   "text": f"alerts suppressed: more than {self.c.cap} in an hour; "
                                           f"journal has the rest"})
                else:
                    self.cap_noted = False
                    self.sent.append(now)
                    self.last_alert[key] = (now, _RANK[level])
        if decision == "sent":
            self._put({"kind": "alert", "level": level, "key": key, "text": text})
        else:
            self._put({"kind": "journal", "level": level, "key": key, "text": text, "result": decision})

    def _put(self, item: dict) -> None:
        try:
            self.q.put_nowait(item)
        except queue.Full:
            self.dropped += 1

    def flush(self, timeout_s: float) -> None:
        end = _mono() + max(0.0, timeout_s)
        with self.q.all_tasks_done:
            while self.q.unfinished_tasks:
                left = end - _mono()
                if left <= 0:
                    return
                self.q.all_tasks_done.wait(left)

    def stop(self) -> None:
        try:
            self.q.put_nowait({"kind": "stop"})
        except queue.Full:
            pass

    # ---- worker side
    def _run(self) -> None:
        while True:
            item = self.q.get()
            try:
                if item["kind"] == "stop":
                    return
                self._handle(item)
            except Exception:  # noqa: BLE001 - the worker never dies
                pass
            finally:
                self.q.task_done()

    def _handle(self, item: dict) -> None:
        c, kind = self.c, item["kind"]
        rec: dict = {"ts": round(_clock(), 3), "t": dt.datetime.fromtimestamp(_clock()).isoformat(timespec="seconds"),
                     "bot": c.bot, "channel": c.channel, "mode": c.mode}
        if kind == "heartbeat":
            res = send_heartbeat(c, item["ok"], item["note"])
            rec.update(kind="heartbeat", ok=item["ok"], note=redact(item["note"], c.secrets)[:200],
                       calls=item["calls"], results=res,
                       result=("sent" if res else "no-destination"))
        elif kind == "alert":
            res = send_alert(c, item["level"], item["text"])
            rec.update(kind="alert", level=item["level"], key=item["key"],
                       text=redact(item["text"], c.secrets)[:MAX_TEXT], results=res,
                       result=("sent" if res else "no-destination"))
        else:
            rec.update(kind="alert", level=item["level"], key=item["key"],
                       text=redact(item["text"], c.secrets)[:MAX_TEXT], results={}, result=item["result"])
        if self.dropped:
            rec["queue_dropped"], self.dropped = self.dropped, 0
        _journal(c, rec)


def _journal(c: _Cfg, rec: dict) -> None:
    try:
        c.journal.parent.mkdir(parents=True, exist_ok=True)
        with open(c.journal, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- public API
_A: _Alerter | None = None
_glock = threading.Lock()


def _load_env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    if env is not None:
        return env
    merged: dict[str, str] = {}
    try:
        from dotenv import dotenv_values
        merged.update({k: v for k, v in dotenv_values(ROOT / ".env").items() if k.startswith("ALERT_") and v})
    except Exception:  # noqa: BLE001
        pass
    merged.update({k: v for k, v in os.environ.items() if k.startswith("ALERT_")})   # only ALERT_*, nothing else
    return merged


def configure(bot: str, channel: str, mode: str, env: Mapping[str, str] | None = None) -> None:
    """Read destinations from `env` (default: ALERT_* from .env, then os.environ). Safe to call more than once."""
    global _A
    try:
        cfg = _Cfg(bot, channel, mode, _load_env(env))
        with _glock:
            old, _A = _A, _Alerter(cfg)
        if old is not None:
            old.stop()
    except Exception:  # noqa: BLE001
        pass


def heartbeat(ok: bool = True, note: str = "") -> None:
    """The bot's main loop is alive. ok=False reports a loop that runs but is unhealthy (halted, venue down)."""
    try:
        a = _A
        if a is not None:
            a.heartbeat(bool(ok), str(note))
    except Exception:  # noqa: BLE001
        pass


def alert(level: str, key: str, text: str) -> None:
    """Push an alert. `key` identifies the condition (e.g. "halt:daily-loss", "naked:XMR") for deduplication."""
    try:
        a = _A
        if a is not None:
            a.alert(str(level), str(key), str(text))
    except Exception:  # noqa: BLE001
        pass


def flush(timeout_s: float = 3.0) -> None:
    """Wait up to timeout_s for queued alerts to be sent."""
    try:
        a = _A
        if a is not None:
            a.flush(float(timeout_s))
    except Exception:  # noqa: BLE001
        pass


def _reset() -> None:
    """Tests: drop the configured alerter."""
    global _A
    with _glock:
        old, _A = _A, None
    if old is not None:
        old.stop()


# ---------------------------------------------------------------- runbook check
def _cli(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m lbot.alerts")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("test", help="send one info alert and one heartbeat to every configured destination")
    t.add_argument("--channel", default="alerts-test")
    a = ap.parse_args(argv)
    if a.cmd != "test":
        return 2
    cfg = _Cfg("lbot", a.channel, "test", _load_env(None))
    if not cfg.any_destination():
        print("no destination configured (set ALERT_HEARTBEAT_URL / ALERT_NTFY_URL / ALERT_TELEGRAM_BOT_TOKEN+"
              "ALERT_TELEGRAM_CHAT_ID / ALERT_WEBHOOK_URL in .env)")
        return 2
    results = {}
    results.update(send_alert(cfg, "info", "alert test: if you can read this, push alerts work"))
    results.update(send_heartbeat(cfg, True, "alert test"))
    ok = True
    for dest in ("heartbeat", "ntfy", "telegram", "webhook"):
        if dest in results:
            good = results[dest].isdigit() and 200 <= int(results[dest]) < 300
            ok &= good
            print(f"{dest:10s} {results[dest]:>14s}  {'OK' if good else 'FAILED'}")
    _journal(cfg, {"ts": round(_clock(), 3), "kind": "test", "channel": a.channel, "results": results})
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
