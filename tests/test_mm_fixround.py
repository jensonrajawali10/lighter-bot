"""MM fix round after the independent audit: blind-feed stages, flapping-feed loss halt, alert resets, loss-protection
ceilings, day roll during a flatten, resync flag, Lighter eligibility gate, reference/confirmed strictness."""
import asyncio
import copy

import pytest

from conftest import build_engine, make_ref, set_book
from lbot import alerts
from lbot import config as cfgmod
from lbot.envs import EnvError
from lbot.orders import Fill
from test_engine import settle, step
from test_mm_safety import build_live, creates, long_btc, flat, rec, alert_keys  # noqa: F401


async def stale_tick(eng, clock, dt):
    clock.advance(dt)
    await eng.tick()


def rest_stub(eng, mark):
    calls = []

    async def fetch(sym):
        calls.append(sym)
        return mark if sym == "BTC" else None
    eng.ex.fetch_rest_mark = fetch
    return calls


# ------------------------------------------------------------------ 1. blind feed, three stages
@pytest.mark.asyncio
async def test_blind_stage1_alert_and_unhealthy_heartbeat_after_30_s(feed, cfg, clock, rec):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    for _ in range(5):                                       # 25 s blind: not yet
        await stale_tick(eng, clock, 5.0)
    await eng.loop_once()
    assert "blind:BTC" not in alert_keys(rec) and all(ok for ok, _ in rec["heartbeat"])
    for _ in range(3):
        await stale_tick(eng, clock, 5.0)
    await eng.loop_once()
    assert ("crit", "blind:BTC") in [(lv, k) for lv, k, _ in rec["alert"]]
    assert rec["heartbeat"][-1][0] is False and "blind" in rec["heartbeat"][-1][1]
    n = alert_keys(rec).count("blind:BTC")
    for _ in range(14):                                      # 70 s more: repeats, not every tick
        await stale_tick(eng, clock, 5.0)
    assert 2 <= alert_keys(rec).count("blind:BTC") - n + 1 <= 4
    set_book(feed, "BTC", [(80000.0, 1.0)], [(80001.0, 1.0)], clock.t, nonce=70)     # feed back
    await settle(eng, clock, feed, 5)
    await eng.loop_once()
    assert rec["heartbeat"][-1][0] is True and eng.blind_syms() == []


@pytest.mark.asyncio
async def test_blind_stage2_rest_mark_drives_equity_and_the_loss_halt(feed, cfg, clock, rec):
    cfg["risk"]["unwind"]["enabled"] = False                 # keep the position: isolate the blind-feed path
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    calls = rest_stub(eng, 76800.0)                          # the real price fell 4%: -16 USD on $400
    for _ in range(40):                                      # the WebSocket book is dead (stale, still shows 80000)
        await stale_tick(eng, clock, 2.0)
    assert calls
    assert eng.risk.loss_halt is not None and "daily loss" in eng.risk.loss_halt
    assert "halt:daily-loss" in alert_keys(rec, "crit")
    assert flat(eng)                      # and the halt's flatten could be priced (off the REST mark) on a dead book


@pytest.mark.asyncio
async def test_blind_stage3_flattens_off_the_rest_mark_on_testnet_not_in_paper(feed, cfg, clock, rec):
    cfg["risk"]["unwind"]["enabled"] = False                 # keep the position: isolate the blind-feed path
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    rest_stub(eng, 80000.0)
    for _ in range(200):                                     # 400 s blind, paper: alert + mark, but never a flatten
        await stale_tick(eng, clock, 2.0)
    assert not flat(eng) and "blind-flatten:BTC" not in alert_keys(rec)
    eng.mode = "testnet"
    for _ in range(40):
        await stale_tick(eng, clock, 2.0)
    assert flat(eng)
    assert "blind-flatten:BTC" in alert_keys(rec, "crit")
    assert eng.risk.vetoes.get("unwind-slippage", 0) == 0


@pytest.mark.asyncio
async def test_blind_flatten_needs_a_rest_mark(feed, cfg, clock, rec):
    cfg["risk"]["unwind"]["enabled"] = False                 # keep the position: isolate the blind-feed path
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    eng.mode = "testnet"                                     # no fetch_rest_mark on the paper exchange: no mark
    for _ in range(200):
        await stale_tick(eng, clock, 2.0)
    assert not flat(eng) and "blind:BTC" in alert_keys(rec, "crit")


