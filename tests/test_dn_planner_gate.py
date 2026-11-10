"""Planner (direction by carry, flips only when they pay, weights, min hold), the live gate for the pair, and
secret scrubbing for both venues' keys."""
import logging

import pytest

from lbot import config as core
from lbot.envs import EnvError
from lbot.journal import Journal
from lbot.strategies import dn_config as dncfg
from lbot.strategies.delta_neutral import HEDGE, TX, FundingBook, MarketPlan, Planner, clamp_weights
from dn_fixtures import Clock, make_cfg

H = 3600.0


def fb_with(clock, carries: dict[str, float]):
    fb = FundingBook(2.0, clock)
    for s, c in carries.items():
        fb.update(TX, s, -c / 2)
        fb.update(HEDGE, s, c / 2)
    return fb


MIDS = {"BTC": 80000.0, "ETH": 2400.0, "SOL": 100.0}


def test_enter_only_where_the_carry_pays_a_maker_round_trip(tmp_path):
    clock = Clock()
    cfg = make_cfg(tmp_path, profile="default")       # maker-first on Lighter-RH (0/0 fees): 2.65 bps one way
    pl = Planner(cfg)                                  # (1.5 TxFlow maker + 30% x 0.5 slip + 1.0 legging); 72 h
    assert pl.net_rate(0.0014) == pytest.approx(0.0014 - 2 * 0.0265 / 72)   # -> 0.00074 %/h needed
    fb = fb_with(clock, {"BTC": 0.0005, "ETH": -0.003, "SOL": 0.002})
    plans = {s: MarketPlan() for s in cfg["markets"]}
    new, reasons, _ = pl.plan(plans, fb, 1300.0, clock(), None, MIDS)
    assert new["BTC"].dir == 0 and new["BTC"].usd == 0          # 0.0005 %/h does not pay its round trip
    assert new["ETH"].dir == -1 and new["SOL"].dir == 1         # each in the direction that EARNS the carry
    assert new["ETH"].units < 0 < new["SOL"].units
    assert sum(p.usd for p in new.values()) <= 1300.0 + 1e-6
    assert all(p.usd <= 0.6 * 1300.0 + 1e-6 for p in new.values())


def test_nothing_pays_nothing_is_held(tmp_path):
    clock = Clock()
    cfg = make_cfg(tmp_path, profile="default")
    pl = Planner(cfg)
    fb = fb_with(clock, {"BTC": 0.0003, "ETH": -0.0004, "SOL": 0.0007})
    new, reasons, _ = pl.plan({s: MarketPlan() for s in cfg["markets"]}, fb, 1300.0, clock(), None, MIDS)
    assert all(p.dir == 0 and p.usd == 0 for p in new.values())


def test_entry_waits_for_the_carry_sign_to_hold(tmp_path):
    clock = Clock()
    cfg = make_cfg(tmp_path, profile="default", carry={"entry_confirm_h": 1.0})
    pl = Planner(cfg)
    fb = fb_with(clock, {"SOL": 0.003})
    assert pl.decide("SOL", MarketPlan(), fb, clock())[1] == "entry-unconfirmed"
    clock.advance(1.1 * H)
    fb.update(TX, "SOL", fb.get(TX, "SOL"))
    assert pl.decide("SOL", MarketPlan(), fb, clock()) == (1, "enter")


def test_exit_only_when_holding_costs_more_than_leaving(tmp_path):
    clock = Clock()
    cfg = make_cfg(tmp_path, profile="default")       # exit below -0.0265 % / 24 h = -0.0011 %/h
    pl = Planner(cfg)
    held = MarketPlan(1, 500.0, 5.0, clock() - 10 * H)
    mild = fb_with(clock, {"SOL": -0.001})           # paying a little: cheaper to hold than to leave
    clock.advance(3 * H)
    mild.update(TX, "SOL", mild.get(TX, "SOL"))
    assert pl.decide("SOL", held, mild, clock()) == (1, "hold")
    bad = fb_with(clock, {"SOL": -0.005})
    assert pl.decide("SOL", held, bad, clock())[1] == "exit-unconfirmed"
    clock.advance(4.5 * H)                            # flip_confirm_h 4 (audit 4, M3)
    bad.update(TX, "SOL", bad.get(TX, "SOL"))
    assert pl.decide("SOL", held, bad, clock()) == (0, "exit")
    young = MarketPlan(1, 500.0, 5.0, clock() - 1 * H)
    assert pl.decide("SOL", young, bad, clock())[1] == "exit-min-hold"


