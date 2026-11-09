"""Regression tests for the TxFlow adapter audit (docs/audit-txflow.md, F1-F17 and INFO items)."""
import copy
import logging

import pytest

from lbot import config as cfgmod
from lbot.config import SecretFilter, TxFlowCreds
from lbot.exchange import Exchange, SubmitReport
from lbot.orders import Approved, Cancel, Modify, Place, _mint
from lbot.txflow_exchange import cid_of
from lbot.txflow_marketdata import TxRest
from lbot.txflow_signer import AgentSigner, SignError
from conftest import build_engine, set_book
from test_txflow_exchange import ACCT, ENV, KEY, ok_resp, place, upd


@pytest.fixture
def ex(txfeed, cfg, clock, tmp_path):
    from test_txflow_exchange import make
    return make(txfeed, cfg, clock, tmp_path)


from test_txflow_exchange import txfeed  # noqa: E402,F401  (fixture)


def rate(after=0.05):
    e = TxRest.RateLimited("429")
    e.retry_after = after
    return e


# ------------------------------------------------------------------ F1: a 429 is a per-second bucket
@pytest.mark.asyncio
async def test_cancel_meeting_a_429_is_retried_inside_the_adapter(ex):
    await ex.submit([place(7)])
    ex.venue.script = [rate(), ok_resp("CancelOrder")]
    rep = await ex.submit([_mint(Cancel("BTC", 7))])
    assert rep.results[0].ok and not rep.rate_limited
    assert [b["action"]["type"] for b in ex.venue.sent[-2:]] == ["cancelByCloid", "cancelByCloid"]
    assert ex.venue.sent[-1]["nonce"] > ex.venue.sent[-2]["nonce"]           # re-signed with a fresh nonce


@pytest.mark.asyncio
async def test_place_429_reports_the_venues_retry_after(ex):
    ex.venue.script = [rate(1.0)]
    rep = await ex.submit([place(7)])
    assert rep.rate_limited and rep.retry_after == 1.0 and ex.order(7) is None


@pytest.mark.asyncio
async def test_engine_backs_off_for_retry_after_not_60_s(cfg, feed, clock):
    eng = build_engine(cfg, feed, clock)

    async def submit(ops):
        return SubmitReport(results=[], rate_limited=True, retry_after=1.0)
    eng.ex.submit = submit
    await eng.dispatch([Cancel("BTC", 1)], urgent=True, now=clock.t)
    assert eng.limiter.blocked_until - eng.limiter.clock() <= 1.0 + 1e-6      # Lighter keeps its 60 s default


# ------------------------------------------------------------------ F2: modify total does not trust origSz
@pytest.mark.asyncio
async def test_shrink_then_reprice_never_grows_the_order(ex, clock):
    await ex.submit([place(7, size=0.010)])
    ex.handle_account_msg(upd(7, 555, "Open", sz="0.010", orig="0.010"))
    clock.advance(0.1)
    await ex.submit([_mint(Modify("BTC", 7, 79990.0, 0.004))])
    ex.handle_account_msg(upd(7, 555, "Open", sz="0.004", orig="0.010"))     # venue keeps the placement origSz
    clock.advance(0.1)
    await ex.submit([_mint(Modify("BTC", 7, 79985.0, 0.004))])
    assert ex.venue.sent[-1]["action"]["order"]["s"] == "0.00400"


# ------------------------------------------------------------------ F3: never amend into the touch
@pytest.mark.asyncio
async def test_modify_into_the_touch_goes_out_as_a_cancel(ex):
    await ex.submit([place(7)])
    ex.handle_account_msg(upd(7, 555, "Open"))
    rep = await ex.submit([_mint(Modify("BTC", 7, 80000.9, 0.001))])         # best ask 80001.0
    assert rep.results[0].ok
    assert ex.venue.sent[-1]["action"] == {"type": "cancel", "cancels": [{"a": 1, "o": 555}]}
    assert ex.order(7).status == "cancelling"


