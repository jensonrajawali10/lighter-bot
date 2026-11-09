"""dYdX v4 as the pair's primary leg (paper only): the public feed, the taker entry/exit path, one-direction carry
with the level exit, and the gate (paper only; live needs Jenson's eligibility flag)."""
import pytest

from lbot.dydx import DYDX_ENVS, DydxFeed
from lbot.envs import EnvError
from lbot.markets import MarketSpec
from lbot.strategies import dn_config as dncfg
from lbot.strategies.delta_neutral import HEDGE, TX, FundingBook, MarketPlan, Planner
from dn_fixtures import Clock, build_pair, make_cfg, step

H = 3600.0
XMR = {"XMR": MarketSpec("XMR", 30, 2, 2, 0.01, 0.0)}


@pytest.fixture
def clock():
    return Clock()


def test_dydx_feed_snapshot_deltas_uncross_and_trade_side(clock):
    f = DydxFeed(DYDX_ENVS["dydx"], XMR, clock=clock)
    trades = []
    f.on_trades.append(lambda s, t: trades.extend(t))
    f.handle({"type": "subscribed", "channel": "v4_orderbook", "id": "XMR-USD",
              "contents": {"bids": [{"price": "602.24", "size": "1.66"}, {"price": "601.00", "size": "5"}],
                           "asks": [{"price": "604.76", "size": "5"}]}})
    bk = f.books["XMR"]
    assert bk.ready and bk.best_bid == pytest.approx(602.24) and bk.best_ask == pytest.approx(604.76)
    f.handle({"type": "channel_data", "channel": "v4_orderbook", "id": "XMR-USD",
              "contents": {"bids": [["602.24", "0"], ["603.00", "2"]]}})
    assert bk.best_bid == pytest.approx(603.00)
    f.handle({"type": "channel_data", "channel": "v4_orderbook", "id": "XMR-USD",
              "contents": {"bids": [["605.00", "1"]]}})                   # crosses the stale 604.76 ask
    assert bk.crossed and f.uncrossed == 0                                 # held: the next message may clear it
    clock.advance(3.0)
    f.handle({"type": "channel_data", "channel": "v4_orderbook", "id": "XMR-USD",
              "contents": {"bids": [["590.00", "1"]]}})
    assert bk.best_bid == pytest.approx(605.00) and (bk.best_ask is None or bk.best_ask > bk.best_bid)
    assert f.uncrossed == 1                                                # the older level (the ask) went
    f.handle({"type": "subscribed", "channel": "v4_trades", "id": "XMR-USD",
              "contents": {"trades": [{"id": "a", "side": "BUY", "size": "1", "price": "604"}]}})
    assert trades == []                                                   # the subscribe snapshot is history
    f.handle({"type": "channel_data", "channel": "v4_trades", "id": "XMR-USD",
              "contents": {"trades": [{"id": "b", "side": "SELL", "size": "0.5", "price": "603"},
                                      {"id": "a", "side": "BUY", "size": "1", "price": "604"}]}})
    assert len(trades) == 1 and trades[0].taker_is_buy is False and trades[0].size == 0.5


def test_a_crossed_book_that_heals_keeps_its_good_levels(clock):
    """Audit 8, L1: a late bid crossing good asks used to delete the asks at once; held, its removal heals it."""
    f = DydxFeed(DYDX_ENVS["dydx"], XMR, clock=clock)
    f.handle({"type": "subscribed", "channel": "v4_orderbook", "id": "XMR-USD",
              "contents": {"bids": [{"price": "600.00", "size": "2"}],
                           "asks": [{"price": "600.50", "size": "1"}, {"price": "601.00", "size": "1"},
                                    {"price": "602.24", "size": "1"}]}})
    clock.advance(1.0)
    f.handle({"type": "channel_data", "channel": "v4_orderbook", "id": "XMR-USD", "contents": {"bids": [["601.50", "1"]]}})
    clock.advance(0.5)
    f.handle({"type": "channel_data", "channel": "v4_orderbook", "id": "XMR-USD", "contents": {"bids": [["601.50", "0"]]}})
    bk = f.books["XMR"]
    assert bk.best_ask == pytest.approx(600.50) and bk.best_bid == pytest.approx(600.00) and f.uncrossed == 0
    # crossed past the hold: the level updated least recently goes, whichever side it is on
    f.handle({"type": "channel_data", "channel": "v4_orderbook", "id": "XMR-USD", "contents": {"asks": [["599.00", "1"]]}})
    clock.advance(2.5)
    f.handle({"type": "channel_data", "channel": "v4_trades", "id": "XMR-USD", "contents": {"trades": []}})
    assert bk.best_ask == pytest.approx(599.00) and bk.best_bid is None and f.uncrossed == 1


