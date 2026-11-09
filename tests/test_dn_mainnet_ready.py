"""Pair-bot mainnet-readiness lane: suspend detection, single-leg collateral alerts, alerts + heartbeat wiring,
FLATTEN / STOP kill files, flatten_on_exit, hard ceilings, the calibrated cost floor."""
import json
from pathlib import Path

import pytest

from lbot import alerts
from lbot.envs import EnvError
from lbot.strategies import dn_config as dncfg
from lbot.strategies.delta_neutral import HEDGE, TX, FundingBook, PairController
from dn_fixtures import Clock, build_pair, make_cfg, step, tick_all
from test_dn_pair import net, open_btc, refresh_funding


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def sent(monkeypatch):
    """A recording stand-in for the alerts module's four functions."""
    rec = {"alerts": [], "beats": [], "flushed": 0, "configured": []}
    monkeypatch.setattr(alerts, "alert", lambda level, key, text: rec["alerts"].append((level, key, text)))
    monkeypatch.setattr(alerts, "heartbeat", lambda ok=True, note="": rec["beats"].append(ok))
    monkeypatch.setattr(alerts, "flush", lambda timeout_s=3.0: rec.__setitem__("flushed", rec["flushed"] + 1))
    monkeypatch.setattr(alerts, "configure", lambda *a, **k: rec["configured"].append(a))
    rec["keys"] = lambda: [k for _, k, _ in rec["alerts"]]
    return rec