def test_hold_only_blocks_entries_and_increases_but_not_exits(tmp_path):
    clock = Clock()
    cfg = make_cfg(tmp_path, profile="default")
    pl = Planner(cfg)
    fb = fb_with(clock, {"BTC": 0.003, "ETH": -0.006, "SOL": 0.004})
    plans = {s: MarketPlan() for s in cfg["markets"]}
    plans["ETH"] = MarketPlan(1, 400.0, 0.16, clock() - 10 * H)  # held long while the carry now pays shorts
    clock.advance(5 * H)
    for s in cfg["markets"]:
        fb.update(TX, s, fb.get(TX, s))
    new, reasons, _ = pl.plan(plans, fb, 1300.0, clock(), None, MIDS, hold_only=True)
    assert new["BTC"].dir == 0 and new["SOL"].dir == 0          # no entries while on hold-only
    assert new["ETH"].dir == 0 and any("ETH:exit" in r for r in reasons)


def test_a_held_market_is_only_resized_up_into_free_room(tmp_path):
    clock = Clock()
    cfg = make_cfg(tmp_path, profile="default")
    pl = Planner(cfg)
    fb = fb_with(clock, {"BTC": 0.0005, "ETH": 0.0005, "SOL": 0.004})
    plans, _, _ = pl.plan({s: MarketPlan() for s in cfg["markets"]}, fb, 1300.0, clock(), None, MIDS)
    assert plans["SOL"].usd == pytest.approx(0.6 * 1300.0)         # one market pays: it gets the cap
    t0 = clock()
    clock.advance(25 * H)
    fb2 = fb_with(clock, {"BTC": 0.0005, "ETH": 0.0005, "SOL": 0.0016})   # still pays, a bit less
    for s in cfg["markets"]:
        fb2.update(TX, s, fb2.get(TX, s))
    again, reasons, _ = pl.plan(plans, fb2, 1300.0, clock(), t0, MIDS)
    assert again["SOL"].usd == pytest.approx(plans["SOL"].usd)      # never churned down while it pays


def test_a_held_market_is_resized_up_only_while_its_carry_clears_the_entry_bar(tmp_path):
    """Paper 28 Oct: the daily rebalance grew an activity-floor $200 SOL position to its full weight at a carry
    under the entry bar (0.00074 %/h). The extra notional is a new entry: it needs the bar."""
    clock = Clock()
    cfg = make_cfg(tmp_path, profile="default")
    pl = Planner(cfg)
    clock.advance(30 * H)
    plans = {s: MarketPlan() for s in cfg["markets"]}
    plans["SOL"] = MarketPlan(1, 200.0, 2.0, clock() - 25 * H)        # held, past the min hold, small
    fb = fb_with(clock, {"BTC": 0.0, "ETH": 0.0, "SOL": 0.0005})       # held, not exiting, under the bar
    new, reasons, _ = pl.plan(plans, fb, 1300.0, clock(), None, MIDS)
    assert new["SOL"].dir == 1 and new["SOL"].usd == pytest.approx(200.0)
    assert not any("resize" in r for r in reasons)
    fb2 = fb_with(clock, {"BTC": 0.0, "ETH": 0.0, "SOL": 0.002})       # clears the bar: grows into free room
    new, reasons, _ = pl.plan(plans, fb2, 1300.0, clock(), None, MIDS)
    assert new["SOL"].usd == pytest.approx(0.6 * 1300.0) and any("SOL:resize" in r for r in reasons)


def test_weights_are_clamped_and_sum_to_one():
    w = clamp_weights({"BTC": 0.0, "ETH": 1.0, "SOL": 10.0}, 0.15, 0.6)
    assert sum(w.values()) == pytest.approx(1.0)
    assert w["BTC"] == pytest.approx(0.15) and w["SOL"] == pytest.approx(0.6)
    assert w["ETH"] == pytest.approx(0.25)
    assert clamp_weights({"A": 0.0, "B": 0.0}, 0.1, 0.9) == {"A": 0.5, "B": 0.5}


