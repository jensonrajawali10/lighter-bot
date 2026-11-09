"""Audit of run_bot.run_loop / watch / _on_sigterm (aud-ops). Each test FAILS on 3114a6f for the reason in its docstring."""
import asyncio
import json
import os
import subprocess
import sys
import threading

import pytest

import run_bot
from lbot import alerts, singleton

CH = "chaud"


class Clock:
    def __init__(self, step=600.0):
        self.t = 1_000_000.0
        self.step = step
        self.n = 0

    def now(self):
        return self.t

    def sleep(self, s):
        self.n += 1
        self.t += self.step


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(run_bot, "ROOT", tmp_path)
    monkeypatch.setattr(run_bot, "BOT_LOG", tmp_path / "logs" / f"bot-{CH}.log")
    monkeypatch.setattr(run_bot, "TICK_S", 0.02)
    clk = Clock()
    monkeypatch.setattr(run_bot, "_now", clk.now)
    monkeypatch.setattr(run_bot, "_sleep", clk.sleep)
    monkeypatch.setattr(alerts, "_load_env", lambda e: {"ALERT_LOG_DIR": str(tmp_path / "alog")})
    yield tmp_path, clk
    alerts._reset()


def exiting(code):
    return [sys.executable, "-c", f"import sys; sys.exit({code})"]


def non_info(root):
    alerts.flush(5)
    p = root / "alog" / f"alerts-{CH}.jsonl"
    rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []
    return [r for r in rows if r.get("level") in ("warn", "crit")]


def counting_build(cmd_for, stop_at):
    calls = []

    def build(remaining):
        calls.append(remaining)
        if len(calls) >= stop_at:
            raise RuntimeError("second start attempted")          # the test's way out of an endless loop
        return cmd_for(len(calls))

    return build, calls


def test_exit_2_with_flatten_pending_must_not_end_the_supervisor(env):
    """FLATTEN pending + a bot exit 2 (any EnvError at startup, e.g. 'order books did not arrive' after a
    network blip) makes the supervisor exit 0: the positions are never flattened and systemd leaves it down."""
    root, _ = env
    (root / "FLATTEN").write_text("")
    build, calls = counting_build(lambda n: exiting(2), 2)
    with pytest.raises(RuntimeError, match="second start attempted"):
        run_bot.run_loop(label=CH, mode="live", channel=CH, build_cmd=build, hours=None)


def test_deadline_with_flatten_pending_must_still_start_the_bot(env):
    """--hours deadline reached + FLATTEN pending: the supervisor returns 0 before starting the bot, so the
    operator's FLATTEN is silently ignored (the deadline check sits before the FLATTEN logic)."""
    root, _ = env
    (root / "FLATTEN").write_text("")
    build, calls = counting_build(lambda n: exiting(0), 2)
    with pytest.raises(RuntimeError, match="second start attempted"):
        run_bot.run_loop(label=CH, mode="live", channel=CH, build_cmd=build, hours=1e-6)


def test_flatten_pending_bot_exiting_0_forever_must_alert(env):
    """FLATTEN pending and the bot exits 0 without writing the marker (e.g. channel-name mismatch): the supervisor
    restarts it every 30 s forever with no crash-loop accounting and no alert at all."""
    root, _ = env
    (root / "FLATTEN").write_text("")
    build, calls = counting_build(lambda n: exiting(0), 12)
    with pytest.raises(RuntimeError):
        run_bot.run_loop(label=CH, mode="live", channel=CH, build_cmd=build, hours=None)
    assert non_info(root), "12 flatten restarts, nothing sent to the owner"


def test_waiting_for_a_foreign_bot_mutex_forever_must_alert(env, monkeypatch):
    """held_elsewhere() -> sleep 30 s -> retry has no counter and no alert: a hung orphan bot (or a stale holder)
    keeps the supervisor idle and silent. (Only the orphan's own heartbeat, if it still runs, would tell.)"""
    root, clk = env
    monkeypatch.setattr(singleton, "held_elsewhere", lambda name: True)
    real_sleep = clk.sleep

    def sleep(s):
        real_sleep(s)
        if clk.n >= 100:                                      # 100 x 30 s = 50 min of waiting
            raise KeyboardInterrupt
    monkeypatch.setattr(run_bot, "_sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        run_bot.run_loop(label=CH, mode="live", channel=CH, build_cmd=lambda r: exiting(0), hours=None,
                         bot_mutex="Global\\lbot-audit-never-held")
    assert non_info(root), "50 minutes without a bot and no warn/crit"