def kinds(ctl, kind):
    out = []
    for f in sorted(Path(ctl.journal.folder).glob("dn-*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            if r["kind"] == kind:
                out.append(r)
    return out


async def hedged_pair(tmp_path, clock):
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    await open_btc(ctl, clock, txf, hlf)
    await step(ctl, clock, txf, hlf, s=0.5, n=4)
    assert tx_ex.pos_units("BTC") > 0 and abs(net(ctl, "BTC")) < 1e-9
    return ctl, txf, hlf, tx_ex, hl_ex


# ---------------------------------------------------------------- task 1: suspend detection

async def test_a_40_hour_sleep_where_both_clocks_jump_is_reconciled_not_fatal(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    assert [o for o in tx_ex.live_orders() if o.status != "cancelling"]      # our resting bid, unwatched in the sleep
    pos = tx_ex.pos_units("BTC")
    clock.advance(40 * 3600)                                                 # ctl.mono IS the clock: both jump
    txf.touch()
    hlf.touch()
    a = await ctl.safety_tick()
    assert ctl.pending_gap is None and not a                                  # reconciled in this very tick
    b = await ctl.tick()
    assert not b and ctl.fatal is None and not ctl._stop_req                  # no "safety loop silent 40 h" FATAL
    assert ctl.stalls == 1                                                    # both loops saw it: one stall
    st = kinds(ctl, "stall")
    assert len(st) == 1 and st[0]["seconds"] == pytest.approx(40 * 3600, rel=0.01)
    assert kinds(ctl, "stall_reconciled")
    assert not [o for o in tx_ex.live_orders() if o.status != "cancelling"]   # every resting order was cancelled
    assert tx_ex.pos_units("BTC") == pytest.approx(pos)                       # positions are kept
    assert ("warn", "stall") in [(lv, k) for lv, k, _ in sent["alerts"]]
    refresh_funding(ctl)
    await step(ctl, clock, txf, hlf, s=0.5, n=6)                              # and it carries on trading normally
    assert ctl.fatal is None and abs(net(ctl, "BTC")) < 1e-9


async def test_a_linux_style_suspend_where_only_the_wall_clock_jumps(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    mono = Clock(5000.0)
    ctl.mono = mono                                                           # CLOCK_MONOTONIC stops in suspend
    for det in ctl.sus.values():
        det.reset()
    await step(ctl, clock, txf, hlf, s=0.5, n=2)                              # (detectors start on the new clock)
    mono.advance(1.0)
    clock.advance(13 * 3600)                                                  # wall jumps 13 h, monotonic does not
    txf.touch()
    hlf.touch()
    await tick_all(ctl)
    assert ctl.fatal is None and ctl.stalls == 1
    assert kinds(ctl, "stall")[-1]["wall_s"] > 13 * 3600 - 5 and kinds(ctl, "stall")[-1]["mono_s"] < 5
    assert not [o for o in tx_ex.live_orders() if o.status != "cancelling"]


async def test_a_whole_process_stall_is_not_a_stuck_safety_loop(tmp_path, clock, sent):
    """The 9 Nov paper log: ~15 min frozen, the main loop's own detector shows it too: reset the guard, reconcile,
    alert, carry on: no FATAL restart (which reset the paper positions to flat)."""
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    clock.advance(882)
    txf.touch()
    hlf.touch()
    assert not await ctl.tick()                                               # the MAIN loop wakes first
    assert ctl.fatal is None and not ctl._stop_req and ctl.pending_gap is not None
    assert not await ctl.safety_tick()                                        # then the safety loop reconciles
    assert ctl.pending_gap is None and ctl.fatal is None
    assert "stall" in sent["keys"]()
    refresh_funding(ctl)
    await step(ctl, clock, txf, hlf, s=0.5, n=4)
    assert ctl.fatal is None and not ctl._stop_req


async def test_only_the_safety_loop_silent_while_main_runs_is_still_fatal(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    for _ in range(14):                                                       # 5 s main ticks: no gap of its own
        clock.advance(5)
        txf.touch()
        hlf.touch()
        if await ctl.tick() is True:
            break
    assert ctl.fatal and "safety loop silent" in ctl.fatal and ctl._stop_req and ctl.stalls == 0
    assert "fatal" in sent["keys"]()


async def test_a_stall_with_a_naked_leg_hedges_it_after_the_reconcile(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    await open_btc(ctl, clock, txf, hlf)                                      # filled on TxFlow, NOT yet hedged
    assert abs(net(ctl, "BTC")) > 0
    clock.advance(3600)
    txf.touch()
    hlf.touch()
    refresh_funding(ctl)
    await tick_all(ctl)
    assert ("crit", "stall:naked") in [(lv, k) for lv, k, _ in sent["alerts"]]
    await step(ctl, clock, txf, hlf, s=0.5, n=4)
    assert abs(net(ctl, "BTC")) < 1e-9 and ctl.fatal is None


def test_the_funding_ema_does_not_jump_across_a_gap(clock):
    fb = FundingBook(12.0, clock, 3.0)
    for _ in range(30):
        clock.advance(60)
        fb.update(TX, "BTC", -0.001)
        fb.update(HEDGE, "BTC", 0.001)
    before = fb.carry("BTC")
    assert before == pytest.approx(0.002, rel=1e-6)
    clock.advance(40 * 3600)                                                  # one poll lands after the sleep
    fb.update(TX, "BTC", 0.03)
    fb.update(HEDGE, "BTC", -0.03)
    assert fb.carry("BTC") == pytest.approx(before) and fb.carry_exit("BTC") == pytest.approx(before)
    clock.advance(60)                                                         # normal polling resumes from there
    fb.update(TX, "BTC", 0.03)
    fb.update(HEDGE, "BTC", -0.03)
    assert before - 0.001 < fb.carry("BTC") < before                          # (a minute of weight, not 96%)


async def test_a_long_stall_reseeds_the_carry_ema_a_short_one_does_not(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    calls = []

    async def reseed(gap_s):
        calls.append(gap_s)

    ctl.on_gap_reseed = reseed
    clock.advance(2000)                                                       # 33 min: under reseed_after_h
    txf.touch()
    hlf.touch()
    await tick_all(ctl)
    assert calls == [] and ctl.stalls == 1
    clock.advance(5 * 3600)
    txf.touch()
    hlf.touch()
    await tick_all(ctl)
    assert len(calls) == 1 and calls[0] >= 5 * 3600 - 1 and kinds(ctl, "funding-gap")


# ---------------------------------------------------------------- task 2: single-leg collateral alert

def price_linked(ctl, leg, base, short):
    """A liquidation distance that follows the TxFlow price: a long leg loses distance on a drop, a short on a rally."""
    p0 = ctl.tx.mid("BTC")
    return lambda s: base + (-1.0 if short else 1.0) * (ctl.tx.mid("BTC") / p0 - 1.0) * 100.0


def move_prices(txf, hlf, f):
    from dn_fixtures import HL_PX, TX_PX
    for s in ("BTC",):
        txf.set(s, TX_PX[s][0] * f, TX_PX[s][1] * f)
        hlf.set(s, HL_PX[s][0] * f, HL_PX[s][1] * f)


@pytest.mark.parametrize("rally,leg,sym_key", [(True, HEDGE, "collateral:hedge:BTC"), (False, TX, "collateral:txflow:BTC")])
async def test_one_leg_near_liquidation_alerts_on_its_own_in_either_price_direction(tmp_path, clock, sent, rally,
                                                                                     leg, sym_key):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    tx_ex.liq_distance_pct = price_linked(ctl, TX, 10.0, short=False)         # TxFlow leg is long
    hl_ex.liq_distance_pct = price_linked(ctl, HEDGE, 10.0, short=True)       # hedge leg is short
    ctl._leg_collateral_guard(clock.t)
    assert sent["alerts"] == []                                               # 10% away: nothing yet
    move_prices(txf, hlf, 1.07 if rally else 0.93)                            # 3% from liquidation on one leg only
    clock.advance(1.0)
    ctl._leg_collateral_guard(clock.t)
    crit = [(lv, k, t) for lv, k, t in sent["alerts"] if k.startswith("collateral:")]
    assert [(lv, k) for lv, k, _ in crit] == [("crit", sym_key)]
    text = crit[0][2]
    assert "INTO" in text and "$" in text and ("rally" if rally else "drop") in text
    assert ctl.leg_collateral[leg]["usd"] >= 5.0
    clock.advance(1.0)
    ctl._leg_collateral_guard(clock.t)
    assert len([1 for _, k, _ in sent["alerts"] if k == sym_key]) == 1       # not repeated within alert_every_min


async def test_one_leg_with_thin_free_margin_alerts_without_the_other_leg_being_rich(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    gross = ctl.tx.gross(ctl.markets)
    real = tx_ex.equity
    tx_ex.equity = lambda: gross / ctl.lev[TX] * 1.04                         # free margin ~4% < 10%: TxFlow leg only
    ctl._leg_collateral_guard(clock.t)
    assert [(lv, k) for lv, k, _ in sent["alerts"]] == [("crit", "collateral:txflow:BTC")]
    assert "free margin" in sent["alerts"][0][2]
    tx_ex.equity = real                                                       # topped up: the alert clears
    ctl._leg_collateral_guard(clock.t + 1)
    assert TX not in ctl.leg_collateral and kinds(ctl, "collateral_leg_ok")


# ---------------------------------------------------------------- task 3: alerts + heartbeat wiring

async def test_heartbeat_goes_out_once_per_main_iteration_and_reports_health(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    for _ in range(3):
        await step(ctl, clock, txf, hlf)
    assert sent["beats"] == [True, True, True]
    ctl.pair_risk.paused = "killed from console"
    await step(ctl, clock, txf, hlf)
    assert sent["beats"][-1] is False
    ctl.pair_risk.paused = None
    hlf.connected = False
    await step(ctl, clock, txf, hlf, n=2)
    assert sent["beats"][-1] is False                                         # a venue down is not "ok"


async def test_a_broken_alerts_module_never_stops_the_bot(tmp_path, clock, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("network")
    monkeypatch.setattr(alerts, "alert", boom)
    monkeypatch.setattr(alerts, "heartbeat", boom)
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    ctl._alert("crit", "x", "y")
    await step(ctl, clock, txf, hlf, n=2)


async def test_pair_loss_stop_alerts(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    ctl.pair_risk.start_equity += 100.0
    ctl.pair_risk.day.save(ctl.pair_risk.utc_day(), ctl.pair_risk.start_equity)
    for _ in range(80):
        await step(ctl, clock, txf, hlf, s=0.5)
    assert ctl.pair_risk.loss_halt and "halt:pair-loss" in sent["keys"]()


async def test_forced_flatten_and_naked_exposure_alert(tmp_path, clock, sent):
    cfg = make_cfg(tmp_path)
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg)
    await open_btc(ctl, clock, txf, hlf)
    ctl.hedge_at["BTC"] = clock.t
    ctl._hedge = lambda sym, now: _noop()                                     # the hedge never goes out
    for _ in range(60):
        await step(ctl, clock, txf, hlf, s=0.5)
        if ctl.ledger.forced_flattens:
            break
    assert ctl.ledger.forced_flattens == 1
    keys = sent["keys"]()
    assert "naked:BTC" in keys and "flatten:BTC" in keys


async def _noop():
    return None


async def test_a_venue_down_over_five_minutes_alerts(tmp_path, clock, sent):
    cfg = make_cfg(tmp_path, outage={"flatten_after_min": 0.0})
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg)
    await step(ctl, clock, txf, hlf)
    hlf.connected = False
    for _ in range(18):
        clock.advance(20.0)
        txf.touch()
        refresh_funding(ctl)
        await tick_all(ctl)
    assert "venue-down:hedge" in sent["keys"]()
    assert dict((k, lv) for lv, k, _ in sent["alerts"])["venue-down:hedge"] == "crit"


async def test_stop_file_alerts_and_cancels(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    (tmp_path / "STOP").write_text("")
    await step(ctl, clock, txf, hlf, n=2)
    assert "stop" in sent["keys"]()
    assert not [o for o in tx_ex.live_orders() if o.status != "cancelling"]
    assert tx_ex.pos_units("BTC") > 0                                         # STOP keeps positions


# ---------------------------------------------------------------- task 4: FLATTEN, flatten_on_exit

def marker(tmp_path, ctl):
    return tmp_path / "logs" / f"flattened-{dncfg.channel('paper', ctl.cfg)}.json"


async def test_flatten_with_open_hedged_legs_ends_flat_on_both_and_writes_the_marker(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    (tmp_path / "FLATTEN").write_text("")
    for _ in range(40):
        await step(ctl, clock, txf, hlf, s=0.5)
        if ctl.flatten_done:
            break
    assert ctl.flatten_done and ctl._stop_req
    assert tx_ex.pos_units("BTC") == pytest.approx(0.0) and hl_ex.pos_units("BTC") == pytest.approx(0.0)
    m = json.loads(marker(tmp_path, ctl).read_text())
    assert m["ok"] is True and m["positions"] == {} and abs(m["t"] - __import__("time").time()) < 60
    assert "flatten" in sent["keys"]() and "flatten:done" in sent["keys"]()
    assert not ctl.tx.exchange.live_orders() or all(o.status == "cancelling" for o in ctl.tx.exchange.live_orders())


async def test_flatten_never_leaves_one_leg_naked_while_a_venue_is_down(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    pos = tx_ex.pos_units("BTC")
    hlf.connected = False
    (tmp_path / "FLATTEN").write_text("")
    for _ in range(30):
        clock.advance(20.0)
        txf.touch()
        refresh_funding(ctl)
        await tick_all(ctl)
    assert not ctl.flatten_done and not marker(tmp_path, ctl).exists()
    assert tx_ex.pos_units("BTC") == pytest.approx(pos)                       # the reachable leg is NOT closed alone
    assert "flatten:incomplete" in sent["keys"]()                             # it keeps alerting, never exits
    hlf.connected = True                                                      # the venue returns: both legs close
    for _ in range(40):
        await step(ctl, clock, txf, hlf, s=0.5)
        if ctl.flatten_done:
            break
    assert ctl.flatten_done and tx_ex.pos_units("BTC") == pytest.approx(0.0)


async def test_flatten_file_present_at_start_goes_straight_to_flatten_only(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    (tmp_path / "FLATTEN").write_text("")
    await step(ctl, clock, txf, hlf, n=3)
    assert not [o for o in tx_ex.live_orders() if o.tag == "entry"]           # no entries, ever
    assert ctl.flatten_done                                                   # nothing open: flat at once
    assert json.loads(marker(tmp_path, ctl).read_text())["ok"] is True


async def test_flatten_beats_stop(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    (tmp_path / "STOP").write_text("")
    (tmp_path / "FLATTEN").write_text("")
    for _ in range(40):
        await step(ctl, clock, txf, hlf, s=0.5)
        if ctl.flatten_done:
            break
    assert ctl.flatten_done and tx_ex.pos_units("BTC") == pytest.approx(0.0)
    assert hl_ex.pos_units("BTC") == pytest.approx(0.0)
    assert "stop" not in sent["keys"]()                                       # STOP never ran


async def test_flatten_file_removed_before_flat_pauses_and_keeps_positions(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    hlf.connected = False
    (tmp_path / "FLATTEN").write_text("")
    for _ in range(3):
        clock.advance(10.0)
        txf.touch()
        await tick_all(ctl)
    (tmp_path / "FLATTEN").unlink()
    clock.advance(1.0)
    txf.touch()
    await tick_all(ctl)
    assert not ctl.flatten_done and "FLATTEN file was removed" in ctl.pair_risk.paused


@pytest.mark.parametrize("flatten_on_exit", [True, False])
async def test_flatten_on_exit_closes_both_legs_only_when_configured(tmp_path, clock, sent, flatten_on_exit):
    cfg = make_cfg(tmp_path)
    cfg["dn"]["exit"]["flatten_on_exit"] = flatten_on_exit
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg)
    await open_btc(ctl, clock, txf, hlf)
    await step(ctl, clock, txf, hlf, s=0.5, n=4)
    assert tx_ex.pos_units("BTC") > 0
    ctl.request_stop()

    async def pause():                                                        # what dn_app.shutdown does on a clean exit
        clock.advance(0.5)
        txf.touch()
        hlf.touch()
    if cfg["dn"]["exit"]["flatten_on_exit"]:
        assert await ctl.flatten_now("flatten_on_exit", 60.0, pause=pause)
    await ctl.cancel_all("shutdown")
    if flatten_on_exit:
        assert tx_ex.pos_units("BTC") == pytest.approx(0.0) and hl_ex.pos_units("BTC") == pytest.approx(0.0)
    else:
        assert tx_ex.pos_units("BTC") > 0 and abs(net(ctl, "BTC")) < 1e-9     # hedged pair stays, as before


async def test_dn_app_shutdown_flattens_only_on_a_clean_exit(tmp_path, clock, sent):
    """dn_app.shutdown: flatten_on_exit applies to a clean exit, never to a crash / FATAL restart."""
    from lbot.dn_app import DnApp
    results = {}
    for name, fatal in (("clean", None), ("crash", "safety loop silent 99 s")):
        cfg = make_cfg(tmp_path / name)
        (tmp_path / name).mkdir(exist_ok=True)
        cfg["dn"]["exit"]["flatten_on_exit"] = True
        c = Clock()
        ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path / name, c, cfg)
        await open_btc(ctl, c, txf, hlf)
        await step(ctl, c, txf, hlf, s=0.5, n=4)
        app = DnApp.__new__(DnApp)
        app.cfg, app.ctl, app.tasks, app.extra_stoppers, app.exit_code = cfg, ctl, [], [], 0
        app.journal = ctl.journal
        app.tx_feed = app.hl_feed = None
        ctl.fatal = fatal
        called = []
        real = ctl.flatten_now

        async def spy(why, timeout_s=90.0, pause=None, _real=real, _c=c, _txf=txf, _hlf=hlf):
            called.append(why)

            async def p():
                _c.advance(0.5)
                _txf.touch()
                _hlf.touch()
            return await _real(why, timeout_s, pause=p)
        ctl.flatten_now = spy
        import lbot.strategies.dn_report as rep
        rep.write_summary = lambda app: None
        await app.shutdown()
        results[name] = (called, tx_ex.pos_units("BTC"))
    assert results["clean"][0] == ["flatten_on_exit"] and results["clean"][1] == pytest.approx(0.0)
    assert results["crash"][0] == [] and results["crash"][1] > 0
    assert sent["flushed"] == 2                                               # alerts.flush at every shutdown


async def test_a_restarted_bot_adopts_a_hedged_position_and_does_not_flatten(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    ctl.save_state()
    ctl2 = PairController(ctl.cfg, "paper", ctl.tx, ctl.hl, ctl.journal, ctl.pair_risk, ctl.fb, clock=clock,
                          state_path=ctl.state_path)
    ctl2.mono = clock
    ctl2.sync_plans_to_positions()
    assert ctl2.plans["BTC"].dir == 1 and not ctl2.flatten_active()
    for _ in range(6):
        clock.advance(0.5)
        txf.touch()
        hlf.touch()
        await ctl2.safety_tick()
        await ctl2.tick()
    assert tx_ex.pos_units("BTC") > 0 and not ctl2.flatten_done


# ---------------------------------------------------------------- task 7: hard ceilings, cost floor

def over(tmp_path, **kw):
    cfg = make_cfg(tmp_path, profile="default")
    cfg["dn"]["costs_bps"].update({"legging": 3.2, "hedge_taker_share": 0.8})
    for k, v in kw.items():
        cfg.update({k: v}) if k in ("capital_usd",) else None
    return cfg


@pytest.mark.parametrize("mut,frag", [
    (lambda c: c.update(capital_usd=1001.0), "txflow collateral"),
    (lambda c: c["dn"].update(hedge_capital_usd=1500.0), "hedge collateral"),
    (lambda c: c["dn"].update(notional_usd=None, leverage={"txflow": 5.0, "hedge": 5.0}, hedge_capital_usd=1000.0)
     or c.update(capital_usd=1000.0), "notional per leg"),
    (lambda c: c["risk"].update(daily_loss_usd=51.0), "pair loss stop"),
    (lambda c: c["dn"].update(leverage={"txflow": 11.0, "hedge": 5.0}), "txflow leverage 11x"),
    (lambda c: c["dn"].update(leverage={"txflow": 5.0, "hedge": 12.0}), "hedge leverage 12x"),
])
def test_hard_ceilings_refuse_testnet_and_live_but_not_paper(tmp_path, mut, frag):
    cfg = over(tmp_path)
    mut(cfg)
    bad = dncfg.check_hard_ceilings(cfg, "paper")                             # paper: a warning list only
    assert any(frag in b for b in bad)
    for mode in ("testnet", "live"):
        with pytest.raises(EnvError, match="hard ceilings"):
            dncfg.check_hard_ceilings(cfg, mode)


def test_a_config_inside_every_ceiling_passes(tmp_path):
    cfg = over(tmp_path)
    cfg.update(capital_usd=1000.0)
    cfg["dn"].update(hedge_capital_usd=1000.0, notional_usd=2500.0, leverage={"txflow": 10.0, "hedge": 10.0})
    cfg["risk"]["daily_loss_usd"] = 50.0
    assert dncfg.check_hard_ceilings(cfg, "live") == []


def test_the_cost_model_below_the_calibrated_floor_warns_in_paper_and_refuses_testnet_live(tmp_path):
    cfg = make_cfg(tmp_path, profile="default")                               # the old 2.65 bps model
    w = dncfg.check_cost_floor(cfg, "paper")
    assert w and "below the calibrated floor" in w
    for mode in ("testnet", "live"):
        with pytest.raises(EnvError, match="calibrated floor"):
            dncfg.check_cost_floor(cfg, mode)
    cfg["dn"]["costs_bps"].update({"legging": 3.2, "hedge_taker_share": 0.8})
    assert dncfg.check_cost_floor(cfg, "live") is None


def test_the_shipped_example_configs_carry_the_calibrated_cost_model():
    import yaml
    from lbot import config as core
    for name in ("config.dn.example.yaml", "config.dn-paper.example.yaml"):
        cfg = dncfg.load_dn_config(Path(__file__).resolve().parent.parent / name, root=Path("."))
        assert dncfg.check_cost_floor(cfg, "live") is None, name


def test_lbot_dn_check_reports_ceilings_and_cost_floor(capsys):
    from lbot import dn
    root = Path(__file__).resolve().parent.parent
    assert dn.main(["--config", str(root / "config.dn-paper.example.yaml"), "check"]) == 0
    out = capsys.readouterr().out
    assert "hard ceilings" in out and "cost model" in out


async def test_a_stall_calls_resync_on_an_adapter_that_has_one(tmp_path, clock, sent):
    """Integration of the lanes (9 Nov): the dYdX and Lighter adapters expose resync() as their post-stall read
    (dYdX: sequence + block height + full indexer read; Lighter: REST wins the position at once). The pair's
    stall handler must prefer it over a plain reconcile() for any leg without after_stall()."""
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    calls = []

    async def resync():
        calls.append("resync")

    async def reconcile(*a, **k):
        calls.append("reconcile")

    if hasattr(hl_ex, "after_stall"):
        pytest.skip("hedge adapter in the fixture has after_stall")
    hl_ex.resync = resync
    hl_ex.reconcile = reconcile
    clock.advance(600)
    txf.touch()
    hlf.touch()
    await ctl.safety_tick()
    assert calls == ["resync"]
