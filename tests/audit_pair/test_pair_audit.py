"""Independent audit of the pair bot (lbot.dn) at 3114a6f: each test is a reproduction that FAILS on that commit for the
reason in its docstring. Fixtures come from tests/dn_fixtures.py and tests/test_dn_mainnet_ready.py."""
import asyncio

import pytest

from lbot.strategies import dn_config as dncfg
from lbot.strategies.delta_neutral import HEDGE, TX, FundingBook
from dn_fixtures import Clock, build_pair, make_cfg, step, tick_all, HL_PX, TX_PX
from test_dn_mainnet_ready import clock, hedged_pair, sent  # noqa: F401  (fixtures)
from test_dn_pair import net, open_btc, refresh_funding


# ---------------------------------------------------------------- 1. stall handling

async def test_stuck_safety_loop_during_a_pending_stall_is_still_fatal(tmp_path, clock, sent):
    """The main loop returns on `pending_gap` BEFORE its safety-loop lag check (delta_neutral._tick), so a safety loop
    that hangs inside the stall reconcile (here: an un-timed `send` in the no-after_stall branch of _after_gap) is
    never declared dead: no FATAL, no restart, no hedges, no STOP handling, heartbeat keeps saying ok."""
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    clock.advance(900)
    txf.touch()
    hlf.touch()
    assert not await ctl.tick()                       # the main loop wakes first and records the stall
    assert ctl.pending_gap is not None
    hang = asyncio.Event()

    async def hung_send(*a, **k):
        await hang.wait()

    ctl.send = hung_send                              # a venue call with no timeout of its own
    task = asyncio.ensure_future(ctl.safety_tick())
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()                            # the safety loop is stuck
    try:
        for _ in range(30):                           # 150 s of main-loop ticks, 5 s apart (no gap of its own)
            clock.advance(5)
            txf.touch()
            hlf.touch()
            if await ctl.tick() is True:
                break
        assert ctl.fatal and "safety loop silent" in ctl.fatal, "safety loop silent for 150 s and nothing stopped the bot"
    finally:
        hang.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("gap_h", [1.9])
def test_a_single_funding_poll_after_a_sub_two_hour_gap_moves_the_exit_ema_materially(clock, gap_h):
    """FundingBook.GAP_S = 7200 s: a sample 1.9 h after the previous one is still applied across the whole gap with
    weight 1-exp(-1.9/3) = 47% on the fast (exit) EMA (measured: 23% of the way to the new rate)."""
    fb = FundingBook(12.0, clock, 3.0)
    for _ in range(30):
        clock.advance(60)
        fb.update(TX, "BTC", -0.001)
        fb.update(HEDGE, "BTC", 0.001)
    before = fb.carry_exit("BTC")
    clock.advance(gap_h * 3600)
    fb.update(TX, "BTC", 0.03)
    fb.update(HEDGE, "BTC", -0.03)
    moved = abs(fb.carry_exit("BTC") - before) / abs(-0.062 - before)
    assert moved < 0.05, f"one poll moved the exit EMA {moved:.0%} of the way across a {gap_h} h gap"


async def test_a_failed_stall_reconcile_does_not_let_the_pair_trade_on_stale_state(tmp_path, clock, sent):
    """_after_gap gives up after recon_timeout_s and 'carries on with the last known state': for an adapter whose
    healthy() does not notice (every adapter but TxFlow's), the pair resumes planning and placing entries although
    positions, orders and equity were never re-read after the freeze."""
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    await step(ctl, clock, txf, hlf, s=0.5, n=2)

    async def down(*a, **k):
        raise ConnectionError("REST down")

    tx_ex.reconcile = down
    hl_ex.reconcile = down
    clock.advance(900)
    txf.touch()
    hlf.touch()
    refresh_funding(ctl)
    await ctl.safety_tick()
    assert ctl.pending_gap is not None                # retrying
    clock.advance(61)                                 # past dn.stall.recon_timeout_s
    txf.touch()
    hlf.touch()
    refresh_funding(ctl)
    await ctl.safety_tick()
    for _ in range(4):
        clock.advance(1.0)
        txf.touch()
        hlf.touch()
        refresh_funding(ctl)
        await tick_all(ctl)
    assert ctl.pending_gap is not None or not [o for o in tx_ex.live_orders() if o.tag == "entry"], \
        "reconcile never succeeded, yet entries were placed on the unverified state"


# ---------------------------------------------------------------- 2. single-leg collateral

async def test_a_leg_with_zero_equity_and_a_position_raises_a_collateral_alert(tmp_path, clock, sent):
    """free_pct() is None for equity <= 0, and _leg_collateral_guard treats None as 'no data' (and clears any active
    alert): the one state where the leg is already wiped out is the one state that is silent."""
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    tx_ex.equity = lambda: 0.0
    ctl._leg_collateral_guard(clock.t)
    assert any(k.startswith("collateral:") for _, k, _ in sent["alerts"])


