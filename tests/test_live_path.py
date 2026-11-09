"""End-to-end tests of the testnet/live code path: Engine + RiskManager + LighterExchange against a
simulated venue (tests/fake_lighter.py). No network, no SDK, no keys."""
import functools
from pathlib import Path

import pytest

from fake_lighter import FakeLighter
from lbot import config as cfgmod
from lbot.config import Creds
from lbot.engine import Engine
from lbot.envs import ENVS
from lbot.journal import Journal
from lbot.lighter_exchange import LighterExchange
from lbot.ratelimit import SlidingWindow
from lbot.risk import RiskManager
from lbot.signer_port import SendError
from conftest import make_ref, refresh
from test_engine import quotes, settle, step


async def build(cfg, feed, clock, tmp_path):
    fl = FakeLighter(feed, feed.specs, clock=clock)
    lim = SlidingWindow(60, clock=clock)
    ex = LighterExchange(env=ENVS["testnet"], creds=Creds("testnet", 7, 5, "k" * 64), specs=feed.specs, feed=feed,
                         rest=fl, limiter=lim, cfg=cfg, mode="testnet", signer=fl, clock=clock)
    fl.push = ex.handle_account_msg
    risk = RiskManager(cfgmod.risk_params(cfg), 500.0, feed.specs, tmp_path, clock=clock)
    ex.approver = risk.approve
    ref = make_ref(clock, cfg, feed)
    eng = Engine(name="main", cfg=cfg, mode="testnet", specs=feed.specs, feed=feed, ref=ref, exchange=ex,
                 risk=risk, journal=Journal(tmp_path / "logs", prefix="m"), limiter=lim, clock=clock)
    await ex.start(background=False)
    return eng, ex, fl


