import json

import pytest

from lbot.config import Creds
from lbot.envs import ENVS
from lbot.lighter_exchange import LighterExchange
from lbot.marketdata import Rest
from lbot.orders import Cancel, CancelAll, Modify, Place, _mint
from lbot.ratelimit import SlidingWindow
from lbot.risk import RiskManager
from lbot import config as cfgmod
from lbot.signer_port import SendError, Signed
from conftest import BTC, ETH, SOL

SECRET = "deadbeef" * 10


class FakeSigner:
    def __init__(self):
        self.signed: list[tuple[str, dict]] = []
        self.batches: list[list[Signed]] = []
        self.script: list = []                     # per send: dict response | Exception
        self.closed = False

    def _s(self, kind, **kw):
        self.signed.append((kind, kw))
        return Signed(14, json.dumps({"kind": kind, **kw}), f"hash-{len(self.signed)}")

    def check_client(self): return None
    def create_order(self, **kw): return self._s("create", **kw)
    def modify_order(self, **kw): return self._s("modify", **kw)
    def cancel_order(self, **kw): return self._s("cancel", **kw)
    def cancel_all(self, **kw): return self._s("cancel_all", **kw)
    def update_leverage(self, **kw): return self._s("leverage", **kw)
    def auth_token(self, ttl_s): return "tok"

    async def send(self, signed):
        self.batches.append(list(signed))
        r = self.script.pop(0) if self.script else {"code": 200, "message": "ok", "tx_hash": ["h"] * len(signed),
                                                    "predicted_execution_time_ms": 100, "volume_quota_remaining": 5}
        if isinstance(r, Exception):
            raise r
        return r

    async def close(self): self.closed = True


class FakeRest:
    def __init__(self):
        self.nonce = 100
        self.calls = []

    async def get(self, path, params=None, headers=None):
        self.calls.append(path)
        if path == "/api/v1/nextNonce":
            return {"code": 200, "nonce": self.nonce}
        if path == "/api/v1/account":
            return {"accounts": [{"total_asset_value": "500.0", "collateral": "500.0", "l1_address": "0xabc",
                                  "positions": []}]}
        if path == "/api/v1/accountActiveOrders":
            return {"orders": []}
        raise AssertionError(path)


@pytest.fixture
def ex(feed, cfg, clock, tmp_path):
    specs = feed.specs
    rest = FakeRest()
    lim = SlidingWindow(60, clock=clock)
    e = LighterExchange(env=ENVS["testnet"], creds=Creds("testnet", 7, 5, SECRET), specs=specs, feed=feed,
                        rest=rest, limiter=lim, cfg=cfg, mode="testnet", signer=FakeSigner(), clock=clock)
    risk = RiskManager(cfgmod.risk_params(cfg), 500.0, specs, tmp_path, clock=clock)
    e.approver = risk.approve
    e.rest_fake = rest
    e.risk = risk
    return e


def A(op):
    return _mint(op)


def place(cid, sym="BTC", is_ask=False, price=79900.0, size=0.001):
    return A(Place(sym, is_ask, price, size, cid))


def test_only_for_testnet_or_live(feed, cfg):
    with pytest.raises(ValueError):
        LighterExchange(env=ENVS["rh"], creds=Creds("rh", 1, 5, SECRET), specs=feed.specs, feed=feed,
                        rest=FakeRest(), limiter=SlidingWindow(60), cfg=cfg, mode="paper")


@pytest.mark.asyncio
async def test_refuses_unapproved_ops(ex):
    with pytest.raises(TypeError):
        await ex.submit([Place("BTC", False, 79900.0, 0.001, 1)])


@pytest.mark.asyncio
async def test_batch_uses_consecutive_nonces_from_next_nonce(ex):
    rep = await ex.submit([place(1), place(2, is_ask=True, price=80100.0)])
    assert [r.ok for r in rep.results] == [True, True]
    nonces = [kw["nonce"] for _, kw in ex.signer.signed]
    assert nonces == [100, 101]
    assert ex._nonce == 102
    assert ex.rest_fake.calls.count("/api/v1/nextNonce") == 1
    await ex.submit([place(3, price=79890.0)])
    assert [kw["nonce"] for _, kw in ex.signer.signed][-1] == 102
    assert ex.rest_fake.calls.count("/api/v1/nextNonce") == 1        # not re-read while things go well
    assert set(ex.orders) == {1, 2, 3} and all(o.status == "pending" for o in ex.orders.values())


@pytest.mark.asyncio
async def test_create_order_is_post_only_with_expiry_and_integer_units(ex, clock):
    await ex.submit([place(1, size=0.00123, price=79900.1)])
    kind, kw = ex.signer.signed[0]
    assert kind == "create" and kw["post_only"] is True and kw["reduce_only"] is False
    assert kw["base_amount"] == 123 and kw["price"] == 799001 and kw["market_index"] == BTC.market_id
    assert kw["expiry_ms"] == int((clock.t + 900) * 1000)


