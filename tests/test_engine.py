import random

import pytest

from lbot.orders import Fill
from conftest import build_engine, refresh, set_book


async def step(eng, clock, feed, dt=0.2, prices=None, fresh=True):
    clock.advance(dt)
    if fresh:
        refresh(clock, feed, eng.ref, prices)
    await eng.tick()


async def settle(eng, clock, feed, n=12, dt=0.2, prices=None):
    for _ in range(n):
        await step(eng, clock, feed, dt, prices)


def quotes(eng, sym="BTC"):
    bid = [o for o in eng.live_orders(sym) if not o.is_ask and o.tag == "quote"]
    ask = [o for o in eng.live_orders(sym) if o.is_ask and o.tag == "quote"]
    return bid, ask


@pytest.mark.asyncio
async def test_quotes_both_sides_around_fair(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    for sym in ("BTC", "ETH", "SOL"):
        bid, ask = quotes(eng, sym)
        assert len(bid) == 1 and len(ask) == 1, sym
        assert bid[0].price < feed.books[sym].mid < ask[0].price
        assert bid[0].status == ask[0].status == "open"
    # post-only, inside every cap
    assert all(o.tif == "post_only" for o in eng.live_orders())
    assert eng.sent["batches"] >= 1


@pytest.mark.asyncio
async def test_stop_file_cancels_everything_and_blocks_new_orders(feed, cfg, clock, tmp_path):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    assert eng.live_orders()
    (tmp_path / "STOP").write_text("")
    await settle(eng, clock, feed, 12)
    assert eng.live_orders() == []                   # cancelled and confirmed gone
    n_before = eng.ex.submitted
    await settle(eng, clock, feed, 30)
    assert eng.ex.submitted == n_before              # nothing new was ever placed
    (tmp_path / "STOP").unlink()
    await settle(eng, clock, feed, 25)
    assert eng.live_orders()                         # and it can start again once STOP is removed


@pytest.mark.asyncio
async def test_console_kill_pauses_and_cancels(feed, cfg, clock):
    from lbot.console import handle

    class A:
        pass
    app = A()
    app.engines = {"t": build_engine(cfg, feed, clock)}
    eng = app.engines["t"]
    await settle(eng, clock, feed, 25)
    assert "paused" in await handle(app, "kill")
    await settle(eng, clock, feed, 12)
    assert eng.live_orders() == []
    assert "resumed" == await handle(app, "resume")
    await settle(eng, clock, feed, 25)
    assert eng.live_orders()


@pytest.mark.asyncio
async def test_stale_reference_pulls_quotes_and_resumes(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    assert quotes(eng)[0]
    # reference goes quiet (books stay fresh): within max_age_s + latency everything must be pulled
    for _ in range(40):
        clock.advance(0.2)
        for bk in feed.books.values():
            bk.updated = clock.t
        await eng.tick()
    assert eng.live_orders() == []
    assert "ref-stale" in eng._guards["BTC"]
    await settle(eng, clock, feed, 40)               # data returns: hold period, then quotes again
    assert quotes(eng)[0] and quotes(eng)[1]


@pytest.mark.asyncio
async def test_reference_conflict_pulls_quotes(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    for _ in range(15):
        clock.advance(0.2)
        refresh(clock, feed, eng.ref)
        eng.ref.update("binance", "BTC", 80000.5 * 1.002, clock.t)       # 20 bps apart
        await eng.tick()
    assert eng.live_orders("BTC") == []


@pytest.mark.asyncio
async def test_book_stale_and_spread_blowout_pull(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    set_book(feed, "ETH", [(2300.0, 5.0)], [(2400.0, 5.0)], clock.t)      # 400 bps wide
    await settle(eng, clock, feed, 15, prices={"BTC": 80000.5, "ETH": 2350.0, "SOL": 100.005})
    assert eng.live_orders("ETH") == [] and "spread-blowout" in eng._guards["ETH"]
    assert eng.live_orders("BTC")                                          # other markets unaffected


@pytest.mark.asyncio
async def test_toxic_reference_jump_pulls_the_threatened_side(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    clock.advance(0.2)
    refresh(clock, feed, eng.ref)
    jump = 80000.5 * 1.0006                                                # +6 bps in one tick
    for src in ("binance", "hyperliquid"):
        eng.ref.update(src, "BTC", jump, clock.t)
    await eng.tick()
    for _ in range(4):
        clock.advance(0.2)
        refresh(clock, feed, eng.ref, {"BTC": jump, "ETH": 2400.05, "SOL": 100.005})
        await eng.tick()
    bid, ask = quotes(eng)
    assert not ask or ask[0].status == "cancelling"      # price jumped up: the ask is the one in danger
    assert bid                                             # the bid stays


@pytest.mark.asyncio
async def test_never_self_cross_under_random_walk(feed, cfg, clock):
    rnd = random.Random(7)
    eng = build_engine(cfg, feed, clock)
    px = 80000.5
    for i in range(400):
        px *= 1 + rnd.gauss(0, 1.2e-4)
        set_book(feed, "BTC", [(round(px - 0.5, 1), 1.0)], [(round(px + 0.5, 1), 1.0)], clock.t, nonce=i + 10)
        await step(eng, clock, feed, 0.2, prices={"BTC": px, "ETH": 2400.05, "SOL": 100.005})
        for sym in ("BTC", "ETH", "SOL"):
            bid, ask = quotes(eng, sym)
            assert len(bid) <= 1 and len(ask) <= 1
            if bid and ask:
                assert bid[0].price < ask[0].price
        assert all(abs(eng.inv_usd(s)) <= eng.rp["max_inventory_usd"] + 1e-6 for s in feed.specs)
    assert eng.sent["place"] > 0


@pytest.mark.asyncio
async def test_asymmetric_repricing(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    bid0, ask0 = quotes(eng)[0][0].price, quotes(eng)[1][0].price
    # fair drifts UP by 2.5 bps: the ask (now closer to fair) must follow, the bid (farther) must not
    up = 80000.5 * 1.00025
    set_book(feed, "BTC", [(round(up - 0.5, 1), 1.0)], [(round(up + 0.5, 1), 1.0)], clock.t, nonce=50)
    await settle(eng, clock, feed, 20, prices={"BTC": up, "ETH": 2400.05, "SOL": 100.005})
    bid1, ask1 = quotes(eng)[0][0].price, quotes(eng)[1][0].price
    assert ask1 > ask0
    assert bid1 == bid0


@pytest.mark.asyncio
async def test_unwind_cancels_opposite_quotes_before_the_ioc(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    # inventory jumps to $190 long (95% of the $200 cap): unwind territory
    eng.ex.book.apply(Fill("BTC", False, 80000.0, 190.0 / 80000.0, clock.t, 0))
    seen_ioc_with_bid_live = False
    for _ in range(40):
        await step(eng, clock, feed)
        ioc = [o for o in eng.live_orders("BTC") if o.tif == "ioc"]
        bids = [o for o in eng.live_orders("BTC") if not o.is_ask and o.tif != "ioc"]
        if ioc and bids:
            seen_ioc_with_bid_live = True
    assert not seen_ioc_with_bid_live
    assert any(f for f in eng.ex.fills if not f.maker)                     # the unwind ran
    assert eng.inv_usd("BTC") < 0.9 * eng.rp["max_inventory_usd"]


@pytest.mark.asyncio
async def test_daily_loss_halts_cancels_and_flattens(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    eng.ex.book.apply(Fill("BTC", False, 80000.0, 100.0 / 80000.0, clock.t, 0))
    eng.ex.capital -= 20.0                          # a 20 USD loss: past the 15 USD limit
    await settle(eng, clock, feed, 40)              # 8 s: the loss has not yet held risk.loss_confirm_s (20 s)
    assert eng.risk.halted() is None
    await settle(eng, clock, feed, 140)
    h = eng.risk.halted()
    assert h and "daily loss" in h[0]
    assert eng.live_orders() == []
    assert abs(eng.pos_units("BTC")) < 1e-9          # flattened with reduce-only orders
    n = eng.ex.submitted
    await settle(eng, clock, feed, 20)
    assert eng.ex.submitted == n                     # and nothing new afterwards


@pytest.mark.asyncio
async def test_request_budget_defers_routine_but_not_cancels(feed, cfg, clock, tmp_path):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    while eng.limiter.try_acquire(1, reserve=eng.lim["reserve"]):    # routine budget exhausted
        pass
    eng.disabled.add("BTC")                           # forces cancels of BTC quotes
    d0 = eng.deferred
    await settle(eng, clock, feed, 12)
    assert eng.live_orders("BTC") == []              # cancels use the reserve and still went out
    set_book(feed, "ETH", [(2410.0, 20.0)], [(2410.1, 20.0)], clock.t, nonce=77)
    await settle(eng, clock, feed, 40, prices={"BTC": 80000.5, "ETH": 2410.05, "SOL": 100.005})
    assert eng.deferred > d0                          # routine reprices waited for budget
    assert eng.limiter.used() <= eng.lim["requests_per_min"]


@pytest.mark.asyncio
async def test_batches_are_spaced_at_least_min_gap(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    t_prev, gaps = None, []
    orig = eng.ex.submit

    async def spy(ops):
        nonlocal t_prev
        if t_prev is not None and not any(type(a.op).__name__.startswith("Cancel") for a in ops):
            gaps.append(clock.t - t_prev)
        t_prev = clock.t
        return await orig(ops)
    eng.ex.submit = spy
    rnd = random.Random(3)
    px = 80000.5
    for i in range(400):
        px *= 1 + rnd.gauss(0, 0.4e-4)         # gentle walk: no urgent (aggressive-quote) reprices
        set_book(feed, "BTC", [(round(px - 0.5, 1), 1.0)], [(round(px + 0.5, 1), 1.0)], clock.t, nonce=100 + i)
        await step(eng, clock, feed, 0.2, prices={"BTC": px, "ETH": 2400.05, "SOL": 100.005})
    # routine batches are never closer than the gap; only urgent ones (a quote that fair has run into)
    # may be, so they must be the exception
    quick = [g for g in gaps if g < eng.lim["min_batch_gap_s"] - 1e-9]
    assert gaps and len(quick) <= 0.25 * len(gaps)
    assert eng.limiter.used() < eng.lim["requests_per_min"]


@pytest.mark.asyncio
async def test_engine_tick_failures_pause_the_bot(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)

    async def boom():
        raise RuntimeError("boom")
    eng.tick = boom
    import asyncio
    task = asyncio.create_task(eng.run())
    await asyncio.sleep(1.3)
    eng.request_stop()
    await task
    assert eng.risk.paused and "engine fault" in eng.risk.paused



@pytest.mark.asyncio
async def test_over_budget_account_keeps_quoting_its_way_down(feed, cfg, clock):
    """Regression (paper run 1, variant w1): with every market long and gross over budget the engine
    froze (no quotes at all, vetoes every tick). It must keep quoting the reducing side."""
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    for sym, usd in (("BTC", 172.0), ("ETH", 160.0), ("SOL", 130.0)):
        mid = feed.books[sym].mid
        eng.ex.book.apply(Fill(sym, False, mid, usd / mid, clock.t, 0))
    await settle(eng, clock, feed, 40)
    for sym in ("BTC", "ETH", "SOL"):
        bid, ask = quotes(eng, sym)
        assert ask and ask[0].status == "open", sym                    # the selling side is live
        assert not bid, sym                                             # nothing adds



@pytest.mark.asyncio
async def test_markouts_missed_by_a_stall_are_skipped_not_misreported(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    eng.ex.on_fill(Fill("BTC", False, 79990.0, 0.0005, clock.t, 0))
    clock.advance(3600)                                 # the laptop slept
    refresh(clock, feed, eng.ref)
    await eng.tick()
    assert eng.mo_n == {} and eng.markouts_skipped == 3
