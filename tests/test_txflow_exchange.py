"""TxFlowExchange against a fake TxFlow venue that checks every signature (no network, no real key)."""
import asyncio
import copy
import logging

import pytest
from eth_keys import keys

from lbot import config as cfgmod
from lbot.config import SecretFilter, TxFlowCreds
from lbot.envs import ENVS
from lbot.orders import Cancel, CancelAll, Modify, Place, _mint
from lbot.risk import RiskManager
from lbot.txflow_exchange import TxFlowExchange, cloid_of
from lbot.txflow_marketdata import TxFlowFeed, TxRest
from lbot.txflow_signer import AgentSigner, SignError, agent_signing_hash
from conftest import BTC, ETH, SOL, set_book

KEY = "ab" * 32                                       # the docs' throwaway test key, never a real one
ACCT = "0x" + "11" * 20
ENV = ENVS["txflow_testnet"]


def ok_resp(kind="PlaceOrder"):
    return 200, {"status": "ok", "code": 0, "data": {"type": kind, "data": {"statuses": ["success"]}}}


class FakeTx:
    """POST /info and /exchange. Every /exchange body must carry a valid agent signature."""

    def __init__(self, agent_addr):
        self.agent = agent_addr
        self.owner = ACCT
        self.sent: list[dict] = []
        self.script: list = []                        # per /exchange: (status, dict) | Exception
        self.state = {"marginSummary": {"accountValue": "500.0"}, "assetPositions": []}
        self.open_orders: list[dict] = []
        self.fills: list[dict] = []
        self.eligible = {"success": True, "data": {"eligible": True}}
        self.info_calls: list[str] = []
        self.honor_cancels = True                      # False: a venue that ignores cancels

    async def post(self, path, body, raw=False):
        if path == "/account-status":
            return self.eligible
        assert path == "/exchange"
        a, n, sig = body["action"], body["nonce"], body["signature"]
        h = agent_signing_hash(a, n, ENV.eip712_name, ENV.chain_id)
        s = keys.Signature(vrs=(sig["v"] - 27, int(sig["r"], 16), int(sig["s"], 16)))
        assert s.recover_public_key_from_msg_hash(h).to_checksum_address() == self.agent
        self.sent.append(body)
        r = self.script.pop(0) if self.script else ok_resp()
        if isinstance(r, Exception):
            raise r
        if a.get("type") == "cancel" and r[0] == 200 and self.honor_cancels:                 # an executed cancel takes the order off the book
            gone = {(c.get("a"), c.get("o")) for c in a.get("cancels") or []}
            self.open_orders = [o for o in self.open_orders if (o.get("asset"), o.get("oid")) not in gone]
        return r

    async def info(self, body):
        self.info_calls.append(body["type"])
        t = body["type"]
        if t == "agentOwner":
            return {"agent": body["agent"], "user": self.owner}
        if t == "clearinghouseState":
            return copy.deepcopy(self.state)
        if t == "frontendOpenOrders":
            return copy.deepcopy(self.open_orders)
        if t == "userFills":
            return {"data": copy.deepcopy(self.fills), "hasMore": False}
        raise AssertionError(t)

    async def close(self):
        pass


@pytest.fixture
def txfeed(clock):
    f = TxFlowFeed(ENV, {"BTC": BTC, "ETH": ETH, "SOL": SOL}, clock=clock)
    set_book(f, "BTC", [(80000.0, 1.0)], [(80001.0, 1.0)], clock.t)
    set_book(f, "ETH", [(2400.00, 20.0)], [(2400.10, 20.0)], clock.t)
    set_book(f, "SOL", [(100.000, 300.0)], [(100.010, 300.0)], clock.t)
    return f