def test_the_feed_resubscribes_on_its_socket_and_never_overwrites_from_rest():
    import inspect
    from lbot import dydx
    src = inspect.getsource(dydx.DydxFeed)
    assert "orderbooks/perpetualMarket" not in src                     # audit 8, M2: no REST overwrite
    assert '"unsubscribe", "subscribe"' in src
    f = DydxFeed(DYDX_ENVS["dydx"], XMR)
    assert f.idle_s >= 120 and f.resync_s >= 60


def taker_cfg(tmp_path, **over):
    entry = {"mode": "taker", "taker_slip_bps": 40.0, "taker_depth_frac": 0.5, **over.pop("entry", {})}
    carry = {"directions": [-1], **over.pop("carry", {})}
    cfg = make_cfg(tmp_path, primary_env="dydx", entry=entry, carry=carry, **over)
    cfg["risk"]["max_dev_bps"] = 150.0                                 # thin dYdX books: the XMR config's value
    cfg["risk"]["max_spread_bps"] = 60.0
    return cfg


def warm_basis(ctl, clock, sym="BTC"):
    ctl.basis.ema[sym], ctl.basis.var[sym], ctl.basis.last[sym], ctl.basis._since[sym] = -11, 1, -11, clock.t - 9999


async def test_taker_entries_are_iocs_sized_to_the_book_and_hedged(tmp_path, clock):
    cfg = taker_cfg(tmp_path)
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg, carry=-0.004)   # the primary leg pays more
    for s in ("BTC", "ETH", "SOL"):
        txf.set(s, *{"BTC": (80000.0, 80000.1), "ETH": (2400.00, 2400.01), "SOL": (100.00, 100.01)}[s], size=0.004
                if s == "BTC" else 50.0)
    await step(ctl, clock, txf, hlf, s=0.5, n=3)
    assert ctl.plans["BTC"].dir == -1                                     # short the primary, long the hedge
    assert tx_ex.pos_units("BTC") < 0                                    # an IOC took the bid
    assert abs(tx_ex.pos_units("BTC")) <= 0.004 * 0.5 + 1e-9            # at most half the depth in its limit
    await step(ctl, clock, txf, hlf, s=0.5, n=40)                       # slice by slice up to the plan
    assert tx_ex.pos_units("BTC") == pytest.approx(ctl.plans["BTC"].units, abs=0.002)
    assert abs(ctl.naked_usd("BTC")) < 15                                # and every slice was hedged
    assert not [o for o in tx_ex.live_orders() if o.tif == "post_only"]   # nothing rests in taker mode


def test_the_gate_takes_liquidity_only_inside_its_limits(tmp_path, clock):
    from lbot.orders import Place
    cfg = taker_cfg(tmp_path)
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg, carry=-0.004)
    ctl.basis.ema["BTC"], ctl.basis.var["BTC"], ctl.basis.last["BTC"], ctl.basis._since["BTC"] = -11, 1, -11, clock.t - 9999
    gate = ctl.tx.risk
    ok = gate.approve(Place("BTC", True, 79700.0, 0.002, 1, tif="ioc", tag="entry"))     # 37.5 bps through the bid
    assert ok.op.tif == "ioc"
    with pytest.raises(Exception, match="taker-slippage"):
        gate.approve(Place("BTC", True, 79600.0, 0.002, 2, tif="ioc", tag="entry"))      # 50 bps: too far
    with pytest.raises(Exception, match="reduce-only-wrong-way"):
        gate.approve(Place("BTC", True, 79700.0, 0.002, 3, tif="ioc", reduce_only=True, tag="exit"))  # nothing held
    (tmp_path / "STOP").write_text("")
    with pytest.raises(Exception, match="halted:stop"):
        gate.approve(Place("BTC", True, 79700.0, 0.002, 4, tif="ioc", tag="entry"))