@pytest.mark.asyncio
async def test_invalid_nonce_rereads_and_resigns_once(ex):
    ex.signer.script = [SendError(400, 21104, "invalid nonce"), None]
    ex.signer.script[1:] = []
    ex.rest_fake.nonce = 100
    ex._nonce, ex._nonce_dirty = 90, False                         # local counter has drifted
    rep = await ex.submit([place(1)])
    assert rep.results[0].ok
    kinds = [(k, kw["nonce"]) for k, kw in ex.signer.signed]
    assert kinds == [("create", 90), ("create", 100)]               # re-signed with the server's nonce
    assert ex._nonce == 101


@pytest.mark.asyncio
async def test_repeated_nonce_error_gives_up_and_restores_state(ex):
    ex.signer.script = [SendError(400, 21104, "invalid nonce"), SendError(400, 21104, "invalid nonce")]
    rep = await ex.submit([place(1)])
    assert not rep.results[0].ok
    assert ex.orders == {} and ex._nonce_dirty


@pytest.mark.asyncio
async def test_rate_limit_is_reported_and_state_restored(ex):
    ex.signer.script = [SendError(429, None, "Too Many Requests")]
    rep = await ex.submit([place(1), place(2, is_ask=True, price=80100.0)])
    assert rep.rate_limited and not any(r.ok for r in rep.results)
    assert ex.orders == {}
    assert ex._nonce == 100                                         # an API-server rejection consumes nothing
    ex.signer.script = [SendError(200, 23000, "Too Many Requests!")]
    rep = await ex.submit([place(3)])
    assert rep.rate_limited


@pytest.mark.asyncio
async def test_timeout_leaves_orders_pending_and_marks_nonce_dirty(ex):
    ex.signer.script = [ConnectionError("reset")]
    rep = await ex.submit([place(1)])
    assert rep.results[0].detail == "unknown-outcome"
    assert 1 in ex.orders and ex.orders[1].status == "pending"      # reconcile decides, we do not guess
    assert ex._nonce_dirty
    ex.rest_fake.nonce = 150
    await ex.submit([place(2, is_ask=True, price=80100.0)])
    assert ex.signer.signed[-1][1]["nonce"] == 150                  # re-read before signing again


@pytest.mark.asyncio
async def test_standard_limit_error_is_fatal(ex):
    ex.signer.script = [SendError(400, 52002, "You've reached the limit of Standard trading")]
    await ex.submit([place(1)])
    assert ex.fatal and "Standard" in ex.fatal
    assert not ex.healthy()


@pytest.mark.asyncio
async def test_non_200_code_is_a_failure(ex):
    ex.signer.script = [{"code": 21506, "message": "too many pending txs"}]
    rep = await ex.submit([place(1)])
    assert not rep.results[0].ok and ex.orders == {}


@pytest.mark.asyncio
async def test_cancel_all_is_one_native_transaction(ex):
    await ex.submit([place(1), place(2, is_ask=True, price=80100.0), place(3, sym="ETH", price=2399.0, size=0.04)])
    ex.signer.signed.clear()
    rep = await ex.submit([A(CancelAll(None))])
    assert rep.results[0].ok
    assert [(k, kw["market_index"]) for k, kw in ex.signer.signed] == [("cancel_all", None)]
    assert all(o.status == "cancelling" for o in ex.orders.values())
    ex.signer.signed.clear()
    await ex.submit([A(CancelAll("ETH"))])
    assert [(k, kw["market_index"]) for k, kw in ex.signer.signed] == [("cancel_all", ETH.market_id)]


@pytest.mark.asyncio
async def test_cancel_all_with_nothing_resting_sends_nothing(ex):
    rep = await ex.submit([A(CancelAll(None))])
    assert rep.results[0].detail == "nothing-to-cancel" and ex.signer.batches == []


@pytest.mark.asyncio
async def test_orders_still_alive_after_cancel_all_get_individual_cancels(ex, clock):
    await ex.submit([place(1), place(2, is_ask=True, price=80100.0)])
    await ex.submit([A(CancelAll(None))])
    clock.advance(1.0)
    assert ex.stuck_cancels(clock.t) == []                       # give the venue a moment first
    clock.advance(4.0)
    stuck = ex.stuck_cancels(clock.t)
    assert sorted(a.op.cid for a in stuck) == [1, 2]
    ex.signer.signed.clear()
    await ex.submit(stuck)
    assert sorted(kw["cid"] for k, kw in ex.signer.signed if k == "cancel") == [1, 2]
    clock.advance(1.0)
    assert ex.stuck_cancels(clock.t) == []                       # throttled: not re-sent every tick