def test_a_missing_bot_log_counts_as_quiet(tmp_path, monkeypatch):
    """log_age() returns 0.0 when logs/bot-<channel>.log does not exist, so a bot that hangs before it first logs
    (or whose log name does not match the supervisor's channel) is never killed by the quiet-log watchdog."""
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(run_bot, "ROOT", tmp_path)
    monkeypatch.setattr(run_bot, "BOT_LOG", tmp_path / "logs" / "does-not-exist.log")
    monkeypatch.setattr(run_bot, "QUIET_S", 0.3)
    monkeypatch.setattr(run_bot, "TICK_S", 0.05)
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    res = []
    t = threading.Thread(target=lambda: res.append(run_bot.watch("x", p)), daemon=True)
    t.start()
    t.join(4)
    alive = t.is_alive()
    p.kill()
    t.join(5)
    assert not alive, "watch() is still waiting on a bot with no log 4 s after a 0.3 s quiet limit"


def test_sigterm_handler_waits_at_least_the_pair_bots_flatten_timeout(monkeypatch):
    """dn_app.shutdown() flattens on SIGTERM when dn.exit.flatten_on_exit is set (flatten_timeout_s default 120 s),
    but _on_sigterm kills the bot after 20 s (and the unit's TimeoutStopSec is 60 s): a flatten is cut off."""
    from lbot.strategies import dn_config
    waited = []

    class P:
        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, t=None):
            waited.append(t)
            raise subprocess.TimeoutExpired("x", t)

        def kill(self):
            pass

    monkeypatch.setattr(run_bot, "_child", P())
    with pytest.raises(SystemExit):
        run_bot._on_sigterm(15, None)
    flat = dn_config.DN_DEFAULTS["exit"]["flatten_timeout_s"] if "exit" in dn_config.DN_DEFAULTS else dn_config.DN_DEFAULTS["dn"]["exit"]["flatten_timeout_s"]
    assert waited and waited[0] >= flat, f"waits {waited[0]} s, flatten may need {flat} s"


def test_transient_book_timeout_must_not_be_an_exit_2():
    """App.run raises EnvError when the order books do not arrive in 40 s (network down at boot / reboot);
    __main__ maps EnvError to exit 2 = 'config/key problem', which makes the supervisor stop for good (exit 0)."""
    from lbot import app as appmod
    from lbot.envs import EnvError

    class Feed:
        async def run(self):
            await asyncio.sleep(3600)

        async def wait_ready(self, t):
            return False

    async def go():
        a = appmod.App.__new__(appmod.App)
        a.channel, a.mode, a.sources, a.tasks = "c", "live", [], []
        a.stop_event, a.feed = asyncio.Event(), Feed()

        async def nobuild():
            return None
        a.build = nobuild
        await a.run()

    old = (alerts.configure, appmod.awake.hold)
    alerts.configure = lambda *x, **k: None
    appmod.awake.hold = lambda: False
    try:
        with pytest.raises(Exception) as ei:
            asyncio.run(go())
    finally:
        alerts.configure, appmod.awake.hold = old
    assert not isinstance(ei.value, EnvError), "a connectivity blip is raised as EnvError -> exit 2 -> supervisor stops"


def test_posix_lock_dir_is_the_same_however_the_bot_is_launched(monkeypatch, tmp_path):
    """The lock file lives in $LBOT_RUN_DIR, else $XDG_RUNTIME_DIR/lbot, else <tmp>/lbot-<uid>. The systemd units set
    /run/lbot; a bot started by hand (README: `sudo -u lbot ...`) has neither variable, so it locks a DIFFERENT
    file and runs beside the service's bot on the same account."""
    for k in ("LBOT_RUN_DIR", "XDG_RUNTIME_DIR"):
        monkeypatch.delenv(k, raising=False)
    by_hand = singleton.lock_path("Global\\lbot-live-bot")
    monkeypatch.setenv("LBOT_RUN_DIR", str(tmp_path / "run" / "lbot"))
    as_service = singleton.lock_path("Global\\lbot-live-bot")
    assert by_hand == as_service