def make(txfeed, cfg, clock, tmp_path, **kw):
    signer = AgentSigner(KEY, ENV.eip712_name, ENV.chain_id)
    venue = FakeTx(signer.address)
    e = TxFlowExchange(env=kw.get("env", ENV), creds=kw.get("creds", TxFlowCreds(ENV.name, ACCT, KEY)),
                       specs=txfeed.specs, feed=txfeed, cfg=cfg, mode=kw.get("mode", "testnet"), rest=venue,
                       signer=signer, clock=clock, live_ok=kw.get("live_ok", False))
    risk = RiskManager(cfgmod.risk_params(cfg), 500.0, txfeed.specs, tmp_path, clock=clock)

    class V:
        def mark(s, sym): return txfeed.books[sym].mid
        def fair(s, sym): return txfeed.books[sym].mid
        def pos_units(s, sym): return e.pos_units(sym)
        def live_orders(s, sym=None): return e.live_orders(sym)
        def equity(s): return 500.0
        def now(s): return clock.t
        def liq_distance_pct(s, sym): return None
        def guard_reasons(s, sym): return []
        def order(s, cid): return e.order(cid)
    risk.view = V()
    e.approver = risk.approve
    e.halt_check = risk.halted
    e.venue, e.risk = venue, risk
    return e


@pytest.fixture
def ex(txfeed, cfg, clock, tmp_path):
    return make(txfeed, cfg, clock, tmp_path)


def place(cid, is_ask=False, price=79990.0, size=0.001, tif="post_only", ro=False):
    return _mint(Place("BTC", is_ask, price, size, cid, tif, ro))


def upd(cid, oid, status, sz="0.001", px="79990.0", side="B", orig="0.001"):
    return {"channel": "orderUpdates", "data": [{"order": {"asset": 1, "coin": "BTC-USDC", "side": side,
            "limitPx": px, "sz": sz, "origSz": orig, "oid": oid, "cloid": cloid_of(cid), "timestamp": 1},
            "status": status, "statusTimestamp": 1}]}


# ------------------------------------------------------------------ gates
def test_refuses_real_money_outside_the_live_path(txfeed, cfg, clock, tmp_path):
    with pytest.raises(ValueError):
        make(txfeed, cfg, clock, tmp_path, env=ENVS["txflow"], creds=TxFlowCreds("txflow", ACCT, KEY))
    with pytest.raises(ValueError):                               # live on mainnet, but live_ok missing
        make(txfeed, cfg, clock, tmp_path, env=ENVS["txflow"], creds=TxFlowCreds("txflow", ACCT, KEY),
             mode="live")


def test_live_needs_written_bot_permission(txfeed, cfg, clock, tmp_path):
    kw = dict(env=ENVS["txflow"], creds=TxFlowCreds("txflow", ACCT, KEY), mode="live", live_ok=True)
    with pytest.raises(ValueError, match="written bot permission"):
        make(txfeed, cfg, clock, tmp_path, **kw)
    cfg["txflow"]["bot_permission_confirmed"] = True
    with pytest.raises(ValueError, match="written bot permission"):            # a reference is required too
        make(txfeed, cfg, clock, tmp_path, **kw)
    cfg["txflow"]["permission_reference"] = "email from TxFlow support, 2026-11-01"
    make(txfeed, cfg, clock, tmp_path, **kw)


def test_refuses_creds_of_another_env_and_live_on_testnet(txfeed, cfg, clock, tmp_path):
    with pytest.raises(ValueError):
        make(txfeed, cfg, clock, tmp_path, creds=TxFlowCreds("txflow", ACCT, KEY))
    with pytest.raises(ValueError):
        make(txfeed, cfg, clock, tmp_path, mode="live", live_ok=True)


def test_live_gate_in_config_needs_the_permission_too(cfg):
    cfg.update(env="txflow", live=True)
    with pytest.raises(Exception, match="WRITTEN bot permission"):
        cfgmod.check_live_gate(cfg, "live", True)


@pytest.mark.asyncio
async def test_unapproved_ops_are_refused(ex):
    with pytest.raises(TypeError):
        await ex.submit([Place("BTC", False, 79990.0, 0.001, 1)])
    assert not ex.venue.sent


