"""Supervisor loop (run_bot.run_loop, shared by run_bot.py and run_dn.py): absolute --hours deadline, alerts,
FLATTEN/STOP rules, portability helpers. The child bot is a tiny `python -c` script; the clock is a fake."""
import json
import os
import sys
import time

import pytest

import run_bot
from lbot import alerts

CH = "chtest"


class FakeClock:
    def __init__(self):
        self.t = 1_000_000.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += self.step


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(run_bot, "ROOT", tmp_path)
    monkeypatch.setattr(run_bot, "BOT_LOG", tmp_path / "logs" / f"bot-{CH}.log")
    monkeypatch.setattr(run_bot, "TICK_S", 0.02)
    monkeypatch.setattr(run_bot, "QUIET_S", 300)
    clk = FakeClock()
    clk.step = 600.0
    monkeypatch.setattr(run_bot, "_now", clk.now)
    monkeypatch.setattr(run_bot, "_sleep", clk.sleep)
    monkeypatch.setenv("ALERT_LOG_DIR", str(tmp_path / "alog"))
    for k in list(os.environ):
        if k.startswith("ALERT_") and k != "ALERT_LOG_DIR":
            monkeypatch.delenv(k)
    monkeypatch.setattr(alerts, "_load_env", lambda e: {"ALERT_LOG_DIR": str(tmp_path / "alog")})
    yield tmp_path, clk
    alerts._reset()


def child(root, code_for_run):
    """A build_cmd whose child appends its argv to spawns.txt and exits with code_for_run(n) (n = 1-based run)."""
    calls = []
    script = (
        "import sys,pathlib,time\n"
        "r=pathlib.Path(sys.argv[1]); n=len(r.read_text().splitlines()) if r.exists() else 0\n"
        "r.open('a').write(' '.join(sys.argv[2:])+'\\n')\n"
        "code=int(sys.argv[3]); \n"
        "time.sleep(float(sys.argv[4]))\n"
        "sys.exit(code)\n")

    def build(remaining):
        calls.append(remaining)
        n = len(calls)
        spec = code_for_run(n)
        code, nap = spec if isinstance(spec, tuple) else (spec, 0.0)
        return [sys.executable, "-c", script, str(root / "spawns.txt"), "--hours", str(code), str(nap)] \
            if False else [sys.executable, "-c", script, str(root / "spawns.txt"), f"n={n}", str(code), str(nap)]

    return build, calls


def run(env_, build, hours=None, **kw):
    root, _ = env_
    rc = run_bot.run_loop(label=CH, mode="paper", channel=CH, build_cmd=build, hours=hours, **kw)
    return rc


def journal(root):
    alerts.flush(5)
    p = root / "alog" / f"alerts-{CH}.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def spawns(root):
    p = root / "spawns.txt"
    return p.read_text().splitlines() if p.exists() else []


def test_respawn_gets_remaining_hours_and_deadline_ends_supervisor(env):
    root, clk = env
    clk.step = 1800.0                                   # each restart wait costs half an hour
    build, calls = child(root, lambda n: 1)
    assert run(env, build, hours=1.0) == 0
    assert len(calls) == 2                              # t=0 (1.0 h left), t=1800 (0.5 h left), t=3600: deadline
    assert calls[0] == pytest.approx(1.0, abs=1e-6) and calls[1] == pytest.approx(0.5, abs=1e-6)
    assert "deadline reached" in (root / "logs" / f"supervisor-{CH}.log").read_text()


def test_no_hours_means_no_deadline_arg(env):
    root, clk = env
    build, calls = child(root, lambda n: 0)
    assert run(env, build, hours=None) == 0
    assert calls == [None]


def test_crash_loop_alerts_crit_and_exit_alert_info(env):
    root, clk = env
    clk.step = 600.0
    build, calls = child(root, lambda n: 1)
    assert run(env, build, hours=0.5) == 0              # spawns at t=0, 600, 1200; deadline 1800
    assert len(calls) == 3
    j = journal(root)
    crit = [r for r in j if r["level"] == "crit"]
    assert len(crit) == 1 and crit[0]["key"] == f"sup-crashloop:{CH}"
    assert j[-1]["level"] == "info" and j[-1]["key"] == f"sup-exit:{CH}"


def test_no_crash_loop_when_restarts_are_spread_out(env):
    root, clk = env
    clk.step = 2000.0                                   # 3 crashes need > 1 h apart: window slides
    build, calls = child(root, lambda n: 1 if n < 4 else 0)
    run(env, build)
    assert len(calls) == 4
    assert not [r for r in journal(root) if r["level"] == "crit"]


def test_exit_2_is_crit_and_not_restarted(env):
    root, clk = env
    build, calls = child(root, lambda n: 2)
    assert run(env, build) == 0
    assert len(calls) == 1
    j = journal(root)
    assert any(r["level"] == "crit" and r["key"] == f"sup-exit2:{CH}" for r in j)


def test_clean_exit_is_info_only(env):
    root, clk = env
    build, calls = child(root, lambda n: 0)
    run(env, build)
    j = journal(root)
    assert [r["level"] for r in j] == ["info"]