@pytest.mark.asyncio
async def test_rejected_cancel_all_falls_back_to_per_order_cancels_at_once(ex, clock):
    """Audit 1 #2: a REJECTED native cancel-all must not put orders back to `open`; they stay `cancelling`
    with an expired timer so the very next tick sends per-order cancels."""
    await ex.submit([place(1), place(2, is_ask=True, price=80100.0)])
    ex.signer.script = [SendError(400, 21120, "invalid signature")]
    rep = await ex.submit([A(CancelAll(None))])
    assert not rep.results[0].ok
    assert all(o.status == "cancelling" for o in ex.orders.values())
    assert sorted(a.op.cid for a in ex.stuck_cancels(clock.t)) == [1, 2]


@pytest.mark.asyncio
async def test_cancel_or_modify_of_unknown_order_sends_nothing(ex):
    rep = await ex.submit([A(Cancel("BTC", 999)), A(Modify("BTC", 998, 79900.0, 0.001))])
    assert [r.detail for r in rep.results] == ["unknown-order", "unknown-order"]
    assert ex.signer.batches == []


@pytest.mark.asyncio
async def test_modify_sign_args(ex):
    await ex.submit([place(1)])
    await ex.submit([A(Modify("BTC", 1, 79950.5, 0.002))])
    kind, kw = ex.signer.signed[-1]
    assert kind == "modify" and kw["cid"] == 1 and kw["price"] == 799505 and kw["base_amount"] == 200
    assert ex.orders[1].price == 79950.5


@pytest.mark.asyncio
async def test_large_batches_are_split_at_12(ex):
    ops = [place(i, price=79000.0 + i, size=0.001) for i in range(1, 15)]
    await ex.submit(ops)
    assert [len(b) for b in ex.signer.batches] == [12, 2]
    assert [kw["nonce"] for _, kw in ex.signer.signed] == list(range(100, 114))


def test_ioc_unwind_is_signed_ioc_reduce_only(ex):
    import asyncio
    asyncio.run(ex.submit([A(Place("BTC", True, 79990.0, 0.001, 9, "ioc", True, "unwind"))]))
    kind, kw = ex.signer.signed[0]
    assert kw["post_only"] is False and kw["reduce_only"] is True and kw["is_ask"] is True


# ------------------------------------------------------------------ account feed
def acct_msg(first=False, trades=None, positions=None):
    return {"type": "subscribed/account_all" if first else "update/account_all", "account": 7,
            "positions": positions or {}, "trades": trades or {}}


def trade(tid, sold, maker_ask, price=80000.0, size=0.001, maker_fee=0, taker_fee=196, cid=11):
    return {"trade_id": tid, "market_id": BTC.market_id, "price": str(price), "size": str(size),
            "ask_account_id": 7 if sold else 99, "bid_account_id": 99 if sold else 7,
            "is_maker_ask": maker_ask, "maker_fee": maker_fee, "taker_fee": taker_fee,
            "ask_client_id": cid if sold else 5, "bid_client_id": 5 if sold else cid}


def test_fills_from_account_feed(ex):
    fills = []
    ex.on_fill = fills.append
    ex.handle_account_msg(acct_msg(first=True, trades={"1": [trade(1, True, True)]}))
    assert fills == []                                              # history on subscribe is not news
    assert ex._first_snapshot.is_set()
    ex.handle_account_msg(acct_msg(trades={"1": [trade(2, True, True, maker_fee=28)]}))   # we sold as maker
    ex.handle_account_msg(acct_msg(trades={"1": [trade(2, True, True)]}))                  # duplicate
    ex.handle_account_msg(acct_msg(trades={"1": trade(3, False, False, maker_fee=28)}))    # we bought as maker
    ex.handle_account_msg(acct_msg(trades={"1": [trade(4, False, True)]}))                 # we bought as TAKER
    assert [(f.is_ask, f.maker) for f in fills] == [(True, True), (False, True), (False, False)]
    assert fills[0].fee_usd == pytest.approx(80000 * 0.001 * 28e-6)
    assert fills[2].fee_usd == pytest.approx(80000 * 0.001 * 196e-6)
    assert ex.book.pos["BTC"].n_fills == 3


def test_trades_of_other_accounts_are_ignored(ex):
    fills = []
    ex.on_fill = fills.append
    t = trade(5, True, True)
    t["ask_account_id"], t["bid_account_id"] = 1, 2
    ex.handle_account_msg(acct_msg(trades={"1": [t]}))
    assert fills == []


def test_positions_and_liquidation_from_feed(ex, feed):
    ex.handle_account_msg(acct_msg(positions={"1": {"market_id": BTC.market_id, "position": "0.002", "sign": -1,
                                                    "liquidation_price": "90000.0"}}))
    assert ex.pos_units("BTC") == pytest.approx(-0.002)
    d = ex.liq_distance_pct("BTC")
    assert d == pytest.approx(abs(80000.5 - 90000.0) / 80000.5 * 100, rel=1e-3)
    assert ex.liq_distance_pct("ETH") is None