@pytest.mark.asyncio
async def test_lighter_fetch_rest_mark_reads_the_rest_book(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path)
    assert await ex.fetch_rest_mark("BTC") is None            # empty book
    fl.rest_book = {"BTC": (79000.0, 79002.0), "ETH": (2400.0, 2399.0)}
    assert await ex.fetch_rest_mark("BTC") == 79001.0
    assert await ex.fetch_rest_mark("ETH") is None            # crossed: refused


@pytest.mark.asyncio
async def test_lighter_blind_flatten_end_to_end(feed, cfg, clock, tmp_path, rec):
    cfg["risk"]["unwind"]["enabled"] = False                 # keep the position: isolate the blind-feed path
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    fl.positions["BTC"] = 0.005
    ex.positions["BTC"] = 0.005
    fl.rest_book = {"BTC": (79999.0, 80001.0)}
    for _ in range(220):                                     # the market-data socket dies; the account side is fine
        clock.advance(2.0)
        await eng.tick()
    ioc = [tx for tx in creates(fl) if not tx["post_only"]]
    assert len(ioc) == 1 and ioc[0]["reduce_only"] and abs(fl.positions["BTC"]) < 1e-9


# ------------------------------------------------------------------ 2. flapping feed vs the loss halt
@pytest.mark.asyncio
async def test_untrusted_time_inside_one_window_is_capped_then_the_loss_halts(feed, cfg, clock):
    cfg["risk"]["unwind"]["enabled"] = False
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    set_book(feed, "BTC", [(76799.0, 1.0)], [(76801.0, 1.0)], clock.t, nonce=50)
    drop = {"BTC": 76800.0, "ETH": 2400.05, "SOL": 100.005}
    for _ in range(3):                                       # 3 s trusted, past the limit: timer started
        await step(eng, clock, feed, 1.0, prices=drop)
    assert eng.risk.loss_halt is None and eng._loss_active
    for _ in range(50):                                      # 50 s dark: timer paused, window not yet exhausted
        feed.books["BTC"].updated = clock.t - 10
        await stale_tick(eng, clock, 1.0)
    assert eng.risk.loss_halt is None
    for _ in range(15):                                      # past 60 s of untrusted time: halt on the last trusted eq
        feed.books["BTC"].updated = clock.t - 10
        await stale_tick(eng, clock, 1.0)
    assert eng.risk.loss_halt is not None