# ------------------------------------------------------------------ orders
@pytest.mark.asyncio
async def test_place_is_a_signed_post_only_order_with_exact_strings(ex):
    rep = await ex.submit([place(7, price=79990.1, size=0.0012), place(8, True, 80010.0, 0.0012)])
    assert [r.ok for r in rep.results] == [True, True]
    assert len(ex.venue.sent) == 1                                # one `order` action for both
    a = ex.venue.sent[0]["action"]
    assert a["type"] == "order" and a["grouping"] == "na"
    o = a["orders"][0]
    assert list(o) == ["a", "b", "p", "s", "r", "t", "c", "m"]
    assert o == {"a": 1, "b": True, "p": "79990.1", "s": "0.00120", "r": False, "t": {"limit": {"tif": "Alo"}},
                 "c": "lb7", "m": "cross"}
    assert a["orders"][1]["b"] is False
    assert ex.order(7).status == "pending"                        # accepted by consensus, not yet resting


@pytest.mark.asyncio
async def test_nonces_strictly_increase_even_within_one_millisecond(ex):
    for c in (1, 2, 3):
        await ex.submit([place(c)])
    ns = [b["nonce"] for b in ex.venue.sent]
    assert ns == sorted(ns) and len(set(ns)) == 3


@pytest.mark.asyncio
async def test_order_updates_drive_state_and_modify_uses_the_oid(ex, clock):
    await ex.submit([place(7)])
    rep = await ex.submit([_mint(Modify("BTC", 7, 79980.0, 0.001))])
    assert rep.results[0].detail == "no-order-id-yet" and len(ex.venue.sent) == 1
    ex.handle_account_msg(upd(7, 555, "Open"))
    assert ex.order(7).status == "open" and ex.order(7).exch_id == 555
    clock.advance(0.1)
    rep = await ex.submit([_mint(Modify("BTC", 7, 79980.0, 0.001))])
    assert rep.results[0].ok
    assert ex.venue.sent[-1]["action"] == {"type": "modify2", "order": {"o": 555, "p": "79980.0", "s": "0.00100"}}


@pytest.mark.asyncio
async def test_modify_after_a_partial_fill_sends_the_total_size(ex, clock):
    await ex.submit([place(7, size=0.003)])
    ex.handle_account_msg(upd(7, 555, "PartialFilled", sz="0.002", orig="0.003"))
    await ex.submit([_mint(Modify("BTC", 7, 79980.0, 0.003))])     # want 0.003 resting again
    assert ex.venue.sent[-1]["action"]["order"]["s"] == "0.00400"  # 0.001 filled + 0.003


@pytest.mark.asyncio
async def test_rejected_post_only_and_cancel_remove_the_order(ex):
    await ex.submit([place(7), place(8, True, 80010.0)])
    ex.handle_account_msg(upd(7, 1, "Rejected"))
    assert ex.order(7) is None
    ex.handle_account_msg(upd(8, 2, "Open", side="A", px="80010.0"))
    rep = await ex.submit([_mint(Cancel("BTC", 8))])
    assert rep.results[0].ok and ex.order(8).status == "cancelling"
    assert ex.venue.sent[-1]["action"] == {"type": "cancel", "cancels": [{"a": 1, "o": 2}]}   # oid known: by oid
    ex.handle_account_msg(upd(8, 2, "Canceled", side="A"))
    assert ex.order(8) is None


@pytest.mark.asyncio
async def test_cancel_all_lists_every_order_and_orphans_go_by_oid(ex, clock):
    await ex.submit([place(7), place(8, True, 80010.0)])
    ex._register_venue_order({"asset": 1, "oid": 999, "side": "A", "limitPx": "81000.0", "sz": "0.001",
                              "origSz": "0.001", "cloid": "by-hand"})
    rep = await ex.submit([_mint(CancelAll(None))])
    assert rep.results[0].ok
    acts = [b["action"] for b in ex.venue.sent[-2:]]
    assert acts[0] == {"type": "cancel", "cancels": [{"a": 1, "o": 999}]}
    assert acts[1] == {"type": "cancelByCloid", "cancels": [{"asset": 1, "cloid": "lb7"}, {"asset": 1, "cloid": "lb8"}]}
    assert all(o.status == "cancelling" for o in ex.live_orders())