# ------------------------------------------------------------------ F4: accepted modify counts both prices
@pytest.mark.asyncio
async def test_accepted_modify_keeps_the_old_price_until_the_venue_shows_the_new(ex, clock):
    await ex.submit([place(7, size=0.004)])
    ex.handle_account_msg(upd(7, 555, "Open", sz="0.004", orig="0.004"))
    await ex.submit([_mint(Modify("BTC", 7, 79900.0, 0.001))])
    assert ex.order(7).alt == (79990.0, 0.004)
    ex.handle_account_msg(upd(7, 555, "Open", sz="0.004", px="79990.0", orig="0.004"))   # stale update
    assert ex.order(7).alt == (79990.0, 0.004) and ex.order(7).price == 79900.0
    ex.handle_account_msg(upd(7, 555, "Open", sz="0.001", px="79900.0", orig="0.001"))
    assert ex.order(7).alt is None and ex.order(7).size == 0.001


# ------------------------------------------------------------------ F5: a refused batch falls back per order
@pytest.mark.asyncio
async def test_refused_cancel_batch_falls_back_to_one_by_one(ex):
    await ex.submit([place(7), place(8, True, 80010.0)])
    ex.venue.script = [(200, {"status": "err", "code": 1, "message": "Order not found"}),
                       ok_resp("CancelOrder"), ok_resp("CancelOrder")]
    rep = await ex.submit([_mint(Cancel("BTC", 7)), _mint(Cancel("BTC", 8))])
    sent = [b["action"]["cancels"] for b in ex.venue.sent[-3:]]
    assert len(sent[0]) == 2 and sent[1] == [{"asset": 1, "cloid": "lb7"}] and sent[2] == [{"asset": 1, "cloid": "lb8"}]
    assert all(r.ok for r in rep.results)


# ------------------------------------------------------------------ F6: the venue is swept at stop
@pytest.mark.asyncio
async def test_stop_sweeps_orders_only_the_venue_knows(ex):
    await ex.start(background=False)
    ex.venue.open_orders = [{"asset": 0, "oid": 77, "side": "B", "limitPx": "2390.0", "sz": "0.01",   # ETH
                             "origSz": "0.01", "cloid": "lb99"}]
    await ex.stop()
    assert ex.venue.sent[-1]["action"] == {"type": "cancel", "cancels": [{"a": 0, "o": 77}]}
    assert ex.venue.sent[-1]["confirm"] == "executed"


# ------------------------------------------------------------------ F7: stale or unusable equity
def test_unusable_account_value_does_not_refresh_equity(ex, clock):
    ex._ingest_state({"marginSummary": {"accountValue": "500.0"}, "assetPositions": []}, first=True)
    ex._ws_connected = True
    assert ex.healthy()
    clock.advance(100)
    ex._ingest_state({"marginSummary": {"accountValue": ""}, "assetPositions": []})
    clock.advance(30)
    assert not ex.healthy()                                                  # quotes pulled, no blind trading
    ex._ingest_state({"marginSummary": {"accountValue": "480.0"}, "assetPositions": []})
    assert ex.healthy() and ex.equity() == 480.0


# ------------------------------------------------------------------ F8: refill pages through userFills
@pytest.mark.asyncio
async def test_refill_pages_until_has_more_is_false(ex, clock):
    calls = []
    orig = ex.venue.info

    async def info(body):
        if body["type"] == "userFills":
            calls.append(body["offset"])
            t = int(clock.t * 1000)
            row = {"tid": 100 + body["offset"], "instrumentId": 1, "side": "B", "px": "80000.0", "sz": "0.001",
                   "time": t, "fee": "0.01", "tradeSide": "Maker"}
            return {"data": [row], "hasMore": body["offset"] == 0}
        return await orig(body)
    ex.venue.info = info
    fills = []
    ex.on_fill = fills.append
    await ex._refill_fills(clock.t - 5)
    assert calls == [0, 2000] and len(fills) == 2


# ------------------------------------------------------------------ F10: clock skew and venue time
@pytest.mark.asyncio
async def test_start_refuses_a_skewed_clock_and_uses_venue_time(ex, clock):
    ex.venue.state["time"] = int((clock.t + 30) * 1000)
    with pytest.raises(SignError, match="clock"):
        await ex.start(background=False)
    ex.venue.state["time"] = int((clock.t + 5) * 1000)
    await ex.start(background=False)
    assert ex._t0_ms == int((clock.t + 5) * 1000)