def test_one_direction_only_and_the_level_exit(tmp_path, clock):
    cfg = make_cfg(tmp_path, profile="default", carry={"directions": [-1], "exit_below_pct_h": 0.002,
                                                       "flip_confirm_h": 24.0})
    pl = Planner(cfg)
    fb = FundingBook(12.0, clock)
    fb.update(TX, "XMR", -0.004)
    fb.update(HEDGE, "XMR", 0.0)                                     # carry +0.004: long primary would earn
    assert pl.decide("XMR", MarketPlan(), fb, clock())[1] == "direction-not-traded"
    held = MarketPlan(-1, 1000.0, -1.6, clock() - 30 * H)
    fb2 = FundingBook(12.0, clock)
    fb2.update(TX, "XMR", 0.0015)
    fb2.update(HEDGE, "XMR", 0.0)                                    # short primary earns 0.0015 < 0.002 level
    assert pl.decide("XMR", held, fb2, clock(), below_since=clock() - 10 * H)[1] == "below-unconfirmed"
    assert pl.decide("XMR", held, fb2, clock(), below_since=clock() - 25 * H) == (0, "exit")
    assert pl.decide("XMR", held, fb2, clock(), below_since=None)[1] == "hold"


def test_the_dydx_leg_gate_paper_open_testnet_and_live_closed_by_default(tmp_path):
    """Paper is open; testnet/live now go through the dYdX adapter's gate (tests/test_dydx_exchange.py has each rule):
    the default maker config is refused (taker-only adapter), and a taker config still needs live: true etc."""
    cfg = make_cfg(tmp_path, primary_env="dydx", hedge_env="mainnet")
    dncfg.check_pair_gate(cfg, "paper", False)
    for mode in ("testnet", "live"):
        with pytest.raises(EnvError, match="taker-only"):
            dncfg.check_pair_gate(cfg, mode, mode == "live")
    cfg["dn"]["entry"]["mode"] = "taker"
    with pytest.raises(EnvError, match="live trading is OFF"):
        dncfg.check_pair_gate(cfg, "live", True)
    bad = make_cfg(tmp_path)
    bad["dn"]["primary_env"] = "dydx"
    bad["dn"]["hedge_env"] = "rh_testnet"                            # real dYdX with a test hedge
    with pytest.raises(dncfg.core.ConfigError, match="both be real or both be test"):
        dncfg.validate_dn(bad)
    assert dncfg.primary_venue(cfg) == "dydx" and dncfg.primary_venue(make_cfg(tmp_path)) == "txflow"


# ------------------------------------------------------------------------------------------------ audit 8

def _place(sym, sell, px, size, cid, reduce=False):
    from lbot.orders import Place
    return Place(sym, sell, px, size, cid, tif="ioc", reduce_only=reduce, tag="exit" if reduce else "entry")


