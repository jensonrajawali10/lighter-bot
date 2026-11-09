"""TxFlow adapter, mainnet-readiness lane: idempotent submits, a clean start, a stall cancels everything, a REST resync
after an account-stream drop. Same fake venue as test_txflow_exchange."""
import asyncio

import pytest

from lbot.orders import _mint, Place
from lbot.txflow_signer import SignError
from test_txflow_exchange import FakeTx, ex, make, place, txfeed, upd  # noqa: F401  (fixtures)


def row(oid, cloid=None, px="79990.0", side="B"):
    r = {"asset": 1, "oid": oid, "side": side, "limitPx": px, "sz": "0.001", "origSz": "0.001"}
    if cloid:
        r["cloid"] = cloid
    return r


def count_places(venue):
    return sum(1 for b in venue.sent if b["action"]["type"] == "order")


# ------------------------------------------------------------------ (a) idempotent submits
@pytest.mark.parametrize("failure", [asyncio.TimeoutError(), (502, {"status": "err"})])
async def test_a_retried_submit_after_a_timeout_or_5xx_cannot_double_place(ex, clock, failure):
    ex.venue.script = [failure]
    rep = await ex.submit([place(7)])
    assert rep.results[0].detail == "unknown-outcome" and count_places(ex.venue) == 1
    rep = await ex.submit([place(7)])                                         # the same client id again
    assert not rep.results[0].ok and rep.results[0].detail == "duplicate-cid"
    rep = await ex.submit([place(8, price=79980.0)])                          # a NEW id while the first is unknown
    assert not rep.results[0].ok and rep.results[0].detail == "unsettled"
    assert count_places(ex.venue) == 1                                        # nothing else went to the venue
    rep = await ex.submit([_mint(Place("BTC", True, 80100.0, 0.001, 9, "ioc", True))])
    assert rep.results[0].ok and count_places(ex.venue) == 2                  # a reduce-only exit still goes


async def test_reconcile_settles_an_unknown_place_that_did_rest(ex, clock):
    ex.venue.script = [asyncio.TimeoutError()]
    await ex.submit([place(7)])
    assert ex.unsettled("BTC") and ex._reconcile_soon
    ex.venue.open_orders = [row(901, cloid="lb7")]                            # it was placed after all
    clock.advance(6)
    await ex.reconcile()
    assert ex.order(7).status == "open" and ex.order(7).exch_id == 901 and not ex.unsettled("BTC")
    rep = await ex.submit([place(8, price=79980.0)])
    assert rep.results[0].ok                                                  # settled: new orders go again
    assert count_places(ex.venue) == 2 and len([o for o in ex.live_orders("BTC")]) == 2


async def test_reconcile_settles_an_unknown_place_that_did_not_rest(ex, clock):
    ex.venue.script = [(502, {"status": "err"})]
    await ex.submit([place(7)])
    clock.advance(31)
    await ex.reconcile()
    await ex.reconcile()                                                      # two empty answers: the order is not there
    assert ex.order(7) is None and not ex.unsettled("BTC")
    assert (await ex.submit([place(8, price=79980.0)])).results[0].ok


async def test_a_lost_response_order_that_we_do_not_track_is_cancelled_not_doubled(ex, clock):
    """The venue holds an order of ours we have no record of (e.g. the process died mid-send): reconcile cancels it."""
    ex.venue.open_orders = [row(555, cloid="lb99")]
    await ex.reconcile()
    assert ex.order(99) is not None and ex.order(99).status == "cancelling"
    assert ex.venue.sent[-1]["action"] == {"type": "cancel", "cancels": [{"a": 1, "o": 555}]}