def test_quiet_log_kill_is_warn_then_restart(env, monkeypatch):
    root, clk = env
    monkeypatch.setattr(run_bot, "QUIET_S", 1.5)
    log = root / "logs" / f"bot-{CH}.log"
    log.write_text("x")
    old = time.time() - 1000
    os.utime(log, (old, old))

    def spec(n):
        if n > 1:
            os.utime(log, None)                         # the restarted bot writes its log again
            return (0, 0.0)
        return (0, 30.0)                                # the first bot hangs, log untouched

    build, calls = child(root, spec)
    assert run(env, build, quiet_restart_s=0.0) == 0
    assert len(calls) == 2
    j = journal(root)
    assert any(r["level"] == "warn" and r["key"] == f"sup-quiet:{CH}" for r in j)
    assert "quiet" in (root / "logs" / f"supervisor-{CH}.log").read_text()


def test_stop_file_blocks_start(env):
    root, clk = env
    (root / "STOP").write_text("")
    build, calls = child(root, lambda n: 0)
    assert run(env, build) == 0
    assert calls == [] and spawns(root) == []


def test_flatten_pending_beats_stop_and_stays_down_when_done(env):
    root, clk = env
    (root / "STOP").write_text("")
    fl = root / "FLATTEN"
    fl.write_text("")
    past = time.time() - 100
    os.utime(fl, (past, past))
    flat_json = root / "logs" / f"flattened-{CH}.json"

    def code(n):                                        # run 1 exits 0 without flattening; run 2 writes the file
        if n == 2:
            flat_json.write_text(json.dumps({"t": time.time()}))
        return 0

    # the child cannot write the file itself here, so build() does it on the 2nd spawn (just before it starts)
    build, calls = child(root, code)
    assert run(env, build) == 0
    assert len(calls) == 2                              # restarted once because FLATTEN was not confirmed
    assert run(env, build) == 0                         # now flattened: nothing starts, even though STOP + FLATTEN exist
    assert len(calls) == 2
    assert "FLATTEN done" in (root / "logs" / f"supervisor-{CH}.log").read_text()


def test_stale_flattened_file_does_not_count(env):
    root, clk = env
    fl = root / "FLATTEN"
    fl.write_text("")
    (root / "logs" / f"flattened-{CH}.json").write_text(json.dumps({"t": time.time() - 500}))
    now = time.time()
    os.utime(fl, (now, now))                            # FLATTEN is newer than the confirmation
    assert run_bot.flatten_state(root, CH) == "pending"
    os.utime(fl, (now - 1000, now - 1000))
    assert run_bot.flatten_state(root, CH) == "done"
    (root / "logs" / f"flattened-{CH}.json").write_text("{not json")
    assert run_bot.flatten_state(root, CH) == "pending"
    fl.unlink()
    assert run_bot.flatten_state(root, CH) == "none"


def test_popen_kwargs_and_python_are_portable(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert run_bot.popen_kwargs() == {}                  # creationflags would raise ValueError on POSIX
    assert str(run_bot.console_python()) == sys.executable
    monkeypatch.setattr(sys, "platform", "win32")
    assert run_bot.popen_kwargs() == {"creationflags": run_bot.CREATE_NO_WINDOW}


def test_run_dn_passes_remaining_hours_and_quiet_delay(tmp_path, monkeypatch):
    import run_dn
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(run_dn, "ROOT", tmp_path)
    monkeypatch.setattr(run_bot, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["run_dn.py", "--mode", "paper", "--hours", "24"])
    monkeypatch.setattr(run_dn.singleton, "acquire", lambda *a, **k: True)
    got = {}
    monkeypatch.setattr(run_bot, "run_loop", lambda **kw: got.update(kw) or 0)
    assert run_dn.main() == 0
    cmd = got["build_cmd"](5.5)
    assert cmd[1:3] == ["-m", "lbot.dn"] and cmd[-2:] == ["--hours", "5.5000"]
    assert "--hours" not in got["build_cmd"](None)
    assert got["hours"] == 24 and got["quiet_restart_s"] == 5 and got["bot_mutex"] is None


def test_run_trend_has_no_relative_deadline():
    src = open(os.path.join(os.path.dirname(run_bot.__file__), "run_trend.py"), encoding="utf-8").read()
    assert 'tp.state["started"]' in src                  # anchored to the persisted first start, not to each launch


def test_connectivity_error_exits_1_not_2(monkeypatch, capsys):
    import asyncio
    from lbot import __main__ as m, app as appmod, config as cfgmod
    from lbot.envs import ConnectivityError, EnvError
    monkeypatch.setattr(cfgmod, "load_config", lambda p=None: {**__import__("copy").deepcopy(cfgmod.DEFAULTS), "_root": "."})
    monkeypatch.setattr(appmod, "setup_logging", lambda *a, **k: None)

    class FakeApp:
        exit_code = 0

        def __init__(self, *a):
            pass

        async def run(self, hours=None):
            raise self.exc
    monkeypatch.setattr(appmod, "App", FakeApp)
    for exc, want in ((ConnectivityError("books"), 1), (EnvError("bad key"), 2)):
        FakeApp.exc = exc
        assert m.main(["run", "--mode", "paper"]) == want
    assert not issubclass(ConnectivityError, EnvError)