def test_the_taker_gate_applies_the_primary_books_guards(tmp_path, clock):
    """M1: spread-blowout, crossed or stale primary books stop a taker entry; an exit only on a missing, crossed or
    stale book (never on a wide one: it is reduce-only)."""
    from lbot.orders import Fill
    cfg = taker_cfg(tmp_path)
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg, carry=-0.004)
    warm_basis(ctl, clock)
    gate = ctl.tx.risk
    for g in ("spread-blowout", "book-crossed", "book-stale"):
        ctl.book_problems = lambda leg, sym, g=g: [g] if leg is ctl.tx else []
        with pytest.raises(Exception, match=f"guard:{g}"):
            gate.approve(_place("BTC", True, 79700.0, 0.002, 1))
    tx_ex.book.apply(Fill("BTC", True, 80000.0, 0.002, clock(), 9, maker=False))     # short 0.002
    ctl.exit_blockers = lambda sym: []
    ctl.book_problems = lambda leg, sym: ["spread-blowout"] if leg is ctl.tx else []
    assert gate.approve(_place("BTC", False, 80300.0, 0.002, 2, reduce=True)).op.tif == "ioc"
    ctl.book_problems = lambda leg, sym: ["book-crossed"] if leg is ctl.tx else []
    with pytest.raises(Exception, match="guard:book-crossed"):
        gate.approve(_place("BTC", False, 80300.0, 0.002, 3, reduce=True))


async def test_one_taker_ioc_per_market_in_flight(tmp_path, clock):
    """L2: the gate itself refuses a second entry/exit IOC while one is live or in the same batch."""
    cfg = taker_cfg(tmp_path)
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg, carry=-0.004)
    warm_basis(ctl, clock)
    warm_basis(ctl, clock, "ETH")
    gate = ctl.tx.risk
    first = gate.approve(_place("BTC", True, 79700.0, 0.002, 1))
    with pytest.raises(Exception, match="taker-in-flight"):
        gate.approve(_place("BTC", True, 79700.0, 0.002, 2), batch=[first])
    await tx_ex.submit([first])
    with pytest.raises(Exception, match="taker-in-flight"):
        gate.approve(_place("BTC", True, 79700.0, 0.002, 3))
    assert gate.approve(_place("ETH", True, 2390.0, 0.05, 4)).op.symbol == "ETH"


async def test_a_taker_slice_is_sized_to_the_quotes_at_the_touch_and_spaced(tmp_path, clock):
    """M3: a deep level 30 bps away no longer lets one slice take 12x the touch; taker_gap_s spaces the slices."""
    cfg = taker_cfg(tmp_path, entry={"taker_gap_s": 20.0})
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg, carry=-0.004)
    txf.books["BTC"].snapshot({"bids": [{"price": "80000.0", "size": "0.0040"}, {"price": "79760.0", "size": "1.0000"}],
                               "asks": [{"price": "80000.1", "size": "1.0000"}], "nonce": 99}, clock())
    await step(ctl, clock, txf, hlf, s=0.5, n=4)
    first = abs(tx_ex.pos_units("BTC"))
    assert 0 < first <= 0.0040 * 0.5 + 1e-9                            # half the touch, not half of 1.004 BTC
    await step(ctl, clock, txf, hlf, s=0.5, n=20)                      # 10 s: inside the gap, no second slice
    assert abs(tx_ex.pos_units("BTC")) == pytest.approx(first)
    await step(ctl, clock, txf, hlf, s=0.5, n=30)
    assert abs(tx_ex.pos_units("BTC")) > first + 1e-9


def test_the_carry_ema_starts_from_settled_history(clock):
    """M4: seeded from 336 h of settled carry, one spiky first poll no longer sets the EMA, and the sign clock comes
    from the history (an entry need not wait out entry_confirm_h after a restart)."""
    fb = FundingBook(84.0, clock)
    t0 = clock() - 336 * H
    fb.seed("XMR", [(t0 + i * H, 0.0001) for i in range(336)])
    fb.update(TX, "XMR", 0.5)                                         # a spike: dYdX pays shorts 0.5 %/h for a poll
    fb.update(HEDGE, "XMR", 0.0)
    assert abs(fb.carry("XMR")) < 0.01 and fb.seeded["XMR"] == 336
    cold = FundingBook(84.0, clock)
    cold.update(TX, "XMR", 0.5)
    cold.update(HEDGE, "XMR", 0.0)
    assert cold.carry("XMR") == pytest.approx(-0.5)                   # the old behaviour, for contrast
    fb2 = FundingBook(84.0, clock)
    fb2.seed("XMR", [(t0 + i * H, -0.0125) for i in range(336)])
    assert fb2.sign_since["XMR"] == (-1, t0) and fb2.carry("XMR") == pytest.approx(-0.0125)
    fb2.seed("XMR", [(t0, 1.0)])                                       # a second seed never overwrites
    assert fb2.carry("XMR") == pytest.approx(-0.0125)