# ------------------------------------------------------------------ (b) a clean start
async def test_start_cancels_every_resting_order_and_adopts_the_positions(ex):
    ex.venue.state = {"marginSummary": {"accountValue": "480.0"},
                      "assetPositions": [{"position": {"asset": 1, "coin": "BTC-USDC", "szi": "0.5",
                                                        "liquidationPx": "40000.0", "leverage": {"value": 2}}}]}
    ex.venue.open_orders = [row(1, cloid="lb17"), row(2), row(3, side="A", px="81000.0"),
                            {"asset": 77, "oid": 5, "side": "B", "limitPx": "1.0", "sz": "1", "origSz": "1"}]
    await ex.start(background=False)
    assert ex.pos_units("BTC") == pytest.approx(0.5) and ex.rest_equity == pytest.approx(480.0)
    left = [o["oid"] for o in ex.venue.open_orders]
    assert left == [5]                                                        # ours gone; another market untouched
    assert not [o for o in ex.live_orders() if o.status != "cancelling"] or all(
        o.status == "cancelling" for o in ex.live_orders())


async def test_start_refuses_to_run_with_an_order_it_cannot_cancel(ex):
    ex.venue.honor_cancels = False
    ex.venue.open_orders = [row(1, cloid="lb17")]
    with pytest.raises(SignError, match="could not be cancelled at start"):
        await ex.start(background=False)


# ------------------------------------------------------------------ (c) a stall cancels everything
async def test_after_a_stall_every_resting_order_is_cancelled_and_state_is_re_read(ex, clock):
    await ex.submit([place(7), place(8, True, 80010.0)])
    ex.handle_account_msg(upd(7, 11, "Open"))
    ex.handle_account_msg(upd(8, 12, "Open", side="A", px="80010.0"))
    ex.venue.open_orders = [row(11, cloid="lb7"), row(12, cloid="lb8", px="80010.0", side="A"), row(13)]   # +1 orphan
    ex.venue.state = {"marginSummary": {"accountValue": "505.0"},
                      "assetPositions": [{"position": {"asset": 1, "coin": "BTC-USDC", "szi": "0.002"}}]}
    t = int(clock.t * 1000)
    ex.venue.fills = [{"tid": 70, "instrumentId": 1, "side": "B", "px": "79990.0", "sz": "0.002", "time": t - 3_600_000,
                       "fee": "0.01", "tradeSide": "Maker", "oid": 11}]
    ex._t0_ms = t - 10 * 3_600_000
    fills = []
    ex.on_fill = fills.append
    clock.advance(3 * 3600)
    await ex.after_stall(3 * 3600)
    assert ex.venue.open_orders == []                                         # the venue holds nothing of ours
    assert ex.rest_equity == pytest.approx(505.0) and ex.pos_units("BTC") == pytest.approx(0.002)
    assert len(fills) == 1                                                    # the fill missed in the gap is recovered
    assert ex._gap_since is not None                                          # the gap stays open until REST has read twice


async def test_the_pair_bot_calls_after_stall_on_the_txflow_adapter(tmp_path):
    """PairController._after_gap uses the adapter's own after_stall (sweep what the VENUE lists), not just local state."""
    from dn_fixtures import Clock, build_pair, step, tick_all
    from test_dn_pair import open_btc
    clock = Clock()
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock)
    seen = []

    async def after_stall(gap_s):
        seen.append(gap_s)
    tx_ex.after_stall = after_stall
    await open_btc(ctl, clock, txf, hlf)
    clock.advance(7200)
    txf.touch()
    hlf.touch()
    await tick_all(ctl)
    assert len(seen) == 1 and seen[0] >= 7200 - 1


# ------------------------------------------------------------------ (d) REST resync before placing after a stream drop
async def test_after_an_account_stream_drop_the_adapter_is_unhealthy_until_a_rest_read(ex, clock):
    await ex.start(background=False)
    ex._ws_connected = True
    ex._rest_at = clock.t
    assert ex.healthy()
    ex._ws_connected = False                                                  # the stream drops ...
    ex._gap_since = clock.t - 5
    assert not ex.healthy()
    ex._ws_connected = True                                                   # ... and reconnects: not yet healthy
    ex._reconnected_at, ex._gap_refills, ex._gap_first_done = clock.t, 0, False
    ex._rest_at = clock.t
    assert not ex.healthy()                                                   # nothing may be placed before the resync
    await ex.reconcile()
    assert ex.healthy()
