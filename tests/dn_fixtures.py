"""Offline pair harness: two fake venues (TxFlow-like and Hyperliquid-like books), PaperExchange on both, a fake
clock, and a PairController wired exactly as dn_app wires it (LegRisk on each leg, a pair RiskManager)."""
from __future__ import annotations

from pathlib import Path

from lbot.journal import Journal
from lbot.marketdata import Trade
from lbot.markets import Book, MarketSpec
from lbot.paper import PaperExchange
from lbot.risk import DayStore, RiskManager
from lbot.strategies import dn_config as dncfg
from lbot.strategies.delta_neutral import HEDGE, TX, FundingBook, Leg, PairController
from lbot.strategies.dn_risk import LegRisk

TX_SPECS = {"BTC": MarketSpec("BTC", 1, 1, 4, 0.0001, 1.0), "ETH": MarketSpec("ETH", 2, 2, 3, 0.001, 1.0),
            "SOL": MarketSpec("SOL", 13, 2, 2, 0.01, 1.0)}
HL_SPECS = {"BTC": MarketSpec("BTC", 0, 1, 5, 0.00001, 10.0), "ETH": MarketSpec("ETH", 1, 2, 4, 0.0001, 10.0),
            "SOL": MarketSpec("SOL", 5, 4, 2, 0.01, 10.0)}
# Lighter-RH's real minimums (orderBookDetails, 25 Oct): BTC 0.0002, ETH 0.005, SOL 0.1, $10 min quote
LIGHTER_SPECS = {"BTC": MarketSpec("BTC", 1, 1, 5, 0.0002, 10.0), "ETH": MarketSpec("ETH", 0, 2, 4, 0.005, 10.0),
                 "SOL": MarketSpec("SOL", 3, 3, 3, 0.1, 10.0)}
TX_PX = {"BTC": (80000.0, 80000.1), "ETH": (2400.00, 2400.01), "SOL": (100.00, 100.01)}
HL_PX = {"BTC": (80090.0, 80091.0), "ETH": (2402.6, 2402.7), "SOL": (100.11, 100.12)}   # ~ -11 bps basis


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


class FakeFeed:
    def __init__(self, specs, clock):
        self.specs = specs
        self.books = {s: Book(sp) for s, sp in specs.items()}
        self.connected = True
        self.last_msg = clock()
        self.on_trades, self.on_book = [], []
        self.clock = clock
        self._n = 0

    def set(self, sym, bid, ask, size=50.0):
        sp = self.specs[sym]
        self._n += 1
        f = lambda p: f"{p:.{sp.price_dec}f}"
        g = lambda s: f"{s:.{sp.size_dec}f}"
        self.books[sym].snapshot({"bids": [{"price": f(bid), "size": g(size)}],
                                  "asks": [{"price": f(ask), "size": g(size)}], "nonce": self._n}, self.clock())
        self.last_msg = self.clock()
        for cb in self.on_book:
            cb(sym)

    def touch(self):
        """Re-stamp every book and the feed (nothing stale)."""
        for b in self.books.values():
            b.updated = self.clock()
        self.last_msg = self.clock()


def make_cfg(tmp_path: Path, profile: str = "mechanics", **dn_over) -> dict:
    """profile "mechanics": the safety tests' world (taker hedges, $1k per venue at 3x, every market's carry
    pays): they test hedging, legging, STOP, outages, deleverage and the gate, not the planner.
    profile "default": the shipped defaults (carry first, maker-first hedges, 5x, $250 / $250, Lighter-RH)."""
    cfg = dncfg.default_config()
    cfg["_root"] = str(tmp_path)
    cfg["dn"]["entry"]["basis_warm_s"] = 0.0
    cfg["dn"]["entry"]["basis_seed_n"] = 1            # tests trade from the first tick; the seed rule has its own tests
    cfg["dn"]["plan_every_s"] = 1.0
    cfg["dn"]["carry"]["entry_confirm_h"] = 0.0
    if profile == "mechanics":
        cfg["capital_usd"] = 1000.0
        cfg["risk"].update({"max_order_usd": 750.0})
        cfg["dn"].update({"hedge_capital_usd": 1000.0, "notional_usd": 3000.0,
                          "leverage": {"txflow": 3.0, "hedge": 3.0}})
        cfg["dn"]["hedge"].update({"mode": "taker", "leverage_headroom": 1.25})
        cfg["dn"]["legging"].update({"max_s": 10.0, "max_gap_bps": 25.0})
        cfg["dn"]["entry"]["slice_usd"] = 500.0
        cfg["dn"]["carry"]["horizon_h"] = 1000.0
        cfg["dn"]["budget"]["weekly_cost_usd"] = 0.0
    for k, v in dn_over.items():
        if isinstance(v, dict):
            cfg["dn"][k] = {**cfg["dn"][k], **v}
        else:
            cfg["dn"][k] = v
    dncfg.validate_dn(cfg)
    return cfg