def test_the_level_exit_runs_on_the_fast_ema_and_the_shortfall_budget(tmp_path, clock):
    """M4: paying carry (not just a smaller premium) exits sooner via the shortfall budget; the fast EMA leaves
    the slow one behind."""
    fb = FundingBook(84.0, clock, fast_tau_h=6.0)
    t0 = clock() - 200 * H
    fb.seed("XMR", [(t0 + i * H, -0.0125) for i in range(200)])        # short primary earning 0.0125 %/h
    for i in range(12):                                                # then dYdX pays longs: short pays 0.03 %/h
        clock.advance(H)
        fb.update(TX, "XMR", -0.03)
        fb.update(HEDGE, "XMR", 0.0)
    assert fb.carry_exit("XMR") > 0.02 and fb.carry("XMR") < 0.0       # fast EMA ~ +0.03 (paying), slow lagging
    cfg = make_cfg(tmp_path, profile="default", carry={"directions": [-1], "exit_below_pct_h": 0.0021,
                                                       "flip_confirm_h": 48.0, "exit_shortfall_pct": 0.096})
    pl = Planner(cfg)
    held = MarketPlan(-1, 1000.0, -1.6, clock() - 100 * H)
    since = clock() - 4 * H
    assert pl.decide("XMR", held, fb, clock(), below_since=since, shortfall=0.05)[1] == "below-unconfirmed"
    assert pl.decide("XMR", held, fb, clock(), below_since=since, shortfall=0.13) == (0, "exit")


async def test_the_controller_sums_the_shortfall_while_below_the_level(tmp_path, clock):
    cfg = taker_cfg(tmp_path, carry={"directions": [-1], "exit_below_pct_h": 0.0021, "flip_confirm_h": 48.0,
                                     "exit_shortfall_pct": 0.5})
    cfg["dn"]["plan_every_s"] = 3600.0                                 # an hour between plans counts in full
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg, carry=0.001)     # short primary pays 0.001 %/h
    for s in ctl.markets:
        ctl.plans[s] = MarketPlan(-1, 0.0, 0.0, clock() - 100 * H)
    ctl._plan(clock())
    clock.advance(H)
    ctl._plan(clock())
    assert ctl._shortfall["BTC"][0] == pytest.approx(0.0021 + 0.001, rel=0.05)    # (level - held) x 1 h


async def test_paper_iocs_deplete_the_levels_they_took(clock):
    """L5a: the mirror never shows our own fills; for eat_s the paper venue does not sell the same quote twice."""
    from lbot.dn_app import DnPaperExchange
    from lbot.orders import _mint
    from dn_fixtures import FakeFeed
    sp = {"XMR": MarketSpec("XMR", 30, 2, 2, 0.01, 0.0)}
    feed = FakeFeed(sp, clock)
    feed.books["XMR"].snapshot({"bids": [{"price": "600.00", "size": "1.00"}, {"price": "599.40", "size": "5.00"}],
                                "asks": [{"price": "600.50", "size": "5.00"}], "nonce": 1}, clock())
    ex = DnPaperExchange(feed, sp, 1000.0, 0.1, 0.1, 1.0, clock=clock, latency_taker_s=0.1, taker_fee_bps=5.0,
                         mmr_by_sym={"XMR": 0.1}, eat_s=30.0)

    async def sell(cid):
        await ex.submit([_mint(_place("XMR", True, 590.0, 0.8, cid), "t", clock())])
        clock.advance(0.2)
        ex.advance()
        return ex.fills[-1]
    a = await sell(1)
    b = await sell(2)
    assert a.price == pytest.approx(600.0) and a.size == pytest.approx(0.8)
    assert b.price == pytest.approx((0.2 * 600.0 + 0.6 * 599.4) / 0.8)    # 0.2 left at 600, then the next level
    clock.advance(31.0)
    assert (await sell(3)).price == pytest.approx(600.0)               # the quote refilled