async def test_collateral_alerts_still_work_with_the_stop_file_present(tmp_path, clock, sent):
    """STOP keeps the positions open; _tick returns before _guards while STOP exists, so liquidation / collateral
    alerts (and deleverage) are off for as long as the file is there."""
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    tx_ex.liq_distance_pct = lambda s: 0.4          # 0.4% from liquidation on the TxFlow leg
    (tmp_path / "STOP").write_text("")
    for _ in range(4):
        await step(ctl, clock, txf, hlf, s=1.0)
    assert any(k.startswith("collateral:") for _, k, _ in sent["alerts"]), sent["keys"]()


async def test_control_collateral_alert_fires_without_the_stop_file(tmp_path, clock, sent):
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    tx_ex.liq_distance_pct = lambda s: 0.4
    for _ in range(4):
        await step(ctl, clock, txf, hlf, s=1.0)
    assert any(k.startswith("collateral:") for _, k, _ in sent["alerts"])


# ---------------------------------------------------------------- 3. FLATTEN

async def test_flatten_does_not_declare_flat_when_a_books_are_empty(tmp_path, clock, sent):
    """_is_flat() prices a position with `leg.mid(s) or 0.0`; after a feed reconnect the books are reset (mid None), so
    every open position is 'dust'. FLATTEN then writes the marker, exits 0 and the bot stops with BOTH legs open."""
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    await ctl.cancel_all("t")
    for _ in range(3):
        clock.advance(0.5)
        tx_ex.advance(clock.t)
        hl_ex.advance(clock.t)
    assert not tx_ex.live_orders() and not hl_ex.live_orders()
    for f in (txf, hlf):                              # both market-data sockets reconnected: books reset
        for b in f.books.values():
            b.reset()
    assert tx_ex.pos_units("BTC") > 0 and hl_ex.pos_units("BTC") < 0
    (tmp_path / "FLATTEN").write_text("")
    clock.advance(1.0)
    await ctl.safety_tick()
    assert not ctl.flatten_done, "FLATTEN reported flat with open positions on both venues"
    assert tx_ex.pos_units("BTC") > 0


async def test_flatten_sizes_each_leg_by_its_own_position_so_a_partial_txflow_fill_leaves_it_naked(tmp_path, clock, sent):
    """_flatten_step sends reduce-only IOCs for the FULL position of each leg independently. TxFlow's book is thin, its
    IOC fills 25%, Lighter's fills 100%: the pair is left net long on TxFlow, naked, and the hedge cannot re-open."""
    ctl, txf, hlf, tx_ex, hl_ex = await hedged_pair(tmp_path, clock)
    pos = tx_ex.pos_units("BTC")
    txf.set("BTC", TX_PX["BTC"][0], TX_PX["BTC"][1], size=pos / 4)
    (tmp_path / "FLATTEN").write_text("")
    worst = 0.0
    for _ in range(5):
        clock.advance(0.5)
        txf.set("BTC", TX_PX["BTC"][0], TX_PX["BTC"][1], size=pos / 4)
        hlf.touch()
        await ctl.safety_tick()
        worst = max(worst, ctl.naked_usd("BTC"))
    assert worst <= ctl.tol("BTC"), f"FLATTEN left ${worst:.0f} naked on one leg"


# ---------------------------------------------------------------- 4. hard ceilings

def _live_ok_cfg(tmp_path):
    cfg = make_cfg(tmp_path, profile="default")
    cfg["dn"]["costs_bps"].update({"legging": 3.2, "hedge_taker_share": 0.8})
    cfg.update(capital_usd=1000.0)
    cfg["dn"].update(hedge_capital_usd=1000.0, notional_usd=2500.0, leverage={"txflow": 10.0, "hedge": 10.0})
    cfg["risk"]["daily_loss_usd"] = 50.0
    return cfg


def test_the_10x_leverage_ceiling_is_not_exceeded_by_hedge_headroom(tmp_path):
    """check_hard_ceilings compares dn.leverage only; leg_risk_params / exchange_leverage multiply it by
    dn.hedge.leverage_headroom (default 1.25, up to 1.5): 10x passes the ceiling, the venue is set to 13x and the hedge
    leg's risk cap is 12.5x."""
    cfg = _live_ok_cfg(tmp_path)
    assert dncfg.check_hard_ceilings(cfg, "live") == []
    assert dncfg.exchange_leverage(cfg, "hedge") <= 10
    assert dncfg.exchange_leverage(cfg, "txflow") <= 10
    assert dncfg.leg_risk_params(cfg, "hedge")["leverage_cap"] <= 10.0 + 1e-9


def test_exchange_leverage_key_bypasses_the_leverage_ceiling(tmp_path):
    """dn.exchange_leverage (1..50) is the leverage SET ON THE VENUE and is not covered by any hard ceiling."""
    cfg = _live_ok_cfg(tmp_path)
    cfg["dn"]["exchange_leverage"] = 40
    with pytest.raises(Exception, match="hard ceilings"):
        dncfg.check_hard_ceilings(cfg, "live")