@pytest.mark.asyncio
async def test_quotes_reach_the_venue_and_open(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    assert len(fl.orders) == 6                                   # 3 markets x 2 sides
    assert all(o["time_in_force"] == "post-only" for o in fl.orders.values())
    assert all(o.status == "open" for o in ex.live_orders())
    assert sum(len(b) for b in fl.sent) >= 6
    nonces = [tx["nonce"] for b in fl.sent for tx in b]
    assert nonces == sorted(nonces) and len(set(nonces)) == len(nonces)      # consecutive, never reused
    assert max(tx["expiry_ms"] for b in fl.sent for tx in b if tx["kind"] == "create") > 0
    assert fl.leverage and all(v == 2.0 for v in fl.leverage.values())


@pytest.mark.asyncio
async def test_fill_moves_position_and_skews_the_next_quotes(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    bid0 = quotes(eng)[0][0].price
    cid = fl.trade_through("BTC", taker_buy=False)               # a seller hits our BID: we buy
    assert cid is not None
    assert ex.pos_units("BTC") > 0 and eng.fills_n == 1
    await settle(eng, clock, feed, 30)
    bid1 = quotes(eng)[0][0].price
    assert bid1 < bid0                                           # long: skewed down / refilled lower
    assert ex.book.pos["BTC"].n_fills == 1


@pytest.mark.asyncio
async def test_stop_file_cancels_order_by_order_on_the_venue(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    assert fl.orders
    (tmp_path / "STOP").write_text("")
    await settle(eng, clock, feed, 12)
    assert fl.orders == {} and ex.live_orders() == []
    creates = sum(1 for b in fl.sent for tx in b if tx["kind"] == "create")
    await settle(eng, clock, feed, 25)
    assert sum(1 for b in fl.sent for tx in b if tx["kind"] == "create") == creates


@pytest.mark.asyncio
async def test_kill_still_works_when_the_native_cancel_all_does_nothing(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    fl.native_cancel_all_works = False                           # the venue ignores it
    (tmp_path / "STOP").write_text("")
    await settle(eng, clock, feed, 60)                           # 12 s: stuck-cancel fallback after 4 s
    assert fl.orders == {} and ex.live_orders() == []
    kinds = [tx["kind"] for b in fl.sent for tx in b]
    assert "cancel_all" in kinds and kinds.count("cancel") >= 6


@pytest.mark.asyncio
async def test_standard_limit_error_halts_new_quotes(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    fl.fail_next = [SendError(400, 52002, "You've reached the limit of Standard trading")]
    eng.disabled.add("BTC")
    eng.disabled.discard("BTC")
    # force a new place by clearing one market's orders on both sides
    for o in list(ex.live_orders("ETH")):
        ex.orders.pop(o.cid)
        fl.orders.pop(o.cid, None)
    await settle(eng, clock, feed, 12)
    assert ex.fatal and eng.risk.halted() and "Standard" in eng.risk.halted()[0]
    await settle(eng, clock, feed, 20)
    assert fl.orders == {}                                       # everything pulled, nothing re-placed
    creates = sum(1 for b in fl.sent for tx in b if tx["kind"] == "create")
    await settle(eng, clock, feed, 20)
    assert sum(1 for b in fl.sent for tx in b if tx["kind"] == "create") == creates


@pytest.mark.asyncio
async def test_rate_limit_answers_back_off_then_halt(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    for _ in range(3):
        fl.fail_next = [SendError(429, None, "Too Many Requests")]
        for o in list(ex.live_orders("SOL")):                    # make the engine want to place again
            ex.orders.pop(o.cid)
            fl.orders.pop(o.cid, None)
        await settle(eng, clock, feed, 40)
        clock.advance(61)                                        # the firewall cooldown passes
    assert eng.risk.rate_halt and "rate-limit" in eng.risk.rate_halt
    assert eng.risk.halted()
    assert "resumed" in eng.risk.resume()


@pytest.mark.asyncio
async def test_nonce_desync_is_recovered_without_losing_orders(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    fl.nonce += 7                                                # something else used nonces (another session)
    for o in list(ex.live_orders("ETH")):
        ex.orders.pop(o.cid)
        fl.orders.pop(o.cid, None)
    await settle(eng, clock, feed, 40)
    assert len(quotes(eng, "ETH")[0]) == 1 and len(quotes(eng, "ETH")[1]) == 1
    assert eng.risk.halted() is None


@pytest.mark.asyncio
async def test_outcome_unknown_does_not_double_place(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    real_send = fl.send

    async def accept_then_drop(signed):
        await real_send(signed)                                  # the venue applied it ...
        fl.send = real_send
        raise ConnectionError("connection reset")                # ... but we never heard back
    for o in list(ex.live_orders("SOL")):
        ex.orders.pop(o.cid)
        fl.orders.pop(o.cid, None)
    fl.send = accept_then_drop
    await settle(eng, clock, feed, 40)
    assert len(fl.orders) == 6                                   # no duplicates, nothing missing
    ids = [o["client_order_index"] for o in fl.orders.values()]
    assert len(ids) == len(set(ids))


@pytest.mark.asyncio
async def test_daily_loss_on_the_venue_cancels_and_flattens(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    fl.trade_through("BTC", taker_buy=False)                     # we are long BTC
    assert ex.pos_units("BTC") > 0
    await settle(eng, clock, feed, 3)
    fl.equity = 480.0                                            # -20 USD on the venue's books
    await ex.reconcile()
    await settle(eng, clock, feed, 140)                          # the loss holds risk.loss_confirm_s (20 s) first
    h = eng.risk.halted()
    assert h and "daily loss" in h[0]
    assert fl.orders == {}
    assert abs(fl.positions["BTC"]) < 1e-9                       # flattened with a reduce-only IOC
    ioc = [tx for b in fl.sent for tx in b if tx["kind"] == "create" and not tx["post_only"]]
    assert ioc and all(tx["reduce_only"] for tx in ioc)


@pytest.mark.asyncio
async def test_no_ioc_while_our_own_orders_could_be_hit(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    fl.positions["BTC"] = 0.00235                                # ~$188 long: past the 90% unwind trigger
    ex.handle_account_msg({"type": "update/account_all", "trades": {}, "positions": {
        "1": {"market_id": 1, "position": "0.00235", "sign": 1, "liquidation_price": "0"}}})
    for _ in range(60):
        await step(eng, clock, feed)
        for b in fl.sent[-1:]:
            for tx in b:
                if tx["kind"] == "create" and not tx["post_only"]:
                    opp = [o for o in fl.orders.values() if o["market_index"] == tx["market_index"]
                           and o["is_ask"] != tx["is_ask"]]
                    assert opp == [], "IOC unwind sent while an opposite resting order was live"
    assert any(tx["kind"] == "create" and not tx["post_only"] for b in fl.sent for tx in b)


@pytest.mark.asyncio
async def test_selftest_passes_against_a_correct_venue(feed, cfg, clock, tmp_path, capsys):
    from lbot.selftest import run_selftest

    async def factory(c):
        eng, ex, fl = await build(cfg, feed, clock, tmp_path)
        lim = ex.limiter
        ex.start = functools.partial(ex.start, background=False)

        class NoRun:
            async def noop(self): pass
        feed.run = NoRun().noop
        ex.rest = type("R", (), {"close": staticmethod(lambda: _async_none()), "get": fl.get})()
        return ENVS["testnet"], ex.rest, feed, ex, lim

    cfg["env"] = "testnet"
    # real clock for the selftest's own timing; fake venue applies everything instantly
    rc = await run_selftest(cfg, factory, settle_s=1.2)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "FAIL" not in out.replace("FAILED (see above)", "")


async def _async_none():
    return None


@pytest.mark.asyncio
async def test_selftest_refuses_real_money_exchanges(cfg, capsys):
    from lbot.selftest import run_selftest
    cfg["env"] = "rh"
    assert await run_selftest(cfg) == 2
    assert "refusing" in capsys.readouterr().out
