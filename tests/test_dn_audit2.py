"""Regression tests for the second independent audit (21c15e1): one test per finding fixed."""
import asyncio
import json

import pytest

from lbot.orders import LiveOrder, Place
from lbot.strategies.delta_neutral import HEDGE, TX, PairController
from dn_fixtures import Clock, build_pair, make_cfg, sell_through, step, tick_all
from test_dn_hyperliquid import Script, hedge, make_ex
from test_dn_pair import open_btc


@pytest.fixture
def clock():
    return Clock()


def ghost_unsettled(hl_ex):
    hl_ex.unsettled = lambda sym: sym == "BTC"              # a hedge whose outcome the venue never confirmed


# ---------------------------------------------------------------- N1 (HIGH): the legging guard is never switched off

async def test_n1_unsettled_hedge_does_not_stop_the_flatten_after_stale_s(tmp_path, clock):
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    await open_btc(ctl, clock, txf, hlf)
    ghost_unsettled(hl_ex)
    ctl.hedge_at["BTC"] = clock.t
    for _ in range(int(ctl.d["hedge"]["stale_s"] / 0.5) + 6):
        await step(ctl, clock, txf, hlf)
        if ctl.ledger.forced_flattens:
            break
    assert ctl.ledger.forced_flattens == 1
    await step(ctl, clock, txf, hlf, s=0.5, n=2)
    assert tx_ex.pos_units("BTC") == pytest.approx(0.0)


async def test_n1_a_price_run_flattens_even_with_a_fresh_hedge_in_flight(tmp_path, clock):
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    await open_btc(ctl, clock, txf, hlf)
    ghost_unsettled(hl_ex)
    await step(ctl, clock, txf, hlf)                          # the naked timer starts
    ctl.hedge_at["BTC"] = clock.t                             # a hedge was just sent
    txf.set("BTC", 79700.0, 79700.1)                          # 37 bps against the long
    await step(ctl, clock, txf, hlf)
    assert ctl.ledger.forced_flattens == 1


async def test_n1_adapter_settles_when_order_status_keeps_failing(clock, tmp_path):
    ex, sc, _ = await make_ex(clock, tmp_path)
    sc.raise_on_order = asyncio.TimeoutError()
    await ex.submit([hedge(clock)])

    async def failing(path, body):
        if body.get("type") == "orderStatus":
            raise ConnectionError("down")
        return await Script.__call__(sc, path, body)
    ex._poster = failing
    clock.advance(20)
    await ex._reconcile()
    assert ex.order(7) is None and not ex._unknown


# ---------------------------------------------------------------- N2, N3: one unwind at a time, no hedge meanwhile

async def test_n2_no_hedge_while_a_txflow_unwind_is_in_flight(tmp_path, clock):
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    await open_btc(ctl, clock, txf, hlf)
    ctl._unwind_busy.add((TX, "BTC"))
    n = hl_ex.submitted
    await ctl._hedge("BTC", clock.t)
    assert hl_ex.submitted == n


async def test_n3_two_unwinds_of_one_market_send_one_order(tmp_path, clock):
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    await open_btc(ctl, clock, txf, hlf)
    await ctl._cancel_work("test")
    clock.advance(0.5)
    tx_ex.advance(clock.t)
    orig = tx_ex.submit
    sent = []

    async def slow(ops):
        sent.extend(ops)
        await asyncio.sleep(0.05)
        return await orig(ops)
    tx_ex.submit = slow
    u = tx_ex.pos_units("BTC")
    await asyncio.gather(ctl._unwind(ctl.tx, "BTC", u), ctl._unwind(ctl.tx, "BTC", u))
    assert len([a for a in sent if isinstance(a.op, Place)]) == 1


# ---------------------------------------------------------------- N4, N11: Hyperliquid adoption races

async def test_n4_a_fill_during_the_read_is_not_overwritten(clock, tmp_path):
    ex, sc, _ = await make_ex(clock, tmp_path)
    sc.state = {"assetPositions": [], "marginSummary": {"accountValue": "1000"}, "time": int(clock.t * 1000)}
    orig = sc.__call__

    async def fill_during_read(path, body):
        if body.get("type") == "clearinghouseState":
            clock.advance(0.2)
            ex.handle_ws({"channel": "userFills", "data": {"fills": [
                {"coin": "BTC", "px": "80080", "sz": "0.005", "side": "A", "oid": 900, "tid": 91, "fee": "0.1",
                 "time": int(clock.t * 1000) + 1000}]}})
        return await orig(path, body)
    ex._poster = fill_during_read
    await ex._reconcile()
    assert ex.pos_units("BTC") == pytest.approx(-0.005)


async def test_n11_a_late_stream_fill_after_a_response_only_adoption_is_not_booked_twice(clock, tmp_path):
    ex, sc, _ = await make_ex(clock, tmp_path)
    fills = []
    ex.on_fill = fills.append
    sc.order_resp = {"status": "ok", "response": {"data": {"statuses": [
        {"filled": {"totalSz": "0.005", "avgPx": "80080", "oid": 601}}]}}}
    await ex.submit([hedge(clock)])
    clock.advance(4)
    sc.state = {"assetPositions": [{"position": {"coin": "BTC", "szi": "-0.005"}}],
                "marginSummary": {"accountValue": "999"}, "time": int(clock.t * 1000)}
    await ex._reconcile()
    assert len(fills) == 1
    ex.handle_ws({"channel": "userFills", "data": {"fills": [
        {"coin": "BTC", "px": "80080", "sz": "0.005", "side": "A", "oid": 601, "tid": 78, "fee": "0.18",
         "time": int(clock.t * 1000) - 2000}]}})
    assert len(fills) == 1 and ex.pos_units("BTC") == pytest.approx(-0.005)