@pytest.mark.asyncio
async def test_a_loss_that_clears_on_trusted_data_resets_the_timer(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    eng.ex.capital -= 20.0
    await settle(eng, clock, feed, 50)
    assert eng._loss_active and eng._loss_trusted_s > 5
    eng.ex.capital += 20.0
    await settle(eng, clock, feed, 5)
    assert not eng._loss_active and eng._loss_trusted_s == 0 and eng._loss_untrusted_s == 0


# ------------------------------------------------------------------ 3. alert resets
@pytest.mark.asyncio
async def test_flatten_alert_timer_resets_when_the_flatten_ends(feed, cfg, clock, tmp_path, rec):
    cfg["exit"]["flatten_timeout_s"] = 5.0
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    feed.books["BTC"].reset()
    (tmp_path / "FLATTEN").write_text("")
    prices = {"BTC": 80000.5, "ETH": 2400.05, "SOL": 100.005}
    await settle(eng, clock, feed, 80, prices=prices)
    assert alert_keys(rec, "crit") == ["flatten-incomplete"] and eng._flatten_alert_at > 0
    (tmp_path / "FLATTEN").unlink()
    await settle(eng, clock, feed, 5, prices=prices)
    assert eng._flatten_alert_at == 0.0


# ------------------------------------------------------------------ 4. loss-protection ceilings
@pytest.mark.parametrize("key,bad", [("loss_confirm_s", 31.0), ("flatten_on_loss_halt", False),
                                     ("min_liq_distance_pct", 19.0), ("book_stale_s", 11.0),
                                     ("max_dev_bps", 101.0), ("blind_alert_s", 61.0), ("blind_flatten_s", 901.0)])
def test_loss_protection_knobs_are_bounded_for_testnet_and_live(cfg, key, bad):
    cfgmod.check_hard_ceilings(cfg, "live")                 # the defaults pass
    c = copy.deepcopy(cfg)
    c["risk"][key] = bad
    cfgmod.check_hard_ceilings(c, "paper")                  # paper is never limited
    for m in ("testnet", "live"):
        with pytest.raises(EnvError, match=key):
            cfgmod.check_hard_ceilings(c, m)


def test_loss_protection_limits_at_the_boundary_pass(cfg):
    c = copy.deepcopy(cfg)
    c["risk"].update(loss_confirm_s=30.0, book_stale_s=10.0, max_dev_bps=100.0, blind_alert_s=60.0,
                     blind_flatten_s=900.0, min_liq_distance_pct=20.0)
    cfgmod.check_hard_ceilings(c, "live")
    c["risk"]["blind_alert_s"], c["risk"]["blind_flatten_s"] = 100.0, 50.0
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.validate(c)


# ------------------------------------------------------------------ 5. day roll during a flatten
@pytest.mark.asyncio
async def test_the_day_does_not_roll_while_a_loss_halt_flatten_is_unfinished(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    prices = {"BTC": 80000.5, "ETH": 2400.05, "SOL": 100.005}
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    eng.risk.loss_halt = "daily loss 16.00 USD <= -15.00"
    day0 = eng.risk.day_key
    feed.books["BTC"].reset()                                # the exit cannot go out: the flatten is unfinished
    clock.t = (int(clock.t) // 86400 + 1) * 86400 + 5
    set_book(feed, "ETH", [(2400.0, 20.0)], [(2400.1, 20.0)], clock.t, nonce=90)
    await settle(eng, clock, feed, 10, prices=prices)
    assert eng.risk.day_key == day0 and eng.risk.loss_halt is not None
    set_book(feed, "BTC", [(80000.0, 1.0)], [(80001.0, 1.0)], clock.t, nonce=91)
    await settle(eng, clock, feed, 60, prices=prices)
    assert flat(eng) and eng.risk.day_key != day0 and eng.risk.loss_halt is None


# ------------------------------------------------------------------ 6. resync flag
@pytest.mark.asyncio
async def test_resync_flag_clears_only_in_the_forced_path_after_a_real_read(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path)
    ex._resync_pending = True
    await ex.reconcile()                                     # the 60 s poll: not a resync
    assert ex._resync_pending
    real = ex._get_account

    async def nothing():
        return None
    ex._get_account = nothing
    await ex.reconcile(force=True)                           # no account came back: not a read
    assert ex._resync_pending
    ex._get_account = real
    await ex.reconcile(force=True)
    assert not ex._resync_pending


# ------------------------------------------------------------------ 7. Lighter eligibility gate + strictness
OK_LT = {"eligibility_confirmed": True, "eligibility_reference": "Jenson, read Lighter terms 2026-11-09",
         "account_allocation": "mm"}


def live_cfg(cfg, env="rh"):
    c = copy.deepcopy(cfg)
    c["env"], c["live"] = env, True
    c["lighter"] = copy.deepcopy(OK_LT)
    return c


@pytest.mark.parametrize("env", ["rh", "mainnet"])
def test_mm_live_on_lighter_needs_eligibility_and_the_mm_allocation(cfg, env):
    c = live_cfg(cfg, env)
    cfgmod.check_live_gate(c, "live", True)                  # all set
    for k, bads in (("eligibility_confirmed", [None, False, 0, "", "  ", "true", 1]),
                    ("eligibility_reference", [None, False, 0, "", "  ", ["x"]]),
                    ("account_allocation", ["", None, "xmr-hedge", "rh-pair-hedge", "MM"])):
        for bad in bads:
            c2 = copy.deepcopy(c)
            c2["lighter"][k] = bad
            with pytest.raises(EnvError, match="lighter\\."):
                cfgmod.check_live_gate(c2, "live", True)
    c3 = copy.deepcopy(c)
    del c3["lighter"]
    with pytest.raises(EnvError, match="lighter\\."):
        cfgmod.check_live_gate(c3, "live", True)
    cfgmod.check_live_gate(cfg, "paper", False)              # paper / testnet never ask
    t = copy.deepcopy(cfg)
    t["env"] = "testnet"
    cfgmod.check_live_gate(t, "testnet", False)


def test_the_default_config_and_examples_keep_the_lighter_keys_closed(cfg):
    assert cfg["lighter"] == {"eligibility_confirmed": False, "eligibility_reference": "", "account_allocation": ""}
    import yaml
    from pathlib import Path
    for f in ("config.example.yaml", "config.dn.example.yaml", "config.dn-xmr.example.yaml"):
        d = yaml.safe_load((Path(__file__).resolve().parent.parent / f).read_text(encoding="utf-8"))
        assert d["lighter"] == {"eligibility_confirmed": False, "eligibility_reference": "", "account_allocation": ""}


@pytest.mark.parametrize("bad", [None, False, 0, "", "  "])
def test_txflow_permission_reference_must_be_a_real_string(cfg, bad):
    c = copy.deepcopy(cfg)
    c["env"], c["live"] = "txflow", True
    c["txflow"] = {"bot_permission_confirmed": True, "permission_reference": "email 2026-11-01"}
    cfgmod.check_live_gate(c, "live", True)
    c["txflow"]["permission_reference"] = bad
    with pytest.raises(EnvError, match="WRITTEN bot permission"):
        cfgmod.check_live_gate(c, "live", True)


@pytest.mark.parametrize("bad", [None, False, 0, "", "  ", "true", 1])
def test_txflow_permission_confirmed_must_be_literally_true(cfg, bad):
    c = copy.deepcopy(cfg)
    c["env"], c["live"] = "txflow", True
    c["txflow"] = {"bot_permission_confirmed": bad, "permission_reference": "email 2026-11-01"}
    with pytest.raises(EnvError, match="WRITTEN bot permission"):
        cfgmod.check_live_gate(c, "live", True)


def pair_cfg(tmp_path, hedge="rh"):
    from dn_fixtures import make_cfg
    c = make_cfg(tmp_path, hedge_env=hedge, **({"primary_env": "dydx"} if hedge == "mainnet" else {}))
    c["live"] = True
    c["txflow"] = {"bot_permission_confirmed": True, "permission_reference": "email 2026-11-01"}
    return c


def test_pair_gate_rh_hedge_needs_the_rh_pair_hedge_allocation(tmp_path):
    from lbot.strategies import dn_config as dncfg
    c = pair_cfg(tmp_path)
    with pytest.raises(EnvError, match="lighter.eligibility_confirmed"):
        dncfg.check_pair_gate(c, "live", True)
    ok = {"eligibility_confirmed": True, "eligibility_reference": "my reading", "account_allocation": "rh-pair-hedge"}
    c["lighter"] = copy.deepcopy(ok)
    dncfg.check_pair_gate(c, "live", True)
    for k, bads in (("eligibility_confirmed", [None, False, 0, "", "true"]),
                    ("eligibility_reference", [None, False, 0, "", "  "]),
                    ("account_allocation", ["", "mm", "xmr-hedge"])):
        for bad in bads:
            c2 = copy.deepcopy(c)
            c2["lighter"][k] = bad
            with pytest.raises(EnvError, match="lighter"):
                dncfg.check_pair_gate(c2, "live", True)
    dncfg.check_pair_gate(pair_cfg(tmp_path), "paper", False)


def test_pair_gate_blank_txflow_reference_is_refused(tmp_path):
    from lbot.strategies import dn_config as dncfg
    for bad in (None, "", "  ", False, 0):
        c = pair_cfg(tmp_path)
        c["txflow"]["permission_reference"] = bad
        with pytest.raises(EnvError, match="WRITTEN bot permission"):
            dncfg.check_pair_gate(c, "live", True)


def test_pair_gate_mainnet_hedge_keeps_the_xmr_allocation_and_rejects_blank_reference(tmp_path):
    from lbot.strategies import dn_config as dncfg
    c = pair_cfg(tmp_path, "mainnet")
    c["lighter"] = {"eligibility_confirmed": True, "eligibility_reference": None, "account_allocation": "xmr-hedge"}
    with pytest.raises(EnvError, match="eligibility"):
        dncfg.check_lighter_mainnet_hedge(c)
    c["lighter"]["eligibility_reference"] = "my reading"
    dncfg.check_lighter_mainnet_hedge(c)
    c["lighter"]["account_allocation"] = "rh-pair-hedge"
    with pytest.raises(EnvError, match="xmr-hedge"):
        dncfg.check_lighter_mainnet_hedge(c)