def test_dydx_paper_liquidation_uses_the_oracle_when_it_is_worse(clock):
    """L5b: dYdX margins on its oracle; a short is measured at the higher of the mid and the oracle."""
    from lbot.dn_app import DnPaperExchange, DydxPaperExchange
    from lbot.orders import Fill
    from dn_fixtures import FakeFeed
    sp = {"XMR": MarketSpec("XMR", 30, 2, 2, 0.01, 0.0)}
    feed = FakeFeed(sp, clock)
    feed.set("XMR", 599.99, 600.01, size=5.0)
    feed.oracle = {"XMR": (612.0, clock())}                            # the book trades 2% under the oracle
    kw = dict(clock=clock, latency_taker_s=0.1, taker_fee_bps=5.0, mmr_by_sym={"XMR": 0.1})
    plain, dy = (cls(feed, sp, 600.0, 0.1, 0.1, 1.0, **kw) for cls in (DnPaperExchange, DydxPaperExchange))
    for ex in (plain, dy):
        ex.book.apply(Fill("XMR", True, 600.0, 2.0, clock(), 1, maker=False))      # short 2 XMR ($1,200, 2x)
    assert dy.liq_distance_pct("XMR") < plain.liq_distance_pct("XMR") - 1.0
    feed.oracle = {"XMR": (612.0, clock() - 600)}                      # an old oracle is not used
    assert dy.liq_distance_pct("XMR") == pytest.approx(plain.liq_distance_pct("XMR"))


def test_funding_is_not_booked_on_a_stale_rate(tmp_path, clock):
    """L5c: an hour's funding at a rate polled long ago is skipped (journaled), not booked."""
    from lbot.orders import Fill
    cfg = taker_cfg(tmp_path)
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg, carry=-0.004)
    tx_ex.book.apply(Fill("BTC", True, 80000.0, 0.01, clock(), 1, maker=False))
    ctl.fb.rate[(TX, "BTC")] = (0.01, clock() - 10_000)
    ctl._book_funding()
    assert ctl.ledger.funding_tx == 0.0
    ctl.fb.rate[(TX, "BTC")] = (0.01, clock())
    ctl._book_funding()
    assert ctl.ledger.funding_tx == pytest.approx(0.01 * 800.0 / 100.0, rel=0.01)   # short receives 0.01 %/h


def test_the_dydx_only_settings_are_refused_on_a_txflow_pair(tmp_path):
    """L3: taker entries and Lighter mainnet hedges belong to a dYdX primary; a TxFlow pair keeps the core's
    reference-symbol check for its markets."""
    with pytest.raises(dncfg.core.ConfigError, match="dYdX primary leg only"):
        make_cfg(tmp_path, entry={"mode": "taker"})
    with pytest.raises(dncfg.core.ConfigError, match="Lighter-RH"):
        make_cfg(tmp_path, hedge_env="mainnet")
    cfg = dncfg.default_config()
    cfg["_root"] = str(tmp_path)
    cfg["markets"] = ["XMR"]
    cfg["dn"]["alloc"]["max_weight"] = 1.0
    with pytest.raises(dncfg.core.ConfigError, match="no reference symbols"):
        dncfg.validate_dn(cfg)
    cfg["dn"]["primary_env"], cfg["dn"]["hedge_env"] = "dydx", "mainnet"
    dncfg.validate_dn(cfg)