@pytest.mark.asyncio
async def test_start_refuses_hedge_mode(ex):
    ex.venue.state["assetPositions"] = [{"type": "hedge", "position": {"asset": "1", "szi": "0"}}]
    with pytest.raises(SignError, match="one-way"):
        await ex.start(background=False)


# ------------------------------------------------------------------ F11: a fill restarts the mismatch window
def test_fill_during_a_mismatch_restarts_the_window(ex, clock):
    other = "0x" + "22" * 20
    st = {"marginSummary": {"accountValue": "500"}, "assetPositions": [
        {"position": {"asset": "1", "szi": "0.001"}}]}
    ex._ingest_state(st)                                  # venue already has a fill we have not seen yet
    clock.advance(2.0)
    ex.handle_account_msg({"channel": "trades", "data": [{"instrumentId": 1, "side": "A", "px": "80000.0",
                           "sz": "0.001", "time": int(clock.t * 1000), "tid": 9, "users": [other, ACCT]}]})
    assert ex.pos_units("BTC") == pytest.approx(0.001)
    clock.advance(2.0)
    ex._ingest_state(st)
    assert ex.pos_units("BTC") == pytest.approx(0.001)    # no double count


# ------------------------------------------------------------------ F12: an empty answer is not proof
@pytest.mark.asyncio
async def test_null_open_orders_is_an_error_not_an_empty_book(ex, clock):
    await ex.submit([place(7)])
    ex.handle_account_msg(upd(7, 555, "Open"))
    clock.advance(30)
    orig = ex.venue.info

    async def info(body):
        return None if body["type"] == "frontendOpenOrders" else await orig(body)
    ex.venue.info = info
    with pytest.raises(TxRest.Error):
        await ex.reconcile()
    assert ex.order(7) is not None


# ------------------------------------------------------------------ F13: cloids and trigger orders
def test_only_canonical_cloids_are_ours():
    assert cid_of("lb7") == 7 and cid_of("lb007") is None and cid_of("lb0") is None and cid_of("by-hand") is None


def test_trigger_orders_are_not_registered(ex):
    assert ex._register_venue_order({"asset": 1, "oid": 5, "side": "A", "limitPx": "0", "sz": "0.001",
                                     "isTrigger": True}) is None
    assert ex.order(-5) is None


# ------------------------------------------------------------------ F15: malformed pushes and names
def test_malformed_push_does_not_raise_and_names_resolve(ex, clock):
    ex.handle_account_msg({"channel": "clearinghouseState", "data": {"user": ACCT, "marginSummary": {},
                           "assetPositions": [{"position": {"asset": "x", "coin": "BTC-USDC", "szi": "0",
                                                            "leverage": {"value": "2.0"}}}]}})
    fills = []
    ex.on_fill = fills.append
    ex.handle_account_msg({"channel": "trades", "data": [{"instrumentId": None, "coin": "BTC-USDC", "side": "B",
                           "px": "80000.0", "sz": "0.001", "time": int(clock.t * 1000), "tid": 3,
                           "users": ["0x" + "22" * 20, ACCT]}]})
    assert len(fills) == 1 and fills[0].symbol == "BTC"


# ------------------------------------------------------------------ F17 and INFO: secrets, forged approvals
def test_upper_case_key_is_redacted_and_key_object_repr_hidden(caplog):
    k = "C0FFEE" * 10 + "ABCD"
    SecretFilter.register(k.lower())
    assert "<redacted>" in cfgmod.scrub(f"key {k}") and k not in cfgmod.scrub(f"key {k}")
    s = AgentSigner(KEY, ENV.eip712_name, ENV.chain_id)
    assert KEY not in repr(s._key) and KEY.upper() not in repr(s._key)


def test_forged_approved_is_refused():
    fake = Approved.__new__(Approved)
    object.__setattr__(fake, "op", Place("BTC", False, 1.0, 1.0, 1))
    object.__setattr__(fake, "reason", "")
    object.__setattr__(fake, "t", None)
    with pytest.raises(TypeError):
        Exchange.require_approved([fake])
    Exchange.require_approved([_mint(Cancel("BTC", 1))])


