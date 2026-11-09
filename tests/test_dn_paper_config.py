"""The paper config with the 72 h measured costs (Jenson, 30 Oct 2026: paper only): IOC hedges at once, legging 3.2 bps,
80% IOC share (calibrated 9 Nov 2026, docs/delta-neutral-costs.md), so the entry bar is 0.00142 %/h; the live template carries the
same model, the code defaults keep the old one."""
from pathlib import Path

import pytest

from lbot.strategies import dn_config as dncfg
from lbot.strategies.delta_neutral import HEDGE, TX, FundingBook, MarketPlan, Planner, one_way_cost_bps
from dn_fixtures import Clock, make_cfg

ROOT = Path(__file__).resolve().parent.parent
MIDS = {"BTC": 80000.0, "ETH": 2400.0, "SOL": 100.0}


def paper_cfg():
    return dncfg.load_dn_config(str(ROOT / "config.dn-paper.example.yaml"))


def test_the_paper_config_hedges_with_iocs_and_prices_entries_at_the_measured_cost():
    cfg = paper_cfg()
    d = cfg["dn"]
    assert cfg["mode"] == "paper" and not cfg.get("live")
    assert d["hedge_env"] == "rh" and d["hedge"]["mode"] == "taker"
    assert d["costs_bps"]["legging"] == 3.2 and d["costs_bps"]["hedge_taker_share"] == 0.8
    assert one_way_cost_bps(cfg) == pytest.approx(1.5 + 0.0 + 0.8 * 0.5 + 3.2)          # TxFlow maker + IOC + legging
    pl = Planner(cfg)
    assert pl.net_rate(0.00142) == pytest.approx(0.00142 - 2 * 0.051 / 72, abs=1e-6)  # the bar: ~0.00142 %/h


def test_a_carry_that_cleared_the_old_bar_does_not_enter_on_the_paper_config(tmp_path):
    """0.0010 %/h cleared the modelled 0.00074 (the 72 h runs entered SOL at 0.00079 and lost); at the measured cost it
    does not pay a round trip, and 0.0020 still does."""
    clock = Clock()
    fb = FundingBook(2.0, clock)
    for s, c in {"BTC": 0.0, "ETH": 0.0010, "SOL": 0.0020}.items():
        fb.update(TX, s, -c / 2)
        fb.update(HEDGE, s, c / 2)
    clock.advance(7 * 3600)                                     # past the 6 h sign confirmation
    for s in MIDS:
        fb.update(TX, s, fb.get(TX, s))
    plans = {s: MarketPlan() for s in MIDS}
    new_paper, _, _ = Planner(paper_cfg()).plan(plans, fb, 1300.0, clock(), None, MIDS)
    new_old, _, _ = Planner(make_cfg(tmp_path, profile="default")).plan(plans, fb, 1300.0, clock(), None, MIDS)
    assert new_old["ETH"].dir == 1 and new_old["SOL"].dir == 1                 # the old model enters both
    assert new_paper["ETH"].dir == 0 and new_paper["SOL"].dir == 1             # the measured one only SOL


def test_live_template_carries_the_calibrated_model_and_the_code_defaults_keep_the_old_one():
    """The live template: IOC hedges, legging 3.2, 80% IOC share (above the cost floor); the code defaults stay old
    (maker-first, legging 1.0, 30% IOC), which `lbot.dn check` flags."""
    live = dncfg.load_dn_config(str(ROOT / "config.dn.example.yaml"))
    assert live["dn"]["hedge"]["mode"] == "taker"
    assert live["dn"]["costs_bps"]["legging"] == 3.2 and live["dn"]["costs_bps"]["hedge_taker_share"] == 0.8
    assert dncfg.check_cost_floor(live, "live") is None
    d = dncfg.DN_DEFAULTS["dn"]
    assert d["hedge"]["mode"] == "maker_first" and d["costs_bps"]["legging"] == 1.0