async def test_a_taker_fill_in_a_wide_book_is_not_a_legging_breach(tmp_path, clock):
    """Paper run 27 Oct: the guard measured a taker fill from its own price, so the half spread it paid (24 bps on
    dYdX XMR) tripped the 15 bps legging limit 0.01 s after the fill. It now measures from the mid the fill left."""
    from lbot.orders import Fill
    cfg = taker_cfg(tmp_path)
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg, carry=-0.004)
    txf.set("BTC", 80000.0, 80800.0)                                   # a 100 bps book
    f = Fill("BTC", True, 80000.0, 0.005, clock(), 1, maker=False)       # sold at the bid: 50 bps under the mid
    tx_ex.book.apply(f)
    ctl.on_fill(ctl.tx, f)
    await ctl._legging_guard("BTC", clock())
    clock.advance(0.25)
    await ctl._legging_guard("BTC", clock())
    assert ctl.ledger.forced_flattens == 0
    txf.set("BTC", 80241.0, 81041.0)                                   # the market really ran 30 bps against us
    clock.advance(0.25)
    await ctl._legging_guard("BTC", clock())
    assert ctl.ledger.forced_flattens == 1


# ------------------------------------------------------------------------------------------------ audit 9

def test_an_indexer_error_reply_makes_the_feed_reconnect(clock):
    """N2: an `error` reply (no id) was dropped silently; it now raises, and the run loop reconnects."""
    f = DydxFeed(DYDX_ENVS["dydx"], XMR, clock=clock)
    with pytest.raises(ConnectionError, match="already subscribed"):
        f.handle({"type": "error", "message": "Invalid subscribe message: already subscribed", "connection_id": "x"})


def test_a_crossed_snapshot_drops_the_side_with_fewer_crossing_levels(clock):
    """N5: on a tie (one snapshot) the side with fewer crossing levels goes, not always the asks."""
    f = DydxFeed(DYDX_ENVS["dydx"], XMR, clock=clock, cross_hold_s=0.0)
    f.handle({"type": "subscribed", "channel": "v4_orderbook", "id": "XMR-USD",
              "contents": {"bids": [{"price": "601.00", "size": "1"}, {"price": "599.00", "size": "1"}],
                           "asks": [{"price": "600.00", "size": "1"}, {"price": "600.50", "size": "1"},
                                    {"price": "602.00", "size": "1"}]}})
    bk = f.books["XMR"]
    assert bk.best_bid == pytest.approx(599.00) and bk.best_ask == pytest.approx(600.00) and f.uncrossed == 1


async def test_the_legging_reference_is_the_mid_at_the_fill(tmp_path, clock):
    """N4: the mid read at the first guard tick could already include part of an adverse move; the fill's own mid
    is used when the venue gave one."""
    from lbot.orders import Fill
    cfg = taker_cfg(tmp_path)
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg, carry=-0.004)
    f = Fill("BTC", True, 80000.0, 0.005, clock(), 1, maker=False, mid=80400.0)
    tx_ex.book.apply(f)
    ctl.on_fill(ctl.tx, f)
    txf.set("BTC", 80113.0, 80913.0)                                   # mid already 14 bps up at the first tick
    await ctl._legging_guard("BTC", clock())
    assert ctl.naked_ref["BTC"] == pytest.approx(80400.0)
    txf.set("BTC", 80241.0, 81041.0)                                   # mid 30 bps from the fill's mid in all
    clock.advance(0.25)
    await ctl._legging_guard("BTC", clock())
    assert ctl.ledger.forced_flattens == 1


async def test_the_level_exit_clock_survives_a_restart_and_never_catches_up(tmp_path, clock):
    """N6: _below_since and the shortfall are saved with the plans; a gap between plans adds at most 2 plan steps."""
    cfg = taker_cfg(tmp_path, carry={"exit_below_pct_h": 0.0021, "flip_confirm_h": 48.0, "exit_shortfall_pct": 0.5})
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg, carry=0.001)
    for s in ctl.markets:
        ctl.plans[s] = MarketPlan(-1, 0.0, 0.0, clock() - 100 * H)
    ctl._plan(clock())
    since = ctl._below_since["BTC"]
    clock.advance(H)                                                   # an hour with no plan (a halt): capped
    ctl._plan(clock())
    step_h = 2 * cfg["dn"]["plan_every_s"] / 3600.0
    assert ctl._shortfall["BTC"][0] == pytest.approx(0.0031 * step_h, rel=0.05)
    ctl.save_state()
    ctl2, *_ = build_pair(tmp_path, clock, cfg, carry=0.001)
    assert ctl2._below_since["BTC"] == pytest.approx(since)
    assert ctl2._shortfall["BTC"][0] == pytest.approx(ctl._shortfall["BTC"][0])