def build_pair(tmp_path: Path, clock: Clock, cfg: dict | None = None, carry: float = 0.002, limiter=None,
               hedge_specs: dict | None = None):
    cfg = cfg or make_cfg(tmp_path)
    HS = hedge_specs or HL_SPECS
    txf, hlf = FakeFeed(TX_SPECS, clock), FakeFeed(HS, clock)
    for s in TX_SPECS:
        txf.set(s, *TX_PX[s])
        hlf.set(s, *HL_PX[s])
    cap, hl_cap = cfg["capital_usd"], cfg["dn"]["hedge_capital_usd"]
    tx_ex = PaperExchange(txf, TX_SPECS, cap, 0.3, 0.3, 1.5, clock=clock, latency_taker_s=0.4, taker_fee_bps=4.5,
                          modify_keeps_queue=True, mmr=0.012)
    hl_ex = PaperExchange(hlf, HS, hl_cap, 0.3, 0.3, 1.5, clock=clock, latency_taker_s=0.3, taker_fee_bps=4.5,
                          mmr=0.0125)
    txf.on_trades.append(tx_ex.on_trades)
    txf.on_book.append(tx_ex.on_book)
    hlf.on_book.append(hl_ex.on_book)
    hlf.on_trades.append(hl_ex.on_trades)
    root = Path(cfg["_root"])
    tx_risk = LegRisk(dncfg.leg_risk_params(cfg, TX), cap, TX_SPECS, root, leg=TX, dn=cfg["dn"], clock=clock)
    hl_risk = LegRisk(dncfg.leg_risk_params(cfg, HEDGE), hl_cap, HS, root, leg=HEDGE, dn=cfg["dn"], clock=clock)
    pair = RiskManager(dncfg.leg_risk_params(cfg), cap + hl_cap, TX_SPECS, root,
                       day_store=DayStore(root / "state" / "day.json"), clock=clock)
    fb = FundingBook(cfg["dn"]["carry"]["tau_h"], clock, cfg["dn"]["carry"].get("exit_tau_h"))
    for s in TX_SPECS:
        fb.update(TX, s, -carry / 2)
        fb.update(HEDGE, s, carry / 2)
    j = Journal(root / "logs" / "dn-test", prefix="dn")
    mmr = {s: 0.012 for s in TX_SPECS}
    ctl = PairController(cfg, "paper", Leg(TX, tx_ex, txf, TX_SPECS, tx_risk, paper=True, mmr=mmr, venue="txflow"),
                         Leg(HEDGE, hl_ex, hlf, HS, hl_risk, paper=True, mmr={**mmr},
                             venue=dncfg.hedge_venue(cfg), limiter=limiter), j, pair, fb, clock=clock,
                         state_path=root / "state" / "dn.json")
    ctl.mono = clock                                   # heartbeats on the test clock
    return ctl, txf, hlf, tx_ex, hl_ex


def sell_through(feed, sym, price, size=10.0, tid=[0]):
    """A taker SELL at `price`: fills our resting bids at or above it (PaperExchange fill model)."""
    tid[0] += 1
    for cb in feed.on_trades:
        cb(sym, [Trade(sym, tid[0], price, size, 0, False, 1, 2)])


def buy_through(feed, sym, price, size=10.0, tid=[10_000]):
    tid[0] += 1
    for cb in feed.on_trades:
        cb(sym, [Trade(sym, tid[0], price, size, 0, True, 1, 2)])


async def tick_all(ctl):
    """One pass of both loops: the safety loop (STOP, hedges, legging), then the main loop."""
    a = await ctl.safety_tick()
    b = await ctl.tick()
    assert not (a or b), "a stage failed (see the log)"


async def step(ctl, clock, txf, hlf, s=0.5, n=1):
    for _ in range(n):
        clock.advance(s)
        txf.touch()
        hlf.touch()
        await tick_all(ctl)