# ---------------------------------------------------------------- N6: the main loop watches the safety loop

async def test_n6_a_silent_safety_loop_stops_new_orders_then_stops_the_bot(tmp_path, clock):
    ctl, txf, hlf, tx_ex, _ = build_pair(tmp_path, clock)
    await step(ctl, clock, txf, hlf)
    n = tx_ex.submitted
    clock.advance(5)
    txf.touch()
    hlf.touch()
    await ctl.tick()                                          # safety loop last ran 5 s ago
    assert tx_ex.submitted == n
    for _ in range(13):                                       # the MAIN loop keeps running (5 s ticks, no gap of
        clock.advance(5)                                      # its own); only the safety loop is silent
        txf.touch()
        hlf.touch()
        if await ctl.tick() is True:
            break
    assert ctl.fatal and ctl._stop_req


# ---------------------------------------------------------------- N8: tuner samples are attributed correctly

async def test_n8_samples_carry_the_arm_the_order_was_priced_with(tmp_path, clock):
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    await step(ctl, clock, txf, hlf)
    ctl.d["entry"]["offset_ticks"] = 2                        # the tuner moved after the order was placed
    clock.advance(0.4)
    tx_ex.advance(clock.t)
    sell_through(txf, "BTC", 79999.0)
    await step(ctl, clock, txf, hlf, s=0.1)
    await step(ctl, clock, txf, hlf, s=0.4)
    assert ctl.tuner.samples[-1].arm == -1


# ---------------------------------------------------------------- N9, N14: ledger, cooldown and outage start persist

async def test_n9_n14_ledger_cooldown_and_outage_start_survive_a_restart(tmp_path, clock):
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    await open_btc(ctl, clock, txf, hlf)
    await step(ctl, clock, txf, hlf, s=0.5, n=2)
    ctl.cooldown_until = clock.t + 200
    ctl.hl.down_since = clock.t - 600
    ctl.save_state()
    vol = ctl.ledger.tx_volume
    assert vol > 0
    ctl2 = PairController(ctl.cfg, "paper", ctl.tx, ctl.hl, ctl.journal, ctl.pair_risk, ctl.fb, clock=clock,
                          state_path=ctl.state_path)
    assert ctl2.ledger.tx_volume == pytest.approx(vol) and ctl2.cooldown_until == pytest.approx(clock.t + 200)
    ctl2.hl.down_since = None
    hlf.connected = False
    ctl2._update_health(clock.t)
    assert ctl2.hl.down_since == pytest.approx(clock.t - 600)


# ---------------------------------------------------------------- N10: shutdown keeps hedging until clean

async def test_n10_drain_hedges_a_fill_that_lands_while_stopping(tmp_path, clock):
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    await step(ctl, clock, txf, hlf)
    clock.advance(0.4)
    tx_ex.advance(clock.t)
    ctl.request_stop()
    sell_through(txf, "BTC", 79999.0)                         # a fill arrives while the cancels travel
    assert tx_ex.pos_units("BTC") > 0

    async def advance_clock():
        for _ in range(20):
            await asyncio.sleep(0.05)
            clock.advance(0.2)
            txf.touch()
            hlf.touch()
    await asyncio.gather(ctl.drain(2.0), advance_clock())
    assert abs(tx_ex.pos_units("BTC") + hl_ex.pos_units("BTC")) * 80000 < 15


# ---------------------------------------------------------------- N12: selftest is reachable

def test_n12_selftest_command_exists_and_refuses_real_venues(tmp_path, capsys):
    from lbot import dn
    cfg_path = tmp_path / "c.yaml"
    cfg_path.write_text("mode: paper\n")
    assert dn.main(["--config", str(cfg_path), "selftest"]) == 2
    assert "refuses real-money venues" in capsys.readouterr().out


# ---------------------------------------------------------------- send lock: one place per market and leg at a time

async def test_places_on_one_market_are_serialised(tmp_path, clock):
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    order = []
    orig = tx_ex.submit

    async def slow(ops):
        order.append(("in", ops[0].op.cid))
        await asyncio.sleep(0.05)
        order.append(("out", ops[0].op.cid))
        return await orig(ops)
    tx_ex.submit = slow
    ctl.tx.risk.approve = lambda op, batch=None: __import__("lbot.orders", fromlist=["_mint"])._mint(op, "t", clock())
    a = Place("BTC", False, 79990.0, 0.001, 1, tag="entry")
    b = Place("BTC", True, 80010.0, 0.001, 2, tag="entry")
    await asyncio.gather(ctl.send(ctl.tx, [a]), ctl.send(ctl.tx, [b]))
    assert order == [("in", 1), ("out", 1), ("in", 2), ("out", 2)]