async def test_a_lost_taker_ioc_does_not_block_the_market_forever(tmp_path, clock):
    """N8: an entry IOC the adapter never resolved stops new IOCs only until hedge.stale_s."""
    cfg = taker_cfg(tmp_path)
    ctl, txf, hlf, tx_ex, hl_ex = build_pair(tmp_path, clock, cfg, carry=-0.004)
    warm_basis(ctl, clock)
    gate = ctl.tx.risk
    first = gate.approve(_place("BTC", True, 79700.0, 0.002, 1))
    await tx_ex.submit([first])
    tx_ex.orders[1].active_at = 1e18                                   # never resolves
    with pytest.raises(Exception, match="taker-in-flight"):
        gate.approve(_place("BTC", True, 79700.0, 0.002, 2))
    from lbot.strategies.delta_neutral import now_busy
    assert now_busy(ctl, "BTC")
    clock.advance(float(cfg["dn"]["hedge"]["stale_s"]) + 1)
    txf.touch()
    hlf.touch()
    warm_basis(ctl, clock)
    assert not now_busy(ctl, "BTC")
    assert gate.approve(_place("BTC", True, 79700.0, 0.002, 3)).op.tif == "ioc"


# ------------------------------------------------------------------------------------------------ audit 10

async def test_a_failed_resubscribe_closes_the_socket_and_a_reconnect_clears_crossed_state(clock, monkeypatch):
    """F5: the send-failure close and the reconnect clearing, through run() with a fake socket."""
    import asyncio
    from lbot import dydx
    f = DydxFeed(DYDX_ENVS["dydx"], XMR, clock=clock, resync_s=0.0)

    class WS:
        closed = False

        async def send(self, m):
            if '"unsubscribe"' in m:
                raise ConnectionError("send failed")

        async def close(self):
            self.closed = True

        async def recv(self):
            await asyncio.sleep(0.05)
            raise ConnectionError("gone")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False
    socks = []

    def connect(*a, **k):
        if socks:
            f._stop = True
        socks.append(WS())
        return socks[-1]
    monkeypatch.setattr(dydx.websockets, "connect", connect)
    f._crossed_since["XMR"] = 1.0
    f._lt["XMR"][("bids", 1)] = 1
    await asyncio.wait_for(f.run(), 10)
    assert socks[0].closed and f._crossed_since == {} and f._lt["XMR"] == {} and f.reconnects == 1


def test_a_malformed_state_file_starts_paused_not_crashed(tmp_path, clock):
    """F3: a hand-edited shortfall entry used to raise IndexError out of the controller's constructor."""
    import json
    cfg = taker_cfg(tmp_path)
    st = tmp_path / "state"
    st.mkdir(parents=True, exist_ok=True)
    (st / "dn.json").write_text(json.dumps({"plans": {}, "below_since": {"BTC": clock()}, "shortfall": {"BTC": []}}))
    ctl, *_ = build_pair(tmp_path, clock, cfg, carry=-0.004)
    assert "unreadable" in str(ctl.pair_risk.paused)


def test_taker_mode_needs_a_hedge_stale_s_of_at_least_5_s(tmp_path):
    """F4: hedge.stale_s now also ends taker-in-flight, so a tiny value would let slices double."""
    with pytest.raises(dncfg.core.ConfigError, match="stale_s must be >= 5"):
        taker_cfg(tmp_path, hedge={"stale_s": 2.0})
