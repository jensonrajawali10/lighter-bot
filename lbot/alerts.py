"""Outside alerts: a heartbeat to a dead-man switch, and push alerts to Jenson's phone.

STABLE CONTRACT. Strategy and engine code call only these four functions; the transports behind them can change.

    configure(bot, channel, mode, env=None)   once at start; reads the destinations from the environment (.env)
    heartbeat(ok=True, note="")               from the main loop, every iteration; rate-limited inside
    alert(level, key, text)                   level "info" | "warn" | "crit"; repeats of one key are deduplicated
    flush(timeout_s=3.0)                      best effort at shutdown, so the last alert gets out

Rules every implementation keeps:
- Never blocks the caller and never raises (a dead network must not stop a bot or its kill path).
- Does nothing until configure() finds a destination; paper runs with no destination stay silent.
- Never sends a key, a private key or any .env value other than the destination itself.
- Every heartbeat and alert is also written to a local journal (logs/alerts-<channel>.jsonl) whether or not a
  destination is set, so a soak run can show the cadence and the alerts it would have sent.

Destinations (all optional, set by Jenson in .env; see RUNBOOK.md):
    ALERT_HEARTBEAT_URL        dead-man switch ping URL (e.g. a healthchecks.io check); silence = alarm
    ALERT_NTFY_URL             ntfy topic URL for push alerts
    ALERT_TELEGRAM_BOT_TOKEN   + ALERT_TELEGRAM_CHAT_ID: Telegram push alerts
    ALERT_WEBHOOK_URL          generic JSON webhook (Discord / Slack compatible)

This file is the placeholder implementation (journal-free no-ops) so callers can be wired before the transports
land.
"""
from __future__ import annotations

from typing import Mapping

LEVELS = ("info", "warn", "crit")


def configure(bot: str, channel: str, mode: str, env: Mapping[str, str] | None = None) -> None:
    """Read destinations from `env` (default: os.environ after .env is loaded). Safe to call more than once."""
    return None


def heartbeat(ok: bool = True, note: str = "") -> None:
    """The bot's main loop is alive. ok=False reports a loop that runs but is unhealthy (halted, venue down)."""
    return None


def alert(level: str, key: str, text: str) -> None:
    """Push an alert. `key` identifies the condition (e.g. "halt:daily-loss", "naked:XMR") for deduplication."""
    return None


def flush(timeout_s: float = 3.0) -> None:
    """Wait up to timeout_s for queued alerts to be sent."""
    return None