# ------------------------------------------------------------------ last-moment checks
@pytest.mark.asyncio
async def test_halt_blocks_creates_but_not_cancels(ex):
    await ex.submit([place(7)])
    ex.risk.paused = "test"
    rep = await ex.submit([place(9), _mint(Cancel("BTC", 7))])
    assert rep.results[0].detail == "halted-before-send" and rep.results[1].ok
    assert [b["action"]["type"] for b in ex.venue.sent] == ["order", "cancelByCloid"]


@pytest.mark.asyncio
async def test_reduce_only_exit_still_allowed_on_a_reduce_halt(ex):
    ex.halt_check = lambda: ("daily loss", True)
    rep = await ex.submit([place(9, True, 79000.0, tif="ioc", ro=True)])
    assert rep.results[0].ok
    assert ex.venue.sent[-1]["action"]["orders"][0]["t"] == {"limit": {"tif": "Ioc"}}
    assert ex.venue.sent[-1]["action"]["orders"][0]["r"] is True


@pytest.mark.asyncio
async def test_stale_approval_is_not_sent(ex, clock):
    a = _mint(Place("BTC", False, 79990.0, 0.001, 9), t=clock.t)
    clock.advance(3.0)
    rep = await ex.submit([a])
    assert rep.results[0].detail == "stale-approval" and not ex.venue.sent


# ------------------------------------------------------------------ venue answers
@pytest.mark.asyncio
async def test_rate_limit_restores_state_and_reports(ex):
    ex.venue.script = [TxRest.RateLimited("429")]
    rep = await ex.submit([place(7)])
    assert rep.rate_limited and not rep.results[0].ok and ex.order(7) is None


@pytest.mark.asyncio
async def test_gateway_rate_limit_body_counts_too(ex):
    ex.venue.script = [(200, {"status": "err", "code": 7, "response": "rate limit exceeded"})]
    rep = await ex.submit([place(7)])
    assert rep.rate_limited and ex.order(7) is None


@pytest.mark.asyncio
async def test_rejection_restores_state(ex):
    ex.venue.script = [(200, {"status": "err", "code": 10000, "message": "Price precision does not match"})]
    rep = await ex.submit([place(7)])
    assert not rep.results[0].ok and "Price precision" in rep.results[0].detail and ex.order(7) is None


@pytest.mark.asyncio
async def test_unknown_outcome_keeps_the_order_and_both_prices(ex):
    await ex.submit([place(7)])
    ex.handle_account_msg(upd(7, 555, "Open"))
    ex.venue.script = [asyncio.TimeoutError()]
    rep = await ex.submit([_mint(Modify("BTC", 7, 79900.0, 0.001))])
    assert rep.results[0].ok and rep.results[0].detail == "unknown-outcome"
    assert ex.order(7).alt == (79990.0, 0.001)                    # the gate counts the old price as well
    ex.venue.script = [(502, {"status": "err"})]
    rep = await ex.submit([place(8)])
    assert rep.results[0].detail == "unknown-outcome" and ex.order(8).status == "pending"


@pytest.mark.asyncio
async def test_nonce_rejection_is_re_signed_once(ex):
    ex.venue.script = [(200, {"status": "err", "code": 1, "message": "nonce already used"}), ok_resp()]
    rep = await ex.submit([place(7)])
    assert rep.results[0].ok and len(ex.venue.sent) == 2
    assert ex.venue.sent[1]["nonce"] > ex.venue.sent[0]["nonce"]


@pytest.mark.asyncio
async def test_unauthorised_agent_is_fatal(ex):
    ex.venue.script = [(200, {"status": "err", "code": 1, "message": "Agent 0xab is not authorized by any account"})]
    await ex.submit([place(7)])
    assert ex.fatal and not ex.healthy()


