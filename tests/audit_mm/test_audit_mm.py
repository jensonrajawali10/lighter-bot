"""Independent audit reproductions for the MM mainnet-readiness lane (lbot @ 3114a6f). Offline, no network, no keys.
Tests named test_DEFECT_* fail on 3114a6f for the stated reason; the others pin what was verified to hold."""
import copy
import socket

import pytest

from conftest import build_engine, set_book
from lbot import alerts
from lbot import config as cfgmod
from lbot.envs import EnvError
from lbot.orders import Fill
from test_engine import settle, step


@pytest.fixture
def rec(monkeypatch):
    calls = {"alert": [], "heartbeat": []}
    monkeypatch.setattr(alerts, "alert", lambda level, key, text: calls["alert"].append((level, key, text)))
    monkeypatch.setattr(alerts, "heartbeat", lambda ok=True, note="": calls["heartbeat"].append((ok, note)))
    return calls


def long_btc(eng, clock, usd=400.0):
    eng.ex.book.apply(Fill("BTC", False, 80000.0, usd / 80000.0, clock.t, 0))


async def tick_stale(eng, clock, dt):
    """One tick with NO book/reference updates (feed outage)."""
    clock.advance(dt)
    await eng.tick()


DROP = {"BTC": 76800.0, "ETH": 2400.05, "SOL": 100.005}          # a 400 USD long at 80000 -> -16 USD (limit 15)


# ------------------------------------------------------------------------------------------------ req 3
@pytest.mark.asyncio
async def test_DEFECT_long_feed_outage_on_a_held_market_is_silent(feed, cfg, clock, rec):
    """Quotes ARE pulled (checked), but with a position held, a dead book freezes the loss halt (trusted_equity
    None) and the flatten (plan_unwind needs a fresh book) and NOTHING tells the operator: no alert, heartbeat
    ok=True. Risk on, no protection, silent."""
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    for _ in range(120):                               # 10 minutes with a dead feed
        await tick_stale(eng, clock, 5.0)
        # loop_once() is what run() calls: it owns the heartbeat
    await eng.loop_once()
    assert eng.live_orders() == []                     # holds: quotes were cancelled
    assert abs(eng.pos_units("BTC")) > 0
    assert eng.risk.loss_halt is None                  # (inherent: no price, no loss decision)
    loud = [a for a in rec["alert"] if a[0] in ("warn", "crit")]
    assert loud or any(ok is False for ok, _ in rec["heartbeat"]), \
        "10 min blind with a $400 position and no alert / unhealthy heartbeat"


@pytest.mark.asyncio
async def test_DEFECT_flapping_feed_resets_the_loss_confirm_timer_so_a_real_loss_never_halts(feed, cfg, clock):
    """A real, persistent -$16 loss (limit $15). The feed alternates 10 s trusted / 10 s stale (a flapping link).
    risk_equity() clears _loss_seen on every untrusted tick, so the 20 s confirm window never completes."""
    cfg["risk"]["unwind"]["enabled"] = False                        # keep the position: isolate the loss check
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    await settle(eng, clock, feed, 5)
    assert eng.risk.loss_halt is None
    set_book(feed, "BTC", [(76799.0, 1.0)], [(76801.0, 1.0)], clock.t, nonce=50)
    for cycle in range(15):                                          # 5 minutes
        for _ in range(10):                                          # trusted 10 s
            await step(eng, clock, feed, 1.0, prices=DROP)
        for _ in range(10):                                          # stale 10 s
            clock.advance(1.0)
            feed.books["BTC"].updated = clock.t - 10.0
            await eng.tick()
    assert eng.equity() - eng.risk.start_equity < -15.0              # the loss is real and persistent
    assert eng.risk.loss_halt is not None, "5 min of a real -16 USD loss on a flapping feed: no halt"


@pytest.mark.asyncio
async def test_a_continuous_real_loss_halts_after_the_confirm_window(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    set_book(feed, "BTC", [(76799.0, 1.0)], [(76801.0, 1.0)], clock.t, nonce=50)
    for _ in range(40):
        await step(eng, clock, feed, 1.0, prices=DROP)
    assert eng.risk.loss_halt is not None


# ------------------------------------------------------------------------------------------------ req 7 / 3
@pytest.mark.asyncio
async def test_DEFECT_second_daily_loss_halt_of_a_long_run_never_alerts(feed, cfg, clock, rec):
    """Engine._loss_alerted is set on the first daily-loss halt and never cleared, so on a bot that runs more than
    one UTC day the second day's halt (which still cancels/flattens) raises NO crit alert."""
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)

    async def trigger(nonce):
        long_btc(eng, clock)
        set_book(feed, "BTC", [(76799.0, 1.0)], [(76801.0, 1.0)], clock.t, nonce=nonce)
        for _ in range(60):
            await step(eng, clock, feed, 1.0, prices=DROP)
        assert eng.risk.loss_halt is not None

    await trigger(100)
    assert len([a for a in rec["alert"] if a[1] == "halt:daily-loss"]) == 1
    clock.advance(86400)                                              # next UTC day, still running
    set_book(feed, "BTC", [(80000.0, 1.0)], [(80001.0, 1.0)], clock.t, nonce=200)
    eng.ex.book.pos.clear()
    await settle(eng, clock, feed, 40)
    assert eng.risk.loss_halt is None
    await trigger(300)                                                # a second, real halt on day 2
    n2 = [a for a in rec["alert"] if a[1] == "halt:daily-loss"]
    assert len(n2) == 2, "second daily-loss halt raised no crit alert"


# ------------------------------------------------------------------------------------------------ req 1
def test_DEFECT_hard_ceilings_do_not_bound_the_loss_protection_knobs():
    """HARD_CEILINGS caps size/loss numbers but a live config can still make the daily-loss limit nearly
    meaningless: loss_confirm_s=120 (the loss may run 2 minutes before any halt), flatten_on_loss_halt=false (the
    halt leaves the losing position open), min_liq_distance_pct=0, max_dev_bps huge."""
    cfg = copy.deepcopy(cfgmod.DEFAULTS)
    cfg["markets"] = ["BTC"]
    cfg["risk"].update(loss_confirm_s=120.0, flatten_on_loss_halt=False, min_liq_distance_pct=0.0,
                       max_dev_bps=100000.0, book_stale_s=3600.0)
    with pytest.raises(EnvError):
        cfgmod.check_hard_ceilings(cfg, "live")


# ------------------------------------------------------------------------------------------------ req 5
def test_lighter_max_client_order_index_is_2_pow_48_minus_1_per_the_native_signer():
    """Read from the installed SDK's native signer with a throwaway in-process key; sockets are blocked."""
    pytest.importorskip("lighter.signer_client")
    import time
    from lighter.signer_client import decode_and_free, get_signer
    real = (socket.socket.connect, socket.getaddrinfo)

    def no(*a, **k):
        raise RuntimeError("network attempted")
    socket.socket.connect = no
    socket.getaddrinfo = no
    try:
        s = get_signer()
        priv = decode_and_free(s.GenerateAPIKey().privateKey)
        assert decode_and_free(s.CreateClient(b"http://127.0.0.1:1", priv.encode(), 304, 3, 12345)) is None

        def sign(cid):
            r = s.SignCreateOrder(1, cid, 100, 1000, 0, 0, 1, 0, 0, int((time.time() + 3600) * 1000),
                                  0, 0, 0, 0, 0, 0, 1, 3, 12345)
            return decode_and_free(r.err)
        assert sign((1 << 48) - 1) is None
        err = sign(1 << 48)
        assert err and "281474976710655" in err
    finally:
        socket.socket.connect, socket.getaddrinfo = real