@pytest.mark.asyncio
async def test_order_status_updates(ex):
    await ex.submit([place(1), place(2, is_ask=True, price=80100.0)])
    ex.handle_account_msg({"type": "update/account_all_orders", "orders": {str(BTC.market_id): [
        {"market_index": BTC.market_id, "client_order_index": 1, "status": "open", "order_index": 555,
         "remaining_base_amount": "0.00040", "price": "79900.0"},
        {"market_index": BTC.market_id, "client_order_index": 2, "status": "canceled-post-only"}]}})
    assert ex.orders[1].status == "open" and ex.orders[1].exch_id == 555
    assert ex.orders[1].size == pytest.approx(0.0004)
    assert 2 not in ex.orders
    ex.handle_account_msg({"type": "update/account_all_orders", "orders": {str(BTC.market_id): [
        {"market_index": BTC.market_id, "client_order_index": 1, "status": "filled"}]}})
    assert ex.orders == {}


@pytest.mark.asyncio
async def test_cancelling_status_is_not_overwritten_by_open(ex):
    await ex.submit([place(1)])
    await ex.submit([A(Cancel("BTC", 1))])
    ex.handle_account_msg({"type": "update/account_all_orders", "orders": {"x": [
        {"market_index": BTC.market_id, "client_order_index": 1, "status": "open"}]}})
    assert ex.orders[1].status == "cancelling"


def test_equity_tracks_open_pnl_between_polls(ex, feed):
    ex._ingest_account({"total_asset_value": "500.0", "positions": [
        {"market_id": BTC.market_id, "position": "0.01", "sign": 1, "liquidation_price": "0"}]})
    assert ex.equity() == pytest.approx(500.0)
    feed.books["BTC"].snapshot({"bids": [{"price": "79000.0", "size": "1"}], "asks": [{"price": "79000.2", "size": "1"}],
                                "nonce": 2}, 1.0)
    assert ex.equity() == pytest.approx(500.0 + 0.01 * (79000.1 - 80000.5), abs=1e-6)


@pytest.mark.asyncio
async def test_reconcile_cancels_orphans_and_drops_ghosts(ex, clock):
    await ex.submit([place(1)])
    ex.orders[1].status = "open"
    ex.orders[1].modified = clock.t - 60

    async def rest_get(path, params=None, headers=None):
        if path == "/api/v1/accountActiveOrders":
            return {"orders": [{"market_index": BTC.market_id, "client_order_index": 10 ** 13 + 777, "is_ask": True,
                                "price": "80500.0", "remaining_base_amount": "0.001",
                                "initial_base_amount": "0.001"}]}
        return await FakeRest.get(ex.rest_fake, path, params, headers)
    ex.rest.get = rest_get
    ex.signer.signed.clear()
    await ex.reconcile()
    assert 1 not in ex.orders                                       # ghost: not on the exchange any more
    assert [kw["cid"] for k, kw in ex.signer.signed if k == "cancel"] == [10 ** 13 + 777]   # own-range orphan cancelled


@pytest.mark.asyncio
async def test_internal_cancels_require_the_risk_gate(ex, clock):
    await ex.submit([place(1)])
    await ex.submit([A(CancelAll(None))])
    ex.approver = None
    with pytest.raises(RuntimeError):
        ex.stuck_cancels(clock.t + 10)


@pytest.mark.asyncio
async def test_secret_never_appears_in_signer_calls_or_repr(ex):
    await ex.submit([place(1)])
    assert SECRET not in repr(ex.creds) and SECRET not in str(ex.creds)
    assert SECRET not in json.dumps(ex.signer.signed)



@pytest.mark.asyncio
async def test_any_unexpected_send_exception_is_an_unknown_outcome(ex):
    class ServerDisconnected(Exception):            # aiohttp's is not an OSError
        pass
    ex.signer.script = [ServerDisconnected("Server disconnected")]
    rep = await ex.submit([place(1)])
    assert rep.results[0].detail == "unknown-outcome"
    assert ex._nonce_dirty and ex.orders[1].status == "pending"


@pytest.mark.asyncio
async def test_rest_calls_are_counted_once(ex, feed, cfg, clock):
    class CountingRest(FakeRest):
        def __init__(self, limiter):
            super().__init__()
            self.limiter = limiter

        async def get(self, path, params=None, headers=None):
            self.limiter.try_acquire(1)
            return await FakeRest.get(self, path, params, headers)
    ex.rest = CountingRest(ex.limiter)
    used0 = ex.limiter.used()
    await ex.reconcile()                             # account + active orders = 2 requests
    assert ex.limiter.used() - used0 == 2