@pytest.mark.asyncio
async def test_stuck_cancels_back_off(ex, clock):
    await ex.submit([place(7)])
    await ex.submit([_mint(Cancel("BTC", 7))])
    sends = 0
    for _ in range(120):
        clock.advance(1.0)
        stuck = ex.stuck_cancels(clock.t)
        assert ex.stuck_cancels(clock.t) == stuck            # asking does not use up the back-off ...
        if stuck:
            await ex.submit(stuck)                           # ... sending does
            sends += len(stuck)
    assert 3 <= sends <= 7


# ------------------------------------------------------------------ fills, positions, equity
def trade(tid, side, users, px="80000.0", sz="0.001", t_ms=None, clock=None):
    return {"channel": "trades", "data": [{"coin": "1", "instrumentId": 1, "side": side, "px": px, "sz": sz,
            "time": t_ms if t_ms is not None else int(clock.t * 1000), "tid": tid, "users": users,
            "makerFee": "0.012", "takerFee": "0.036"}]}


def test_own_trades_become_fills_once(ex, clock):
    fills = []
    ex.on_fill = fills.append
    other = "0x" + "22" * 20
    ex.handle_account_msg(trade(1, "B", [other, ACCT], clock=clock))      # a buyer lifted our ask
    ex.handle_account_msg(trade(1, "B", [other, ACCT], clock=clock))      # duplicate push
    ex.handle_account_msg(trade(2, "B", [ACCT, other], clock=clock))      # we bought as taker
    ex.handle_account_msg(trade(3, "B", [other, "0x" + "33" * 20], clock=clock))   # not ours
    assert [(f.is_ask, f.maker, f.fee_usd) for f in fills] == [(True, True, 0.012), (False, False, 0.036)]
    assert ex.pos_units("BTC") == pytest.approx(0.0)


def test_trades_from_before_the_run_are_history(ex, clock):
    fills = []
    ex.on_fill = fills.append
    ex.handle_account_msg(trade(5, "A", ["0x" + "22" * 20, ACCT], t_ms=int(clock.t * 1000) - 60_000))
    assert not fills and ex.pos_units("BTC") == 0.0


def test_venue_state_sets_equity_positions_and_liquidation(ex, txfeed, clock):
    st = {"marginSummary": {"accountValue": "512.5"}, "assetPositions": [{"type": "oneWay", "position": {
        "asset": "1", "szi": "0.002", "liquidationPx": "40000.0", "leverage": {"type": "Cross", "value": 2}}}]}
    ex._ingest_state(st, first=True)
    assert ex.pos_units("BTC") == 0.002 and ex.leverage["BTC"] == 2
    assert ex.equity() == pytest.approx(512.5) and ex.liq_distance_pct("BTC") == pytest.approx(50.0, abs=0.01)
    set_book(txfeed, "BTC", [(80100.0, 1.0)], [(80101.0, 1.0)], clock.t, nonce=2)
    assert ex.equity() == pytest.approx(512.5 + 0.002 * 100)     # marked to the live mid between reads
    st["assetPositions"] = []
    ex.handle_account_msg({"channel": "clearinghouseState", "data": {**st, "user": ACCT}})
    assert ex.pos_units("BTC") == 0.002                          # one disagreement may be a stale read
    clock.advance(1.0)
    ex.handle_account_msg({"channel": "clearinghouseState", "data": {**st, "user": ACCT}})
    assert ex.pos_units("BTC") == 0.002                          # still inside the 3 s window
    clock.advance(2.5)
    ex.handle_account_msg({"channel": "clearinghouseState", "data": {**st, "user": ACCT}})
    assert ex.pos_units("BTC") == 0.0                            # lasted 3 s with no fill: the venue wins


# ------------------------------------------------------------------ startup and reconcile
@pytest.mark.asyncio
async def test_start_refuses_an_unapproved_or_foreign_agent(ex):
    ex.venue.owner = None
    with pytest.raises(SignError, match="not approved"):
        await ex.start(background=False)
    ex.venue.owner = "0x" + "99" * 20
    with pytest.raises(SignError, match="not for TXFLOW_ACCOUNT_ADDRESS"):
        await ex.start(background=False)