def test_min_hold_below_one_hour_is_refused(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg["dn"]["turnover_override"] = {"min_hold_h": 0.05}
    with pytest.raises(core.ConfigError, match="hours, never seconds"):
        dncfg.validate_dn(cfg)


def test_config_refuses_leverage_past_the_liquidation_floor_and_mixed_networks(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg["dn"]["leverage"] = {"txflow": 60.0, "hedge": 5.0}
    with pytest.raises(core.ConfigError, match=r"\[1, 50\]"):
        dncfg.validate_dn(cfg)
    cfg["dn"]["leverage"] = {"txflow": 5.0, "hedge": 40.0}     # 2.5% margin - 1.2% maintenance < the 2.25% floor
    with pytest.raises(core.ConfigError, match="entry floor"):
        dncfg.validate_dn(cfg)
    cfg["dn"]["leverage"] = {"txflow": 20.0, "hedge": 20.0}    # the paper matrix's top setting is allowed
    dncfg.validate_dn(cfg)
    for hedge in ("hl_testnet", "rh_testnet"):                 # real TxFlow + a test hedge venue
        cfg = make_cfg(tmp_path)
        cfg["dn"]["hedge_env"] = hedge
        with pytest.raises(core.ConfigError, match="both be real or both be test"):
            dncfg.validate_dn(cfg)


def test_live_needs_every_key(tmp_path):
    cfg = make_cfg(tmp_path)
    dncfg.check_pair_gate(cfg, "paper", False)
    with pytest.raises(EnvError):
        dncfg.check_pair_gate(cfg, "live", True)                 # live: false
    cfg["live"] = True
    with pytest.raises(EnvError):
        dncfg.check_pair_gate(cfg, "live", False)                # no --live flag
    with pytest.raises(EnvError, match="WRITTEN bot permission"):
        dncfg.check_pair_gate(cfg, "live", True)                 # no TxFlow permission
    cfg["txflow"]["bot_permission_confirmed"] = True
    with pytest.raises(EnvError, match="WRITTEN bot permission"):
        dncfg.check_pair_gate(cfg, "live", True)                 # flag without a reference
    cfg["txflow"]["permission_reference"] = "email from TxFlow support, 2026-11-01"
    with pytest.raises(EnvError, match="lighter.eligibility_confirmed"):
        dncfg.check_pair_gate(cfg, "live", True)                 # the Lighter-RH hedge needs Jenson's eligibility call
    cfg["lighter"] = {"eligibility_confirmed": True, "eligibility_reference": "my reading, 2026-11-09",
                      "account_allocation": "rh-pair-hedge"}
    dncfg.check_pair_gate(cfg, "live", True)                     # every key present
    with pytest.raises(EnvError):
        dncfg.check_pair_gate(cfg, "testnet", False)             # a real env is never a testnet run


def test_testnet_pairs_test_with_test(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg["env"] = "txflow_testnet"
    cfg["dn"]["hedge_env"] = "hl_testnet"
    dncfg.validate_dn(cfg)
    dncfg.check_pair_gate(cfg, "testnet", False)
    with pytest.raises(EnvError):
        dncfg.check_pair_gate(cfg, "testnet", True)              # --live on a testnet run
    with pytest.raises(EnvError):
        dncfg.check_pair_gate(cfg, "live", True)


def test_both_keys_are_scrubbed_from_logs_and_journal(tmp_path, caplog):
    from lbot.hyperliquid_exchange import HlCreds
    tx_key = "0x" + "ab" * 32
    hl_key = "0x" + "cd" * 32
    class TxCreds:                                    # TxFlowCreds' shape: the core filter registers it
        def private_key(self):
            return tx_key
    core.install_secret_filter(TxCreds())
    HlCreds("hl_testnet", "0x" + "11" * 20, hl_key).register_secret()
    lg = logging.getLogger("lbot.test")
    with caplog.at_level(logging.INFO):
        lg.info("keys %s %s", tx_key, hl_key[2:])
    assert tx_key not in caplog.text and hl_key[2:] not in caplog.text
    j = Journal(tmp_path, prefix="dn")
    j.write("x", a=tx_key, b=hl_key)
    j.close()
    text = "".join(p.read_text() for p in tmp_path.glob("dn-*.jsonl"))
    assert tx_key not in text and hl_key not in text and "<redacted>" in text
    c = HlCreds("hl_testnet", "0x" + "11" * 20, hl_key)
    assert hl_key not in repr(c) and hl_key not in str(c)