@pytest.mark.asyncio
async def test_txflow_selftest_refuses_real_money_and_lighter_envs(cfg):
    from lbot.txflow_selftest import run_txflow_selftest
    for env in ("txflow", "testnet"):
        cfg["env"] = env
        assert await run_txflow_selftest(cfg, factory=lambda c: None) == 2


@pytest.mark.asyncio
async def test_unsettled_while_an_outcome_is_unknown_until_reconcile(ex, clock):
    import asyncio
    assert not ex.unsettled("BTC")
    ex.venue.script = [asyncio.TimeoutError()]
    await ex.submit([place(7)])
    assert ex.unsettled("BTC") and not ex.unsettled("ETH")
    await ex.reconcile()
    assert not ex.unsettled("BTC")


# ------------------------------------------------------------------ re-verification findings (N1-N11)
@pytest.mark.asyncio
async def test_n1_alt_is_set_before_the_send_and_an_early_update_clears_it(ex):
    await ex.submit([place(7, size=0.004)])
    ex.handle_account_msg(upd(7, 555, "Open", sz="0.004", orig="0.004"))
    orig_post = ex.venue.post

    async def post(path, body, raw=False):          # the venue's confirmation lands before our HTTP answer
        assert ex.order(7).alt == (79990.0, 0.004)
        ex.handle_account_msg(upd(7, 555, "Open", sz="0.001", px="79900.0", orig="0.001"))
        return await orig_post(path, body, raw)
    ex.venue.post = post
    await ex.submit([_mint(Modify("BTC", 7, 79900.0, 0.001))])
    assert ex.order(7).alt is None


def test_n1_caps_count_the_larger_version_not_both(ex, clock):
    from lbot.orders import LiveOrder
    lo = LiveOrder(7, "BTC", False, 79900.0, 0.001, 0.001, clock.t, clock.t, "open", exch_id=5)
    lo.alt = (79990.0, 0.002)                        # old version, still possibly on the venue
    ex.orders[7] = lo
    assert ex.risk.worst_abs_usd("BTC") == pytest.approx(79990.0 * 0.002)    # not 79.9 + 159.98


@pytest.mark.asyncio
async def test_n11_a_modify_while_one_is_unconfirmed_goes_out_as_a_cancel(ex):
    await ex.submit([place(7)])
    ex.handle_account_msg(upd(7, 555, "Open"))
    await ex.submit([_mint(Modify("BTC", 7, 79980.0, 0.001))])
    assert ex.order(7).alt is not None
    await ex.submit([_mint(Modify("BTC", 7, 79970.0, 0.001))])
    assert ex.venue.sent[-1]["action"] == {"type": "cancel", "cancels": [{"a": 1, "o": 555}]}


@pytest.mark.asyncio
async def test_n2_sweep_repeats_until_the_venue_is_clean_and_reports_leftovers(ex, caplog):
    await ex.start(background=False)
    ex.venue.honor_cancels = False
    ex.venue.open_orders = [{"asset": 1, "oid": 77, "side": "B", "limitPx": "79000.0", "sz": "0.001",
                             "origSz": "0.001"}]
    reads = []
    orig = ex.venue.info

    async def info(body):
        if body["type"] == "frontendOpenOrders":
            reads.append(1)
            if len(reads) >= 3:
                ex.venue.open_orders = []            # the venue applied the cancel on the second try
        return await orig(body)
    ex.venue.info = info
    assert await ex.sweep(deadline_s=10.0) == 0 and len(reads) == 3
    ex.venue.open_orders = [{"asset": 1, "oid": 78, "side": "B", "limitPx": "79000.0", "sz": "0.001",
                             "origSz": "0.001"}]
    ex.venue.info = orig
    with caplog.at_level(logging.ERROR):
        assert await ex.sweep(deadline_s=0.5) == 1
    assert "still resting" in caplog.text


@pytest.mark.asyncio
async def test_n3_not_found_counts_a_miss_and_asks_for_a_reconcile(ex, clock):
    await ex.submit([place(7)])
    ex.handle_account_msg(upd(7, 555, "Open"))
    clock.advance(20)
    ex.venue.script = [(200, {"status": "err", "code": 1, "message": "Order not found"})]
    await ex.submit([_mint(Cancel("BTC", 7))])
    assert ex._reconcile_soon and ex._miss[7] == 1
    await ex.reconcile()                              # one more miss: gone
    assert ex.order(7) is None