@pytest.mark.asyncio
async def test_start_refuses_an_ineligible_account(ex):
    ex.venue.eligible = {"success": True, "data": {"eligible": False, "reason": "User not in whitelist"}}
    with pytest.raises(SignError, match="whitelist"):
        await ex.start(background=False)


@pytest.mark.asyncio
async def test_start_cancels_orphans_through_the_gate_then_sets_leverage(ex):
    ex.venue.open_orders = [{"asset": 1, "oid": 4242, "side": "A", "limitPx": "81000.0", "sz": "0.001",
                             "origSz": "0.001", "cloid": "lb17"},
                            {"asset": 77, "oid": 5, "side": "B", "limitPx": "1.0", "sz": "1", "origSz": "1"}]
    seen = []
    gate = ex.approver
    ex.approver = lambda op: (seen.append(op), gate(op))[1]
    await ex.start(background=False)
    acts = [(b["action"]["type"], b.get("confirm")) for b in ex.venue.sent]
    assert acts[0] == ("cancel", "executed")
    assert ex.venue.sent[0]["action"]["cancels"] == [{"a": 1, "o": 4242}]               # other markets untouched
    assert seen == [Cancel("BTC", 17)]
    assert ex.order(17) is None                                  # executed: gone locally at once
    lev = [b["action"] for b in ex.venue.sent if b["action"]["type"] == "updateLeverage"]
    assert {(a["asset"], a["leverage"], a["marginMode"]) for a in lev} == {(1, 2, "cross"), (0, 2, "cross"),
                                                                           (3, 2, "cross")}


@pytest.mark.asyncio
async def test_reconcile_drops_ghosts_cancels_orphans_and_refills_missed_fills(ex, clock):
    await ex.submit([place(7), place(8, True, 80010.0)])
    ex.handle_account_msg(upd(7, 1, "Open"))
    ex.handle_account_msg(upd(8, 2, "Open", side="A", px="80010.0"))
    clock.advance(20)
    ex.venue.open_orders = [{"asset": 1, "oid": 1, "side": "B", "limitPx": "79990.0", "sz": "0.001",
                             "origSz": "0.001", "cloid": "lb7"},
                            {"asset": 1, "oid": 3, "side": "A", "limitPx": "82000.0", "sz": "0.001",
                             "origSz": "0.001"}]
    ex._ws_connected = True
    ex._gap_since = clock.t - 5
    ex._reconnected_at = clock.t - 20
    t = int(clock.t * 1000)
    ex.venue.fills = [{"tid": 50, "instrumentId": 1, "side": "A", "px": "80010.0", "sz": "0.001", "time": t - 2000,
                       "fee": "0.012", "tradeSide": "Maker"}]
    fills = []
    ex.on_fill = fills.append
    await ex.reconcile()
    assert ex.order(8) is not None                               # one miss is not proof (F12)
    assert ex.venue.sent[-1]["action"] == {"type": "cancel", "cancels": [{"a": 1, "o": 3}]}
    assert ex.order(-3).status == "cancelling"
    assert len(fills) == 1 and fills[0].is_ask and ex._gap_since is not None   # userFills may lag: refill again
    await ex.reconcile()                                         # tids are remembered: no double count
    assert len(fills) == 1 and ex._gap_since is None
    assert ex.order(8) is None                                   # missed twice: ghost dropped


# ------------------------------------------------------------------ secrets
@pytest.mark.asyncio
async def test_agent_key_never_reaches_logs_or_reprs(ex, caplog):
    flt = SecretFilter()
    logging.getLogger().addFilter(flt)
    caplog.handler.addFilter(flt)
    try:
        await ex.start(background=False)
        logging.getLogger("lbot.txflow").warning("debug dump %s %s", KEY, ex.creds)
        assert KEY not in caplog.text and KEY not in repr(ex.creds) and KEY not in repr(ex.signer)
        for b in ex.venue.sent:
            assert KEY not in str(b)
    finally:
        logging.getLogger().removeFilter(flt)