@pytest.mark.asyncio
async def test_n4_rate_limited_cancels_do_not_use_up_the_back_off(ex, clock):
    await ex.submit([place(7)])
    await ex.submit([_mint(Cancel("BTC", 7))])
    for _ in range(3):
        clock.advance(5.0)
        stuck = ex.stuck_cancels(clock.t)
        assert stuck
        ex.venue.script = [rate(), rate(), rate(), rate()]
        await ex.submit(stuck)
    assert getattr(ex.order(7), "_cancel_tries") == 0


def test_n5_retry_after_is_capped():
    import inspect
    from lbot import txflow_marketdata
    assert "min(ra, 5.0)" in inspect.getsource(txflow_marketdata.TxRest.post)


def test_n7_a_persistent_mismatch_is_adopted_within_60_s_despite_steady_fills(ex, clock):
    other = "0x" + "22" * 20
    st = {"marginSummary": {"accountValue": "500"}, "assetPositions": [{"position": {"asset": "1", "szi": "0.010"}}]}
    tid = 100
    for _ in range(24):                               # a fill every 2.5 s for 60 s, the venue disagrees every time
        ex._ingest_state(st)
        clock.advance(2.5)
        tid += 1
        ex.handle_account_msg({"channel": "trades", "data": [{"instrumentId": 1, "side": "A", "px": "80000.0",
                               "sz": "0.0001", "time": int(clock.t * 1000), "tid": tid, "users": [other, ACCT]}]})
    ex._ingest_state(st)
    assert ex.pos_units("BTC") == pytest.approx(0.010)


def test_orphans_are_never_treated_as_quotes(ex):
    c = ex._register_venue_order({"asset": 1, "oid": 9, "side": "A", "limitPx": "81000.0", "sz": "0.001",
                                  "origSz": "0.001"})
    assert ex.order(c).tag == "orphan"


# ------------------------------------------------------------------ requests from the pair bot's audit
def _tr(tid, side, users, px, clock, sz="0.001"):
    return {"channel": "trades", "data": [{"instrumentId": 1, "side": side, "px": px, "sz": sz,
            "time": int(clock.t * 1000), "tid": tid, "users": users}]}


@pytest.mark.asyncio
async def test_fills_carry_our_client_order_id(ex, clock):
    other = "0x" + "22" * 20
    await ex.submit([place(7), place(8, True, 80010.0)])
    ex.handle_account_msg(upd(8, 88, "Open", side="A", px="80010.0"))
    fills = []
    ex.on_fill = fills.append
    ex.handle_account_msg(upd(8, 88, "Filled", side="A", px="80010.0", sz="0"))   # Filled beats the trade
    ex.handle_account_msg(_tr(1, "B", [other, ACCT], "80010.0", clock))            # buyer lifted our ask
    ex.handle_account_msg(_tr(2, "A", [other, ACCT], "79990.0", clock))            # seller hit our bid
    ex.handle_account_msg(_tr(3, "A", [other, ACCT], "79000.0", clock))            # no order of ours there
    assert [f.cid for f in fills] == [8, 7, 0]
    await ex.submit([place(9, True, 79900.0, tif="ioc", ro=True)])
    ex.handle_account_msg(_tr(4, "A", [ACCT, other], "79950.0", clock))            # our IOC sell took a bid
    assert fills[-1].cid == 9 and not fills[-1].maker
    n = ex._ingest_fill_row({"tid": 5, "instrumentId": 1, "side": "B", "px": "79990.0", "sz": "0.001",
                             "time": int(clock.t * 1000), "fee": "0.01", "tradeSide": "Maker", "oid": 88})
    assert n == 1 and fills[-1].cid == 8                                           # by oid (userFills)


def test_no_websocket_goes_through_a_proxy():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent / "lbot"
    for p in root.glob("*.py"):
        src = p.read_text(encoding="utf-8")
        i = 0
        while (i := src.find("websockets.connect(", i)) >= 0:
            call = src[i:src.find(" as ws", i)]
            assert "proxy=None" in call, f"{p.name}: {call[:80]}"
            i += 1
