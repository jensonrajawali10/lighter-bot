"""Delta-neutral TxFlow points strategy: real TxFlow perp positions, hedged 1:1 on a second venue (Lighter on
Robinhood Chain by default, Hyperliquid as a fallback). Both legs earn their venue's points.

What it does (docs/delta-neutral.md has the why and the numbers). Objective: stay profitable, or lose as little
as possible; points come from holding open interest, plus a genuine-activity floor when one is configured.
  * CARRY FIRST: a market is held only while the funding carry (hedge funding - TxFlow funding, in the held
    direction) pays for a maker round trip over the expected holding time; it is left only when holding costs
    more than leaving. Nothing pays: nothing is held;
  * MAKER-ONLY volume: TxFlow entries and exits are post-only; each TxFlow fill is hedged by a post-only order
    at the hedge venue's touch, escalated to an IOC only after hedge.maker_wait_s or a hedge.maker_max_adverse_bps
    move, within a daily taker cap;
  * DOWNSIDE CAPS: weekly net-cost budget (breach -> hold-only), pair daily loss stop, per-leg leverage
    (dn.leverage, up to each venue's max), AUTO-DELEVERAGE of both legs before either nears liquidation,
    a collateral-imbalance alert (transfers stay manual), legging cap;
  * every order is journalled with its reason (carry, rebalance, deleverage, activity floor, risk).

Who decides what: this script places, hedges, cancels and checks every order, deterministically. LLM agents
only read its status and journal (tools/dn_status.py) and propose config diffs; Jenson approves them.

Safety, in order of precedence (each is enforced in code, see tests/test_dn_*.py):
  STOP file      cancel every resting order on both venues, send nothing else, and say loudly what stays open
  pair loss      combined equity of both legs fell risk.daily_loss_usd since 00:00 UTC: cancel, flatten pairwise
  legging        a naked leg above legging.tolerance_usd for legging.max_s (or a legging.max_gap_bps move):
                 flatten the excess with a reduce-only IOC, then no entries for legging.cooldown_s
  deleverage     either leg's liquidation distance under T = move_k x the realised 1 h move: trim BOTH legs of
                 every held market by one factor (maker first; IOCs if it keeps shrinking); entries stop where the
                 projected distance would fall under T x entry_headroom
  outage         a venue's book or account data stale: no new orders there (no TxFlow orders at all while the
                 hedge venue is down); one venue down outage.flatten_after_min: flatten the reachable leg, pause
  gate           every order passes LegRisk.approve (core caps per leg + pair rules); adapters accept nothing else
  budget         Lighter's 60 requests/min: non-urgent sends leave dn.hedge_limits.reserve for hedges and cancels

Two loops (PairController.run): a fast SAFETY loop (STOP, hedging, legging guard, stuck cancels; woken by every
fill) and the MAIN loop (planning, TxFlow orders, liquidation/outage guards, loss halt, tuning). A loop that
fails 5 ticks in a row cancels every resting order and stops the bot for the supervisor to restart.

Self-improvement (docs/delta-neutral.md section 10): loop 1, cost self-tuning inside hard bounds, lives in
dn_tuning.py and runs here when dn.tuning.enabled; loops 2 (weekly points, human-approved) and 3 (hourly
compliance monitor) are outside the bot (tools/dn_weekly.py, tools/dn_status.py).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .. import alerts
from ..exchange import Exchange, OpResult
from ..journal import Journal
from ..markets import MarketSpec
from ..orders import Cancel, CancelAll, Fill, LiveOrder, Modify, Op, Place, Veto
from ..risk import RiskManager
from ..suspend import Gap, SuspendDetector
from . import dn_config
from .dn_config import hedge_fees, leg_risk_params, leverage, pair_notional, turnover
from .dn_risk import FLATTEN_FILE, LegRisk
from .dn_tuning import Sample, Tuner

log = logging.getLogger("lbot.dn")
TX, HEDGE = "txflow", "hedge"
# Entry blockers that also cancel a resting TxFlow order. The others (a fill being hedged, the basis drifting
# out of its band) only stop NEW orders and modifies: cancelling on every partial fill would churn.
HARD_BLOCKERS = {"txflow-down", "hedge-down", "legging-cooldown", "exiting", "hold-only", "funding-stale",
                 "hedge-no-book",
                 "hedge-book", "hedge-spread", "hedge-leverage", "liq-headroom", "delever", "event-leverage",
                 "volguard"}


def now_busy(ctl, sym: str) -> bool:
    """A primary-leg IOC of ours is still on the adapter's books (taker mode sends one at a time); one older than
    hedge.stale_s is the adapter's problem, not a reason to stop forever (audit 9, N8)."""
    old = ctl.clock() - float(ctl.d["hedge"]["stale_s"])
    return any(o.tif == "ioc" and o.tag in ("entry", "exit") and o.created >= old
               for o in ctl.tx.exchange.live_orders(sym))


def sgn(x: float) -> int:
    return 1 if x > 0 else (-1 if x < 0 else 0)


# ------------------------------------------------------------------------------------------------ data

class FundingBook:
    """Latest funding per venue and market, in PERCENT PER HOUR (+ = longs pay), and the carry EMA.

    carry(sym) = hedge funding - TxFlow funding: what a long-TxFlow / short-hedge pair earns per hour, in %.
    The EMA is time-weighted (tau `carry.tau_h`) so poll spacing does not matter. An optional faster EMA
    (`carry.exit_tau_h`) times the level exit, which on the slow one lagged by days (audit 8, M4); `seed`
    starts both from the venues' settled hourly history instead of the first poll."""

    GAP_S = 7200.0         # a sample later than this after the previous one is a GAP (a laptop sleep), not a poll:
                           # the EMA does not move for it (a 40 h sleep once jumped the carry EMA with one poll)

    def __init__(self, tau_h: float, clock: Callable[[], float], fast_tau_h: float | None = None):
        self.tau = tau_h * 3600.0
        self.fast_tau = float(fast_tau_h) * 3600.0 if fast_tau_h else None
        self.clock = clock
        self.rate: dict[tuple[str, str], tuple[float, float]] = {}      # (venue, sym) -> (pct_h, at)
        self.ema: dict[str, float] = {}
        self._ema_t: dict[str, float] = {}
        self.fast: dict[str, float] = {}
        self.sign_since: dict[str, tuple[int, float]] = {}
        self.seeded: dict[str, int] = {}                 # sym -> hours of history the EMAs started from

    def _step(self, sym: str, c: float, now: float) -> None:
        if sym not in self.ema:
            self.ema[sym], self._ema_t[sym] = c, now
            self.fast[sym] = c
        else:
            dt = max(0.0, now - self._ema_t[sym])
            if dt > self.GAP_S:
                dt = 0.0
            a = 1.0 - math.exp(-dt / self.tau) if self.tau > 0 else 1.0
            self.ema[sym] += a * (c - self.ema[sym])
            if self.fast_tau:
                f = 1.0 - math.exp(-dt / self.fast_tau)
                self.fast[sym] = self.fast.get(sym, c) + f * (c - self.fast.get(sym, c))
            self._ema_t[sym] = now
        s = sgn(self.ema[sym])
        if s and self.sign_since.get(sym, (0, 0.0))[0] != s:
            self.sign_since[sym] = (s, now)

    def forget(self, sym: str) -> None:
        """Drop a market's EMAs so `seed` can start them again from settled history (after a long stall)."""
        for d in (self.ema, self._ema_t, self.fast, self.sign_since, self.seeded):
            d.pop(sym, None)

    def update(self, venue: str, sym: str, pct_h: float, at: float | None = None) -> None:
        self.rate[(venue, sym)] = (pct_h, self.clock() if at is None else at)
        c = self.carry_now(sym)
        if c is not None:
            self._step(sym, c, self.clock())

    def seed(self, sym: str, rows: list[tuple[float, float]]) -> None:
        """Start the EMAs (and the sign clock) from settled hourly carry [(ts, %/h)], oldest first, so the slow
        EMA is a trailing mean from the first minute (one spiky first poll no longer sets it; audit 8, M4). Live
        polls continue from the last row. The venues' latest rates stay unset: funding-stale holds until a poll."""
        if sym in self.ema or not rows:
            return
        for t, c in rows:
            self._step(sym, float(c), float(t))
        self.seeded[sym] = len(rows)

    def carry_exit(self, sym: str) -> float | None:
        """The carry the level exit is timed on: the fast EMA when carry.exit_tau_h is set, else the slow one."""
        return self.fast.get(sym) if self.fast_tau else self.ema.get(sym)

    def get(self, venue: str, sym: str) -> float | None:
        r = self.rate.get((venue, sym))
        return r[0] if r else None

    def age(self, sym: str) -> float:
        ts = [self.rate[(v, sym)][1] for v in (TX, HEDGE) if (v, sym) in self.rate]
        return self.clock() - min(ts) if len(ts) == 2 else 1e9

    def carry_now(self, sym: str) -> float | None:
        a, b = self.get(TX, sym), self.get(HEDGE, sym)
        return None if a is None or b is None else b - a

    def carry(self, sym: str) -> float | None:
        return self.ema.get(sym)

    def dump(self) -> dict:
        return {"ema": self.ema, "ema_t": self._ema_t, "fast": self.fast,
                "sign_since": {s: list(v) for s, v in self.sign_since.items()}}

    def restore(self, d: dict, max_age_s: float = 2 * 3600) -> None:
        """A restart keeps the carry EMA and its sign clocks (audit-4 L9) when they are recent."""
        now = self.clock()
        for s, t in (d.get("ema_t") or {}).items():
            if now - float(t) < max_age_s and s in (d.get("ema") or {}):
                self.ema[s], self._ema_t[s] = float(d["ema"][s]), float(t)
                self.fast[s] = float((d.get("fast") or {}).get(s, self.ema[s]))
                if s in (d.get("sign_since") or {}):
                    sg, since = d["sign_since"][s]
                    self.sign_since[s] = (int(sg), float(since))


class BasisEMA:
    """TxFlow mid / hedge mid - 1, in bps, and its EMA. On 25 Oct both venues' prices sat a steady ~10-13 bps
    apart on all three markets (a quote-currency effect), so trading checks the basis against its own average,
    never against zero."""

    def __init__(self, tau_s: float, warm_s: float, clock: Callable[[], float], seed_n: int = 5):
        # seed_n in-spread samples before the EMA exists: it starts at their MEDIAN, never at one post-restart sample
        self.tau, self.warm_s, self.clock, self.seed_n = tau_s, warm_s, clock, max(1, int(seed_n))
        self._pend: dict[str, list[float]] = {}
        self._pend_t: dict[str, float] = {}
        self.ema: dict[str, float] = {}
        self.var: dict[str, float] = {}                  # EMA variance of last - ema (basis timing)
        self.last: dict[str, float] = {}
        self._t: dict[str, float] = {}
        self._since: dict[str, float] = {}

    def observe(self, sym: str, tx_mid: float, hl_mid: float) -> None:
        b = (tx_mid / hl_mid - 1.0) * 1e4
        now = self.clock()
        self.last[sym] = b
        if sym not in self.ema:
            pend = self._pend.setdefault(sym, [])
            self._pend_t.setdefault(sym, now)
            pend.append(b)
            if len(pend) < self.seed_n:
                return
            med = sorted(pend)[len(pend) // 2]
            self.ema[sym], self._t[sym], self._since[sym], self.var[sym] = med, now, self._pend_t[sym], 0.0
            self._pend.pop(sym, None)
            return
        dt = max(0.0, now - self._t[sym])
        a = 1.0 - math.exp(-dt / self.tau)
        d = b - self.ema[sym]
        self.ema[sym] += a * d
        self.var[sym] = (1 - a) * (self.var[sym] + a * d * d)
        self._t[sym] = now

    def warm(self, sym: str) -> bool:
        return sym in self._since and self.clock() - self._since[sym] >= self.warm_s

    def dev(self, sym: str) -> float | None:
        if sym not in self.ema:
            return None
        return self.last[sym] - self.ema[sym]

    def sd(self, sym: str) -> float | None:
        v = self.var.get(sym)
        return None if v is None else math.sqrt(max(v, 0.0))


class MoveTracker:
    """Realised 1 h move per market: (high - low) of the mid over the last 60 minutes, in % of the mid. Kept as
    one (low, high) per minute, so memory is fixed and a quiet feed changes nothing."""

    def __init__(self, clock: Callable[[], float]):
        self.clock = clock
        self.bars: dict[str, deque] = {}            # sym -> deque[(minute, lo, hi)]
        self.first: dict[str, float] = {}

    def observe(self, sym: str, mid: float) -> None:
        now = self.clock()
        m = int(now // 60)
        q = self.bars.setdefault(sym, deque(maxlen=90))
        self.first.setdefault(sym, now)
        if q and q[-1][0] == m:
            _, lo, hi = q[-1]
            q[-1] = (m, min(lo, mid), max(hi, mid))
        else:
            q.append((m, mid, mid))

    def warm_min(self, sym: str) -> float:
        return (self.clock() - self.first[sym]) / 60.0 if sym in self.first else 0.0

    def range_pct(self, sym: str) -> float | None:
        q = self.bars.get(sym)
        if not q:
            return None
        m0 = int(self.clock() // 60) - 59
        rows = [(lo, hi) for m, lo, hi in q if m >= m0]
        if not rows:
            return None
        lo, hi = min(r[0] for r in rows), max(r[1] for r in rows)
        return (hi - lo) / ((hi + lo) / 2) * 100.0 if hi > 0 else None


class DepthEMA:
    """The thinner side of the hedge book within `within_bps` of the mid, USD, as an EMA (tau minutes)."""

    def __init__(self, within_bps: float, tau_min: float, clock: Callable[[], float]):
        self.within, self.tau, self.clock = within_bps, tau_min * 60.0, clock
        self.ema: dict[str, float] = {}
        self._t: dict[str, float] = {}

    def observe(self, sym: str, book) -> None:
        b, a = book.depth_usd(self.within)
        v = min(b, a)
        if v <= 0:
            return
        now = self.clock()
        if sym not in self.ema:
            self.ema[sym], self._t[sym] = v, now
            return
        k = 1.0 - math.exp(-max(0.0, now - self._t[sym]) / self.tau)
        self.ema[sym] += k * (v - self.ema[sym])
        self._t[sym] = now


# ------------------------------------------------------------------------------------------------ planner

def clamp_weights(raw: dict[str, float], lo: float, hi: float) -> dict[str, float]:
    """Normalise raw scores to weights in [lo, hi] that sum to 1 (raw all zero -> equal weights)."""
    n = len(raw)
    tot = sum(max(v, 0.0) for v in raw.values())
    w = {s: (max(v, 0.0) / tot if tot > 0 else 1.0 / n) for s, v in raw.items()}
    fixed: dict[str, float] = {}
    for _ in range(2 * n + 1):
        free = {s: v for s, v in w.items() if s not in fixed}
        if not free:
            break
        mass = 1.0 - sum(fixed.values())
        ftot = sum(free.values())
        scaled = {s: (v / ftot * mass if ftot > 0 else mass / len(free)) for s, v in free.items()}
        # pin the ones above the cap first (that frees mass for the rest), then the ones below the floor
        over = [s for s, v in scaled.items() if v > hi + 1e-12]
        under = [s for s, v in scaled.items() if v < lo - 1e-12]
        if not over and not under:
            return {**fixed, **scaled}
        for s in (over or under):
            fixed[s] = hi if over else lo
        w = {**fixed, **{s: scaled[s] for s in free if s not in fixed}}
    return {**fixed, **{s: v for s, v in w.items() if s not in fixed}}


@dataclass
class MarketPlan:
    dir: int = 0                      # +1 long TxFlow / short hedge, -1 the reverse, 0 none yet
    usd: float = 0.0                  # target |TxFlow notional|
    units: float = 0.0                # signed TxFlow units to reach (set when the target changes)
    changed_at: float = 0.0           # last time this market's target changed (min hold counts from here)


class Planner:
    """Pure: carry + current plans -> new plans. CARRY FIRST (orchestrator, 25 Oct): a market is held only while
    its funding carry pays for a maker round trip over the expected holding time; nothing pays -> nothing is held.
    No volume or points input exists here on purpose.

      enter   carry in the better direction, net of a round trip amortised over carry.horizon_h, is >= 0
              (after carry.entry_confirm_h of that sign)
      exit    the held direction's carry is below -(one-way exit cost / carry.exit_horizon_h): holding would cost
              more than leaving; confirmed for carry.flip_confirm_h and past the min hold. If the other direction
              then pays, a later plan enters it (a flip is an exit + an entry, each justified on its own)
      size    eligible markets share dn.notional_usd by net carry (alloc.min/max_weight among the eligible);
              a held market is only resized UP into free room, never churned down while it still pays; a
              resize up is an entry for the extra notional, so it needs the entry bar too (paper 28 Oct)
    """

    def __init__(self, cfg: dict):
        d = cfg["dn"]
        self.markets = list(cfg["markets"])
        self.alloc = d["alloc"]
        self.carry_p = d["carry"]
        self.turn = turnover(cfg)
        self.one_way_pct = one_way_cost_bps(cfg) / 100.0
        self.horizon_h = float(self.carry_p["horizon_h"])

    def net_rate(self, carry_dir: float) -> float:
        """%/h left after amortising a full round trip (enter + exit, both legs) over the holding horizon."""
        return carry_dir - 2.0 * self.one_way_pct / self.horizon_h

    def exit_threshold(self) -> float:
        return -self.one_way_pct / float(self.carry_p["exit_horizon_h"])

    def decide(self, sym: str, cur: MarketPlan, fb: FundingBook, now: float,
               below_since: float | None = None, shortfall: float = 0.0) -> tuple[int, str]:
        c = fb.carry(sym)
        if c is None:
            return cur.dir, "no-carry"
        best = 1 if c >= 0 else -1
        s, since = fb.sign_since.get(sym, (0, now))
        if cur.dir == 0:
            if best not in self.carry_p.get("directions", [1, -1]):
                return 0, "direction-not-traded"
            if self.net_rate(abs(c)) - float(self.carry_p.get("entry_margin_pct_h") or 0.0) < 0:
                return 0, "carry-too-small"
            if cur.changed_at and now - cur.changed_at < self.carry_p.get("reentry_cooldown_h", 0.0) * 3600:
                return 0, "reentry-cooldown"
            if s != best or now - since < self.carry_p["entry_confirm_h"] * 3600:
                return 0, "entry-unconfirmed"
            return best, "enter"
        held = c * cur.dir
        below = self.carry_p.get("exit_below_pct_h")
        fast = fb.carry_exit(sym)
        if below is not None and below_since is not None and fast is not None and fast * cur.dir < float(below):
            # the premium collapsed: out once it has stayed below the level flip_confirm_h, or sooner once the
            # carry given up under the level (%·h) reaches exit_shortfall_pct (paying, not just earning less, gets
            # there sooner; audit 8, M4), past the min hold
            budget = self.carry_p.get("exit_shortfall_pct")
            if now - below_since < self.carry_p["flip_confirm_h"] * 3600 and (budget is None
                                                                               or shortfall < float(budget)):
                return cur.dir, "below-unconfirmed"
            if now - cur.changed_at < self.turn["min_hold_h"] * 3600:
                return cur.dir, "exit-min-hold"
            return 0, "exit"
        if held >= self.exit_threshold():
            return cur.dir, "hold"
        if s == cur.dir or now - since < self.carry_p["flip_confirm_h"] * 3600:
            return cur.dir, "exit-unconfirmed"
        if now - cur.changed_at < self.turn["min_hold_h"] * 3600:
            return cur.dir, "exit-min-hold"
        return 0, "exit"

    def weights(self, dirs: dict[str, int], fb: FundingBook,
                cost_adj: dict[str, float] | None = None) -> dict[str, float]:
        """Weights among the markets with a direction; others get 0. cost_adj (loop 1, %/h) is each market's
        measured trading cost relative to the others, subtracted from its net carry."""
        live = [s for s in self.markets if dirs.get(s)]
        if not live:
            return {s: 0.0 for s in self.markets}
        hi = self.alloc["max_weight"]
        if self.alloc["mode"] == "equal":
            w = {s: min(hi, 1.0 / len(live)) for s in live}
        else:
            score = {s: max(self.net_rate((fb.carry(s) or 0.0) * dirs[s]) - (cost_adj or {}).get(s, 0.0), 0.0)
                     for s in live}
            if self.alloc["mode"] == "best":
                b = max(live, key=lambda s: score[s])
                w = {b: hi}
            elif len(live) * hi < 1.0:                     # too few markets to place it all: each gets the cap
                w = {s: hi for s in live}
            else:
                w = clamp_weights(score, min(self.alloc["min_weight"], 1.0 / len(live)), hi)
        return {s: w.get(s, 0.0) for s in self.markets}

    def plan(self, plans: dict[str, MarketPlan], fb: FundingBook, total_usd: float, now: float,
             last_rebalance: float | None, mids: dict[str, float], cost_adj: dict[str, float] | None = None,
             hold_only: bool = False, cap_usd: dict[str, float] | None = None,
             below_since: dict[str, float | None] | None = None,
             shortfall: dict[str, float] | None = None) -> tuple[dict[str, MarketPlan], list[str], bool]:
        """Returns (new plans, reasons, rebalanced). Hold-only (budget or taker cap hit): exits only. cap_usd: most
        notional one market may get (the hedge book's depth cap)."""
        cap_usd = cap_usd or {}
        reasons: list[str] = []
        dirs, why = {}, {}
        for s in self.markets:
            dirs[s], why[s] = self.decide(s, plans[s], fb, now, (below_since or {}).get(s), (shortfall or {}).get(s, 0.0))
            if hold_only and why[s] == "enter":
                dirs[s], why[s] = 0, "hold-only"
        w = self.weights(dirs, fb, cost_adj)
        every = self.turn["rebalance_every_h"]
        due = last_rebalance is None or (every is not None and now - last_rebalance >= every * 3600)
        out = {s: MarketPlan(p.dir, p.usd, p.units, p.changed_at) for s, p in plans.items()}
        held = sum(p.usd for p in out.values() if p.dir)
        rebalanced = False
        for s in self.markets:
            p, mid = out[s], mids.get(s)
            if not mid:
                continue
            if why[s] == "exit":
                held -= p.usd
                out[s] = MarketPlan(0, 0.0, 0.0, now)
                reasons.append(f"{s}:exit (carry {fb.carry(s):+.5f}%/h)")
                continue
            if why[s] == "enter":
                want = min(total_usd * w[s], max(total_usd - held, 0.0), cap_usd.get(s, math.inf))
                if want >= self.alloc["rebalance_min_usd"]:
                    out[s] = MarketPlan(dirs[s], want, dirs[s] * want / mid, now)
                    held += want
                    reasons.append(f"{s}:enter->{'L' if dirs[s] > 0 else 'S'}${want:.0f}")
                continue
            # a resize up pays a new entry on the extra notional: only while the held carry clears the entry bar
            # (the daily rebalance grew an activity-floor $200 SOL to $1,410 at a carry under it; paper 28 Oct)
            pays = self.net_rate((fb.carry(s) or 0.0) * p.dir) - float(self.carry_p.get("entry_margin_pct_h")
                                                                      or 0.0) >= 0
            if p.dir and pays and due and not hold_only and now - p.changed_at >= self.turn["min_hold_h"] * 3600:
                room = max(total_usd - held, 0.0)
                want = min(total_usd * w[s], p.usd + room, max(cap_usd.get(s, math.inf), p.usd))
                if want - p.usd >= self.alloc["rebalance_min_usd"]:       # only UP, into free room
                    held += want - p.usd
                    out[s] = MarketPlan(p.dir, want, p.dir * want / mid, now)
                    reasons.append(f"{s}:resize->${want:.0f}")
                    rebalanced = True
            if why[s] not in ("hold", "no-carry") and not (why[s] == "carry-too-small" and not p.dir):
                reasons.append(f"{s}:{why[s]}")
        if held > total_usd * 1.05:                                # caps shrank (equity fell) past a 5% band
            k = total_usd / held
            for s, p in out.items():
                if p.dir and mids.get(s):
                    out[s] = MarketPlan(p.dir, p.usd * k, p.units * k, p.changed_at)   # min hold keeps running
            reasons.append(f"scaled to cap x{k:.2f}")
        return out, reasons, due and (rebalanced or last_rebalance is None)


def one_way_cost_bps(cfg: dict) -> float:
    """Planning cost of moving $1 of notional one way on BOTH legs: TxFlow maker + the expected hedge cost
    (maker, with hedge_taker_share of fills escalated to a taker IOC + slippage) + legging. Hedge fees are the
    hedge venue's (Lighter Standard 0/0, Hyperliquid 1.5/4.5) unless costs_bps overrides them."""
    d = cfg["dn"]
    c = d["costs_bps"]
    mk, tk = hedge_fees(cfg)
    share = float(c.get("hedge_taker_share", 1.0)) if d["hedge"].get("mode") == "maker_first" else 1.0
    hedge = share * (tk + c["hedge_slip"]) + (1 - share) * mk
    primary = c["tx_maker"] if c.get("primary") is None else float(c["primary"])
    return primary + hedge + c["legging"]


# ------------------------------------------------------------------------------------------------ legs

@dataclass
class Leg:
    name: str                          # "txflow" | "hedge"
    exchange: Exchange
    feed: object                       # books, specs (LighterFeed surface)
    specs: dict[str, MarketSpec]
    risk: LegRisk
    paper: bool = False
    mmr: dict = field(default_factory=dict)   # maintenance margin per market (projections; paper liquidation)
    venue: str = "txflow"              # txflow | lighter | hyperliquid: price rules and the request budget
    limiter: object = None             # Lighter: the account's 60/min SlidingWindow (every send counts)
    funding_paid: float = 0.0          # paper: funding booked by the ledger (live: inside exchange equity)
    breaches: deque = field(default_factory=lambda: deque(maxlen=20))
    down_since: float | None = None

    def book(self, sym: str):
        return self.feed.books[sym]

    def mid(self, sym: str) -> float | None:
        return self.feed.books[sym].mid

    def equity(self) -> float | None:
        e = self.exchange.equity()
        return None if e is None else e + (self.funding_paid if self.paper else 0.0)

    def gross(self, markets) -> float:
        return sum(abs(self.exchange.pos_units(s)) * (self.mid(s) or 0.0) for s in markets)

    def px(self, sym: str, raw: float, up: bool) -> float:
        """A limit price on this venue's price grid, rounded up or down (Hyperliquid: 5 significant figures)."""
        sp = self.specs[sym]
        if self.venue == "hyperliquid":
            from ..hyperliquid import round_px
            return round_px(raw, sp.size_dec, up=up)
        return sp.ceil_px(raw) if up else sp.floor_px(raw)


class LegView:
    """RiskView for one leg (what the core gate reads)."""

    def __init__(self, ctl: "PairController", leg: Leg):
        self.ctl, self.leg = ctl, leg

    def now(self) -> float:
        return self.ctl.clock()

    def fair(self, sym: str) -> float | None:
        return self.leg.mid(sym)

    def touch(self, sym: str, sell: bool) -> float | None:
        bk = self.leg.book(sym)
        return bk.best_bid if sell else bk.best_ask

    def mark(self, sym: str) -> float | None:
        return self.leg.mid(sym)

    def pos_units(self, sym: str) -> float:
        return self.leg.exchange.pos_units(sym)

    def live_orders(self, sym: str | None = None) -> list[LiveOrder]:
        return self.leg.exchange.live_orders(sym)

    def equity(self) -> float | None:
        return self.leg.equity()

    def liq_distance_pct(self, sym: str) -> float | None:
        return self.leg.exchange.liq_distance_pct(sym)

    def guard_reasons(self, sym: str) -> list[str]:
        return self.ctl.book_problems(self.leg, sym)

    def order(self, cid: int) -> LiveOrder | None:
        return self.leg.exchange.order(cid)


class PairRiskView:
    """RiskView over both legs for the pair-level RiskManager (daily loss, pause, rebase)."""

    def __init__(self, ctl: "PairController"):
        self.ctl = ctl

    def now(self):
        return self.ctl.clock()

    def fair(self, sym):
        return None

    def mark(self, sym):
        return None

    def pos_units(self, sym):
        return abs(self.ctl.tx.exchange.pos_units(sym)) + abs(self.ctl.hl.exchange.pos_units(sym))

    def live_orders(self, sym=None):
        return self.ctl.tx.exchange.live_orders(sym) + self.ctl.hl.exchange.live_orders(sym)

    def equity(self):
        return self.ctl.pair_equity()

    def liq_distance_pct(self, sym):
        return None

    def guard_reasons(self, sym):
        return []

    def order(self, cid):
        return None


# ------------------------------------------------------------------------------------------------ ledger

def epoch_start(t: float) -> float:
    """TxFlow points epochs run Monday 00:00 UTC to Monday 00:00 UTC."""
    d = datetime.fromtimestamp(t, timezone.utc)
    midnight = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.timestamp() - d.weekday() * 86400


@dataclass
class Ledger:
    """Points inputs and costs, per epoch. Points themselves are TxFlow's secret; we record what feeds them
    (volume, open interest, activity, fees, TVL) and what they cost."""
    epoch: float = 0.0
    tx_volume: float = 0.0
    tx_maker_volume: float = 0.0
    tx_fees: float = 0.0
    tx_fills: int = 0
    hl_volume: float = 0.0
    hl_fees: float = 0.0
    hl_fills: int = 0
    funding_tx: float = 0.0            # + = received
    funding_hl: float = 0.0
    legging_cost: float = 0.0          # hedge price vs the TxFlow fills it hedged, net of the basis EMA
    oi_usd_h: float = 0.0              # integral of |TxFlow notional| over time (USD x hours)
    hl_oi_usd_h: float = 0.0           # the same on the hedge venue (Lighter-RH points count it too)
    tvl_usd_h: float = 0.0             # integral of TxFlow equity over time
    hours: float = 0.0
    hours_in_market: float = 0.0
    forced_flattens: int = 0
    maker_edge_usd: float = 0.0        # maker fills vs the mid at the fill (the spread we earned)
    maker_hedge_usd: float = 0.0       # hedge notional filled as maker / as taker (the taker cap counts the latter)
    taker_hedge_usd: float = 0.0
    delever_events: int = 0            # auto-deleverage trims started, and how many had to go taker
    delever_taker_events: int = 0
    delever_cost_usd: float = 0.0      # fees + legging booked while a trim ran (already inside cost_usd)
    delever_usd: float = 0.0           # TxFlow notional trimmed
    worst_liq_tx: float | None = None  # lowest liquidation distance seen this epoch, % (None: never held)
    worst_liq_hl: float | None = None
    activity_trades: int = 0           # plan changes made by the activity floor
    start_equity: float | None = None  # pair equity when the epoch began (transfers adjust it via `rebase`)
    pnl_usd: float = 0.0               # pair equity now - start_equity: the scorecard's net P&L
    days_traded: set = field(default_factory=set)

    def as_dict(self) -> dict:
        d = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in self.__dict__.items() if k != "days_traded"}
        d["days_traded"] = sorted(self.days_traded)
        d["avg_oi_usd"] = round(self.oi_usd_h / self.hours, 2) if self.hours else 0.0
        d["avg_hl_oi_usd"] = round(self.hl_oi_usd_h / self.hours, 2) if self.hours else 0.0
        d["cost_usd"] = round(self.tx_fees + self.hl_fees + self.legging_cost - self.funding_tx - self.funding_hl, 4)
        d["funding_usd"] = round(self.funding_tx + self.funding_hl, 4)
        return d


# ------------------------------------------------------------------------------------------------ controller

@dataclass
class TxPiece:
    """A TxFlow fill not yet hedged (FIFO per market): feeds the legging cost and the tuner's samples."""
    units: float               # signed
    px: float
    fee: float                 # USD, for these units
    t: float
    wait_s: float | None       # order placed -> filled
    arm: float                 # entry.offset_ticks in force
    ref_hl: float | None = None   # the HEDGE venue's mid when this primary fill happened: the decision-time price


class PairController:
    def __init__(self, cfg: dict, mode: str, tx: Leg, hl: Leg, journal: Journal, pair_risk: RiskManager,
                 funding: FundingBook, clock: Callable[[], float] = time.time, state_path: Path | None = None,
                 tuning_path: Path | None = None, account: str | None = None, hedge_account: str | None = None,
                 volguard=None):
        self.cfg, self.mode, self.tx, self.hl, self.journal = cfg, mode, tx, hl, journal
        self.d = cfg["dn"]
        self.markets = list(cfg["markets"])
        self.clock = clock
        self.fb = funding
        e = self.d["entry"]
        self.basis = BasisEMA(e["basis_tau_s"], e["basis_warm_s"], clock, e.get("basis_seed_n", 5))
        self.moves = MoveTracker(clock)
        self.depth = DepthEMA(self.d["depth"]["within_bps"], self.d["depth"]["tau_min"], clock)
        self.lev = {TX: leverage(cfg, TX), HEDGE: leverage(cfg, HEDGE)}
        self.hedge_lev_cap = leg_risk_params(cfg, HEDGE)["leverage_cap"]     # dn.leverage.hedge x headroom
        self.hedge_account = str(hedge_account) if hedge_account is not None else None
        self.vg = volguard                           # lbot/volguard.py (shared core): pre-event pair advice
        self.why: dict[str, str] = {s: "" for s in self.markets}             # the reason behind each market's orders
        self.delever: dict | None = None             # an auto-deleverage in progress (see _delever_guard)
        self._delever_at = -1e18
        self.leg_collateral: dict[str, dict] = {}    # leg -> its active single-leg collateral alert
        self._leg_coll_said: dict[str, float] = {}
        self.collateral: dict | None = None          # the active collateral-imbalance alert
        self._collateral_said = -1e18
        self.activity_at = -1e18                     # last plan change made by the activity floor
        self._activity_short_said = -1e18
        self._act_last: dict[str, tuple[str, float]] = {}   # sym -> ("in"|"out", when): no cycling
        self._depth_at = 0.0
        self._budget_skip_said = 0.0
        self._below_since: dict[str, float | None] = {}   # held carry below carry.exit_below_pct_h since
        self._shortfall: dict[str, tuple[float, float]] = {}  # sym -> (carry given up under the level, %·h; at)
        self._last_take: dict[str, float] = {}           # sym -> last taker IOC sent (entry.taker_gap_s)
        self._fill_mid: dict[str, tuple[float, float]] = {}   # sym -> (mid at the last primary fill, when)
        self._loss_seen: float | None = None             # pair loss past the limit since (dn.loss_confirm_s)
        self._basis_wait: dict[tuple[str, int], float] = {}   # (sym, order sign) -> waiting for a timed basis since
        self.hedge_fail: dict[str, tuple[int, float]] = {}   # sym -> (venue refusals in a row, retry not before)
        self._delever_last_ratio = 1e9                   # worst distance / T when the last trim finished
        self._down_trim_said = 0.0
        self._calendar_said = 0.0
        self.planner = Planner(cfg)
        self.tuner = Tuner(self.d, enabled=bool(self.d["tuning"]["enabled"]), clock=clock, journal=journal,
                           state_path=tuning_path)
        self.plans = {s: MarketPlan() for s in self.markets}
        self.last_plan = 0.0
        self.last_rebalance: float | None = None
        self.pair_risk = pair_risk
        pair_risk.view = PairRiskView(self)
        for leg in (tx, hl):
            leg.risk.view = LegView(self, leg)
            leg.risk.pair = self
        self.account = account.lower() if account else None    # testnet/live: our TxFlow account (self-trade check)
        self.work: dict[str, int | None] = {s: None for s in self.markets}       # resting TxFlow order per market
        self.placed: dict[int, tuple[float, float]] = {}                           # cid -> (placed at, offset arm)
        self.hedge_cid: dict[str, int | None] = {s: None for s in self.markets}  # Hyperliquid IOC in flight
        self.mhedge: dict[str, int | None] = {s: None for s in self.markets}     # resting maker hedge
        self.hold_only: dict | None = None             # {"reason", "until"}: no entries/increases until then
        self.taker_day: list = ["", 0.0]               # [UTC day, taker hedge notional that day]
        self.hedge_at: dict[str, float] = {s: 0.0 for s in self.markets}
        self.hedge_touch: dict[int, float] = {}                                    # hedge cid -> touch at send
        self._stale_hedge_logged: set[int] = set()
        self.unwind_cid: dict[tuple[str, str], int | None] = {}
        self._unwind_busy: set[tuple[str, str]] = set()           # an unwind send is being awaited (audit-2 N3)
        self.unwind_at: dict[tuple[str, str], float] = {}
        self._send_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.mono: Callable[[], float] = time.monotonic   # heartbeats: a wall-clock jump is not a stall
        self.beat: dict[str, float] = {"safety": self.mono(), "main": self.mono()}
        # one SuspendDetector per loop (lbot/suspend.py): each loop measures ITS OWN gap on the wall and monotonic
        # clocks, so a whole-process freeze (sleep, RAM stall) is seen by both and is never mistaken for a stuck loop
        st = self.d["stall"]
        self.sus = {name: SuspendDetector(float(per), float(st["threshold_s"]), wall=lambda: self.clock(),
                                          mono=lambda: self.mono())
                    for name, per in (("safety", self.d["safety_tick_s"]), ("main", self.d["tick_s"]))}
        self.pending_gap: dict | None = None             # a stall seen, not yet reconciled: nothing new is placed
        self._gap_done_wall = -1e18                      # wall time the last stall's reconcile finished
        self.on_gap_reseed: Callable | None = None       # async (gap_s): re-seed the carry EMAs (dn_app)
        self.stalls = 0
        self._alert_at: dict[str, float] = {}
        self._flatten_req: str | None = None             # flatten requested in code (flatten_on_exit)
        self.flatten_file_seen = False
        self.flatten_done = False
        self._flatten_alert_at = -1e18
        self._restored_down: dict[str, float] = {}
        self._stall_logged = 0.0
        self.naked_since: dict[str, float | None] = {s: None for s in self.markets}
        self.naked_ref: dict[str, float | None] = {s: None for s in self.markets}
        self.cooldown_until = 0.0
        self.exit_all = False                           # console `exit` / loss halt: targets 0 until `resume`
        self.urgent_flatten = False                      # outage flatten (paused until `resume`)
        self.flattening = False                          # main loop: a flatten is in progress (hedges reduce only)
        self.stopped = False                             # STOP handled (cancels sent)
        self.disabled: set[str] = set()
        self.ledger = Ledger(epoch=epoch_start(clock()))
        self.ledgers: list[dict] = []
        self.pieces: dict[str, deque[TxPiece]] = {s: deque() for s in self.markets}
        self._cid = int(clock() * 1000) * 100
        self._last_tick = clock()
        self._last_status = 0.0
        self._last_ledger_write = 0.0
        self._funding_hour: int | None = None
        self._vetoes: dict[str, float] = {}
        self._was_loss_halted = False
        self.wake = asyncio.Event()
        self.state_path = state_path
        self.errors = 0
        self.fatal: str | None = None
        self._stop_req = False
        self._closing = False
        tx.exchange.on_fill = lambda f: self.on_fill(tx, f)
        hl.exchange.on_fill = lambda f: self.on_fill(hl, f)
        self._load_state()

    # ------------------------------------------------------------------ ids, state
    def next_cid(self) -> int:
        self._cid = max(self._cid + 1, int(self.clock() * 1000) * 100)
        return self._cid

    def _load_state(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            d = json.loads(self.state_path.read_text(encoding="utf-8"))
            for s, p in (d.get("plans") or {}).items():
                if s in self.plans:
                    self.plans[s] = MarketPlan(int(p["dir"]), float(p["usd"]), float(p["units"]), float(p["changed_at"]))
            self.last_rebalance = d.get("last_rebalance")
            self.cooldown_until = float(d.get("cooldown_until", 0.0))
            self.exit_all = bool(d.get("exit_all", False))
            self.disabled = set(d.get("disabled") or [])
            self.hold_only = d.get("hold_only")
            self.taker_day = list(d.get("taker_day") or ["", 0.0])
            self.activity_at = float(d.get("activity_at", -1e18))
            self.fb.restore(d.get("funding") or {})
            self._act_last = {k: (str(v[0]), float(v[1])) for k, v in (d.get("act_last") or {}).items()}
            # the level exit's clock and shortfall survive a restart, which used to postpone the exit (audit 9, N6).
            # Kept at any age: after a long downtime the carry EMA is re-seeded from settled history (seed_h), so if
            # the premium is still under the level the exit is due at once, and if it recovered the clock clears at
            # the first plan (audit 10, F2)
            self._below_since = {k: float(v) for k, v in (d.get("below_since") or {}).items() if v and k in self.plans}
            self._shortfall = {k: (float(v[0]), self.clock()) for k, v in (d.get("shortfall") or {}).items()
                               if k in self._below_since}
            self.why.update({k: str(v) for k, v in (d.get("why") or {}).items() if k in self.why})
            self._restored_down = {k: float(v) for k, v in (d.get("down_since") or {}).items()
                                   if v and self.clock() - float(v) < 2 * 3600}   # older: stale (audit-3 L2)
            L = d.get("ledger") or {}
            if L.get("epoch") == self.ledger.epoch:         # same points epoch: keep counting (audit-2 N9)
                for k, v in L.items():
                    if k == "days_traded":
                        self.ledger.days_traded = set(v)
                    elif hasattr(self.ledger, k) and k not in ("avg_oi_usd", "cost_usd"):
                        setattr(self.ledger, k, v)
            if d.get("paused"):                          # a kill / STOP / outage pause survives a restart
                self.pair_risk.paused = str(d["paused"])
                self.pair_risk.flatten = bool(d.get("flatten", False))
            log.info("dn state restored from %s: %s paused=%s", self.state_path,
                     {s: p.__dict__ for s, p in self.plans.items()}, self.pair_risk.paused)
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            log.exception("dn state file unreadable: starting from the venues' positions, PAUSED")
            self.pair_risk.paused = "dn state file unreadable: check positions, then `resume`"

    def save_state(self) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"plans": {s: p.__dict__ for s, p in self.plans.items()},
                                       "last_rebalance": self.last_rebalance, "cooldown_until": self.cooldown_until,
                                       "exit_all": self.exit_all, "disabled": sorted(self.disabled),
                                       "paused": self.pair_risk.paused, "flatten": self.pair_risk.flatten,
                                       "down_since": {l.name: l.down_since for l in (self.tx, self.hl)},
                                       "hold_only": self.hold_only, "taker_day": self.taker_day,
                                       "activity_at": self.activity_at, "funding": self.fb.dump(),
                                       "act_last": self._act_last, "why": self.why,
                                       "below_since": self._below_since, "shortfall": self._shortfall,
                                       "ledger": self.ledger.as_dict()}),
                           encoding="utf-8")
            for i in range(3):                           # Windows: a reader can hold the file for a moment
                try:
                    tmp.replace(self.state_path)
                    break
                except PermissionError:
                    if i == 2:
                        raise
                    time.sleep(0.05)
        except OSError:
            log.exception("could not persist dn state")

    def sync_plans_to_positions(self) -> None:
        """At start: the venues' positions are the truth. A market held in the opposite direction to the saved
        plan (or with no plan) adopts the held direction; min hold restarts from now."""
        now = self.clock()
        for s in self.markets:
            u = self.tx.exchange.pos_units(s)
            p = self.plans[s]
            if u and sgn(u) != p.dir:
                mid = self.tx.mid(s) or 0.0
                self.plans[s] = MarketPlan(sgn(u), abs(u) * mid, u, now)
                log.warning("dn: %s held %+.6f on TxFlow; plan adopts it", s, u)

    # ------------------------------------------------------------------ pair views (PairView for LegRisk)
    def net_units(self, sym: str) -> float:
        """As if every hedge we have working (an IOC in flight, a resting maker hedge, incl. one being cancelled)
        filled: a second hedge that would overshoot is refused by the gate."""
        mk = self.maker_hedge(sym)
        mku = 0.0 if mk is None else (-mk.size if mk.is_ask else mk.size)
        return (self.tx.exchange.pos_units(sym) + self.hl.exchange.pos_units(sym) + self._hedge_inflight_units(sym)
                + mku)

    def maker_hedge(self, sym: str) -> LiveOrder | None:
        """The resting maker hedge, unless it has been 'cancelling' longer than hedge.ghost_s: then the cancel's
        answer was lost (a dropped socket, a cancel of an order already gone) and it is reported once and ignored,
        so a ghost can block neither hedging nor the legging guard (audit-4 H1). If it does still fill, the pair is
        over-hedged by at most that order, and the next hedge takes it back."""
        cid = self.mhedge.get(sym)
        o = self.hl.exchange.order(cid) if cid is not None else None
        if cid is not None and o is None:
            self.mhedge[sym] = None
        if o is not None and o.status == "cancelling":
            since = o.cancel_at if o.cancel_at else o.modified
            if self.clock() - since > self.d["hedge"]["ghost_s"]:
                if cid not in self._stale_hedge_logged:
                    self._stale_hedge_logged.add(cid)
                    log.critical("maker hedge %s on %s still 'cancelling' after %.0f s: treating it as gone", cid,
                                 sym, self.clock() - since)
                    self.journal.write("ghost_hedge", sym=sym, cid=cid)
                self.mhedge[sym] = None
                return None
        return o

    def _live_hedge(self, sym: str) -> LiveOrder | None:
        """The in-flight hedge IOC, unless it has been 'in flight' implausibly long (an IOC never rests): then it
        is reported once and ignored, so a ghost order cannot block hedging forever (audit H2)."""
        cid = self.hedge_cid.get(sym)
        o = self.hl.exchange.order(cid) if cid is not None else None
        if o is None:
            return None
        if self.clock() - self.hedge_at[sym] > self.d["hedge"]["stale_s"]:
            if cid not in self._stale_hedge_logged:
                self._stale_hedge_logged.add(cid)
                log.critical("hedge %s on %s still 'in flight' after %.0f s: ignoring it; check the venue", cid, sym,
                             self.clock() - self.hedge_at[sym])
                self.journal.write("stale_hedge", sym=sym, cid=cid)
            return None
        return o

    def _hedge_inflight_units(self, sym: str) -> float:
        o = self._live_hedge(sym)
        if o is None:
            return 0.0
        return -o.size if o.is_ask else o.size

    def venue_up(self, leg: Leg) -> bool:
        return leg.down_since is None

    def unwind_live(self, leg: Leg, sym: str) -> bool:
        key = (leg.name, sym)
        if key in self._unwind_busy:
            return True
        cid = self.unwind_cid.get(key)
        if cid is None or leg.exchange.order(cid) is None:
            return False
        age = self.clock() - self.unwind_at.get(key, self.clock())
        if age > self.d["hedge"]["stale_s"]:            # an IOC never rests: a lost answer must not block (audit-3)
            if cid not in self._stale_hedge_logged:
                self._stale_hedge_logged.add(cid)
                log.critical("unwind %s on %s %s still 'in flight' after %.0f s: ignoring it", cid, leg.name, sym, age)
                self.journal.write("stale_unwind", leg=leg.name, sym=sym, cid=cid)
            return False
        return True

    def hedge_busy(self, sym: str) -> bool:
        if self._live_hedge(sym) is not None:
            return True
        unsettled = getattr(self.hl.exchange, "unsettled", None)
        return bool(unsettled and unsettled(sym))

    def tx_unsettled(self, sym: str) -> bool:
        fn = getattr(self.tx.exchange, "unsettled", None)
        return bool(fn and fn(sym))

    def min_usd(self, leg: Leg, sym: str, mid: float | None = None) -> float:
        """The smallest order this venue takes for `sym`, USD: hedge.min_usd, the venue's min quote, and its min
        base size at the mid with 5% to spare (Lighter-RH BTC: 0.0002 = about $16; audit 5, M2)."""
        sp = leg.specs[sym]
        mid = mid or leg.mid(sym) or 0.0
        return max(float(self.d["hedge"]["min_usd"]), sp.min_quote, 1.05 * sp.min_base * mid)

    def venue_min_usd(self, leg: Leg, sym: str) -> float:
        """The venue's own minimum order, USD, without our padding: below it a position is dust no venue trades."""
        sp = leg.specs[sym]
        return max(sp.min_quote, sp.min_base * (leg.mid(sym) or 0.0))

    def tol(self, sym: str) -> float:
        """Net delta below this is not a naked leg: legging.tolerance_usd, or the hedge venue's minimum order when
        that is larger (a residual the venue would refuse to trade cannot be hedged, so it must not count)."""
        return max(float(self.d["legging"]["tolerance_usd"]), self.min_usd(self.hl, sym))

    def naked_usd(self, sym: str) -> float:
        mid = self.hl.mid(sym) or self.tx.mid(sym) or 0.0
        return abs(self.tx.exchange.pos_units(sym) + self.hl.exchange.pos_units(sym)) * mid

    def leg_gross(self, leg: Leg) -> float:
        return leg.gross(self.markets)

    # ------------------------------------------------------------------ liquidation distance, deleverage threshold
    def advice(self):
        """The volatility guard's pre-event pair advice (None outside an event window, or with no guard)."""
        if self.vg is None:
            return None
        try:
            return self.vg.pair_advice(self.clock())
        except Exception:  # noqa: BLE001 - advice is optional; a broken calendar must not stop the bot
            log.exception("volguard pair_advice failed: ignoring it")
            return None

    def vg_reasons(self, sym: str) -> list[str]:
        """The volatility guard's blocks for `sym` ("event:CPI", "window:us-open", "vol:range", ...): no new
        entries, flips or rebalances while any holds. Off by default (docs/volatility.md); never closes anything."""
        if self.vg is None:
            return []
        try:
            return list(self.vg.reasons(sym, self.clock()))
        except Exception:  # noqa: BLE001
            log.exception("volguard reasons failed: ignoring it")
            return []

    def threshold_pct(self, sym: str) -> float:
        """T: the liquidation distance below which both legs get trimmed. move_k x the market's realised 1 h move
        (until warm_min of prices are in: default_move_pct), within [min_pct, max_pct]. Ahead of a scheduled event
        (volguard pair advice) T / adl_scale: trims start earlier, before the realised move has caught up."""
        dl = self.d["deleverage"]
        mv = self.moves.range_pct(sym) if self.moves.warm_min(sym) >= dl["warm_min"] else None
        mv = max(mv or 0.0, 0.0) if mv is not None else float(dl["default_move_pct"])
        t = max(dl["move_k"] * mv, dl["min_pct"])
        adv = self.advice()
        if adv is not None and 0 < adv.adl_scale <= 1:
            t /= adv.adl_scale
        return min(t, dl["max_pct"])

    def proj_liq_pct(self, leg: Leg, sym: str, add_usd: float) -> float | None:
        """The leg's liquidation distance for `sym` after adding `add_usd` of notional there, cross margin:
        (equity - sum mmr_i x notional_i) / notional_sym. When the venue reports a distance for the held market,
        its implied maintenance is used instead of the configured rates."""
        eq = leg.equity()
        mid = leg.mid(sym)
        if eq is None or eq <= 0 or not mid:
            return None
        n_sym = abs(leg.exchange.pos_units(sym)) * mid
        ld = leg.exchange.liq_distance_pct(sym)
        if ld is not None and n_sym > 0 and ld < 50.0:   # a far (or capped: paper says 100%) distance tells nothing
            mm = max(0.0, eq - ld / 100.0 * n_sym)           # about maintenance: use the configured rates then
        else:
            mm = sum(abs(leg.exchange.pos_units(s)) * (leg.mid(s) or 0.0) * leg.mmr.get(s, 0.012) for s in self.markets)
        mm += add_usd * leg.mmr.get(sym, 0.012)
        tot = n_sym + add_usd
        return None if tot <= 0 else (eq - mm) / tot * 100.0

    def free_pct(self, leg: Leg) -> float | None:
        """Free margin at the bot's own leverage: (equity - gross / leverage) / equity, %."""
        eq = leg.equity()
        if eq is None or eq <= 0:
            return None
        return (eq - leg.gross(self.markets) / self.lev[leg.name]) / eq * 100.0

    def hedge_room_ok(self, sym: str, add_usd: float) -> str | None:
        eq = self.hl.equity()
        if eq is None or eq <= 0:
            return "no-equity"
        if (self.leg_gross(self.hl) + add_usd) / eq > self.hedge_lev_cap + 1e-9:
            return "leverage"
        ld = self.proj_liq_pct(self.hl, sym, add_usd)
        if ld is not None and ld < self.threshold_pct(sym) * self.d["deleverage"]["urgent_frac"]:
            return "liq-distance"         # refused: the legging guard unwinds the TxFlow fill instead
        return None

    def entry_blockers(self, sym: str, units: float) -> list[str]:
        out = []
        if not self.venue_up(self.tx):
            out.append("txflow-down")
        if not self.venue_up(self.hl):
            out.append("hedge-down")
        if self.clock() < self.cooldown_until:
            out.append("legging-cooldown")
        if self.exit_all or self.urgent_flatten or self.flattening or self._closing:
            out.append("exiting")
        if self.hold_only:
            out.append("hold-only")
        if self.fb.age(sym) > self.d["funding"]["stale_s"]:
            out.append("funding-stale")
        if not self.basis.warm(sym):
            out.append("basis-cold")
        else:
            out += self.basis_blockers(sym, units)
        if self.naked_usd(sym) > self.tol(sym):
            out.append("naked-leg")
        if self.hedge_busy(sym):
            out.append("hedge-in-flight")
        if self.tx_unsettled(sym):
            out.append("txflow-unsettled")             # a TxFlow send's outcome is unknown: wait for the adapter
        bk = self.hl.book(sym)
        mid = bk.mid
        if mid is None:
            out.append("hedge-no-book")
        else:
            if self.book_problems(self.hl, sym):
                out.append("hedge-book")
            sp = bk.spread_bps
            if sp is not None and sp > self.d["hedge"]["max_spread_bps"]:
                out.append("hedge-spread")                  # a hedge IOC could not fill within its limit (audit M2)
            eq = self.hl.equity()
            gross = self.leg_gross(self.hl) + abs(units) * mid
            if eq is None or eq <= 0 or gross / eq > self.lev[HEDGE] + 1e-9:
                out.append("hedge-leverage")
            # neither leg may end up closer to liquidation than T x entry_headroom (margin does not net across
            # the venues, so each leg is projected on its own)
            floor = self.threshold_pct(sym) * self.d["deleverage"]["entry_headroom"]
            for leg in (self.tx, self.hl):
                ld = self.proj_liq_pct(leg, sym, abs(units) * (leg.mid(sym) or mid))
                if ld is None or ld < floor:
                    out.append("liq-headroom")
                    break
        if self.delever:
            out.append("delever")
        if self.vg_reasons(sym):                         # the shared guard blocks new risk (exits are untouched)
            out.append("volguard")
        adv = self.advice()
        if adv is not None:                              # ahead of an event: no new risk above lev x leverage_scale
            for leg in (self.tx, self.hl):
                eq, m = leg.equity(), leg.mid(sym) or mid
                if not eq or eq <= 0 or not m or \
                        (leg.gross(self.markets) + abs(units) * m) / eq > self.lev[leg.name] * adv.leverage_scale:
                    out.append("event-leverage")
                    break
        return out

    def basis_blockers(self, sym: str, units: float) -> list[str]:
        """The basis check for a TxFlow order of `units` (signed: + buys). Band rule (entry.basis_k null): the basis
        within basis_band_bps of its mean. Timing (basis_k = k): at least k rolling std in the order's favour (a buy
        when TxFlow is cheap vs its mean: dev <= -k sd), never further than 3 x the band (a stale book is not an
        edge), and after basis_max_wait_min of waiting the band rule again, so timing can delay an order but never
        hold it back for long."""
        e = self.d["entry"]
        dev = self.basis.dev(sym)
        if dev is None:
            return ["basis-off"]
        k = e.get("basis_k")
        if k is None:
            return ["basis-off"] if abs(dev) > e["basis_band_bps"] else []
        if abs(dev) > 3 * e["basis_band_bps"]:
            return ["basis-off"]
        now = self.clock()
        key = (sym, sgn(units))
        sd = self.basis.sd(sym) or 0.0
        if sgn(units) * dev <= -float(k) * sd:
            self._basis_wait.pop(key, None)
            return []
        since = self._basis_wait.setdefault(key, now)
        if now - since >= float(e["basis_max_wait_min"]) * 60 and abs(dev) <= e["basis_band_bps"]:
            return []
        return ["basis-wait"]

    def exit_blockers(self, sym: str) -> list[str]:
        out = []
        if not self.venue_up(self.tx):
            out.append("txflow-down")
        if not self.venue_up(self.hl):
            out.append("hedge-down")
        if self.naked_usd(sym) > self.tol(sym):
            out.append("naked-leg")
        if self.hedge_busy(sym):
            out.append("hedge-in-flight")
        if self.tx_unsettled(sym):
            out.append("txflow-unsettled")
        sp = self.hl.book(sym).spread_bps
        if sp is not None and sp > self.d["hedge"]["max_spread_bps"]:
            out.append("hedge-spread")
        return out

    def book_problems(self, leg: Leg, sym: str) -> list[str]:
        bk = leg.book(sym)
        out = []
        if not bk.ready:
            out.append("book-not-ready")
            return out
        if self.clock() - bk.updated > self.d["outage"]["book_stale_s"]:
            out.append("book-stale")
        if not self.venue_up(leg):
            out.append(f"{leg.name}-down")
        if bk.crossed:
            out.append("book-crossed")
        sp = bk.spread_bps
        if sp is not None and sp > self.cfg["risk"]["max_spread_bps"]:
            out.append("spread-blowout")
        return out

    # ------------------------------------------------------------------ equity
    def pair_equity(self) -> float | None:
        a, b = self.tx.equity(), self.hl.equity()
        return None if a is None or b is None else a + b

    # ------------------------------------------------------------------ fills
    def on_fill(self, leg: Leg, f: Fill) -> None:
        now = self.clock()
        self._roll_epoch(now)
        L = self.ledger
        notional = f.price * f.size
        signed = -f.size if f.is_ask else f.size
        if f.maker and f.mid:                            # the spread a maker fill earned against the mid
            L.maker_edge_usd += f.size * ((f.mid - f.price) if not f.is_ask else (f.price - f.mid))
        if leg is self.tx:
            if f.mid:
                self._fill_mid[f.symbol] = (f.mid, now)   # the legging guard's reference in taker mode
            L.tx_volume += notional
            L.tx_fees += f.fee_usd
            L.tx_fills += 1
            if f.maker:
                L.tx_maker_volume += notional
            L.days_traded.add(datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d"))
            placed = self.placed.get(f.cid)                 # the arm in force when the order was PRICED (N8b)
            self._add_piece(f.symbol, TxPiece(signed, f.price, f.fee_usd, now,
                                              None if placed is None else now - placed[0],
                                              self.d["entry"]["offset_ticks"] if placed is None else placed[1],
                                              self.hl.mid(f.symbol)))
        else:
            L.hl_volume += notional
            L.hl_fees += f.fee_usd
            L.hl_fills += 1
            if f.maker:
                L.maker_hedge_usd += notional
            else:
                L.taker_hedge_usd += notional
            self._hedged(f, signed, now)
        self.journal.write("fill", leg=leg.name, sym=f.symbol, side="sell" if f.is_ask else "buy", px=f.price,
                           sz=f.size, fee=round(f.fee_usd, 6), maker=f.maker, cid=f.cid,
                           pos=leg.exchange.pos_units(f.symbol), mid=getattr(f, "mid", None),
                           **(self._quote(f.symbol) if leg is self.tx else {}))
        self.wake.set()

    def basis_max_spread_bps(self) -> float:
        """A primary book wider than this is not a price: its mid stays out of the basis EMA (risk.max_spread_bps, else 50)."""
        return float(self.cfg["risk"].get("max_spread_bps") or 50.0)

    def _quote(self, sym: str) -> dict:
        """The primary book's best bid, best ask and (dYdX) last polled oracle, and the hedge venue's mid: what a cost
        reconciliation needs and the old journals did not record."""
        bk = self.tx.book(sym)
        o = getattr(self.tx.feed, "oracle", {}).get(sym)
        return {"bid": bk.best_bid, "ask": bk.best_ask, "oracle": None if not o else o[0],
                "oracle_age_s": None if not o else round(self.clock() - o[1], 1), "hl_mid": self.hl.mid(sym)}

    def _add_piece(self, sym: str, p: TxPiece) -> None:
        """A TxFlow fill against older unhedged fills of the other sign nets with them first (no hedge needed)."""
        q = self.pieces[sym]
        while q and p.units and sgn(q[0].units) != sgn(p.units):
            head = q[0]
            take = min(abs(head.units), abs(p.units))
            frac_h, frac_p = take / abs(head.units), take / abs(p.units)
            head_fee, p_fee = head.fee * frac_h, p.fee * frac_p
            head.units -= sgn(head.units) * take
            head.fee -= head_fee
            p.units -= sgn(p.units) * take
            p.fee -= p_fee
            if abs(head.units) < 1e-12:
                q.popleft()
        if abs(p.units) > 1e-12:
            q.append(p)

    def _hedged(self, f: Fill, signed: float, now: float) -> None:
        """A hedge fill covers the oldest unhedged TxFlow fills of the other sign: book the legging cost (hedge
        price vs the TxFlow price at the basis EMA) and give the tuner one cost sample."""
        q = self.pieces[f.symbol]
        left = abs(signed)
        b = self.basis.ema.get(f.symbol, 0.0)
        cost = tx_fee = notional = 0.0
        first_t = waits = arm = None
        while q and left > 1e-12 and sgn(q[0].units) != sgn(signed):
            head = q[0]
            take = min(abs(head.units), left)
            # legging = the hedge price against the hedge venue's own mid at the moment the primary leg filled. The
            # basis EMA is only the fallback (no mid then): a wide book pulled it to -115 bps and credited ~$12 per
            # $1,000 that never happened (soak recon, XMR paper 9 Nov)
            fair_hl = head.ref_hl if head.ref_hl else head.px / (1 + b / 1e4)
            cost += take * (fair_hl - f.price) if f.is_ask else take * (f.price - fair_hl)
            share = take / abs(head.units)
            tx_fee += head.fee * share
            head.fee -= head.fee * share
            notional += take * f.price
            first_t = head.t if first_t is None else first_t
            arm = head.arm if arm is None else arm
            if head.wait_s is not None:
                waits = (waits or []) + [head.wait_s]
            head.units -= sgn(head.units) * take
            left -= take
            if abs(head.units) < 1e-12:
                q.popleft()
        if notional <= 0:
            return                                       # an unwind or a closing hedge with nothing to match
        self.ledger.legging_cost += cost
        touch = None if f.maker else self.hedge_touch.get(f.cid)   # IOC fills only (a maker fill has no slip)
        slip = None
        if touch:
            slip = (touch - f.price) / touch * 1e4 if f.is_ask else (f.price - touch) / touch * 1e4
        hl_fee = f.fee_usd * (notional / (f.price * f.size)) if f.size else 0.0
        self.tuner.observe(Sample(now, f.symbol, notional, tx_fee + hl_fee + cost, now - first_t, slip,
                                  sum(waits) / len(waits) if waits else None, arm))

    def unhedged_vwap(self, sym: str, sign: int) -> float | None:
        u = c = 0.0
        for p in self.pieces[sym]:
            if sgn(p.units) == sign:
                u += abs(p.units)
                c += abs(p.units) * p.px
        return c / u if u else None

    def on_tape(self, sym: str, trades: list) -> None:
        """Testnet/live: a public TxFlow trade with OUR account on both sides would be a self-trade (TxFlow
        Points Terms 3.1). The gate is built so it cannot happen; if it ever does, stop adding risk and say so."""
        if not self.account:
            return
        for t in trades:
            a, b = str(getattr(t, "ask_account", "")).lower(), str(getattr(t, "bid_account", "")).lower()
            if a == b == self.account:
                log.critical("SELF-TRADE on TxFlow %s (trade %s): pausing", sym, getattr(t, "trade_id", "?"))
                self.journal.write("self_trade", sym=sym, trade=getattr(t, "trade_id", None),
                                   px=getattr(t, "price", None), sz=getattr(t, "size", None))
                self.pair_risk.paused = "self-trade seen on TxFlow: investigate, then `resume`"
                self.save_state()

    def on_tape_hedge(self, sym: str, trades: list) -> None:
        """The same check on the hedge venue's tape (Lighter: account indexes). The two legs trade on separate
        venues, so they can never trade with each other; each venue is checked on its own."""
        if not self.hedge_account:
            return
        for t in trades:
            a, b = str(getattr(t, "ask_account", "")), str(getattr(t, "bid_account", ""))
            if a == b == self.hedge_account:
                log.critical("SELF-TRADE on the hedge venue %s (trade %s): pausing", sym, getattr(t, "trade_id", "?"))
                self.journal.write("self_trade", leg=HEDGE, sym=sym, trade=getattr(t, "trade_id", None),
                                   px=getattr(t, "price", None), sz=getattr(t, "size", None))
                self.pair_risk.paused = "self-trade seen on the hedge venue: investigate, then `resume`"
                self.save_state()

    # ------------------------------------------------------------------ order plumbing
    def _veto_note(self, leg: Leg, op: Op, v: Veto) -> None:
        key = f"{leg.name}:{getattr(op, 'symbol', '')}:{v.reason}"
        now = self.clock()
        if now - self._vetoes.get(key, 0.0) > 60:
            self._vetoes[key] = now
            log.info("veto %s %s %s", leg.name, getattr(op, "tag", type(op).__name__), v.reason)
            self.journal.write("veto", leg=leg.name, op=type(op).__name__, sym=getattr(op, "symbol", None),
                               tag=getattr(op, "tag", None), reason=v.reason)

    def _lock_for(self, leg: Leg, sym: str) -> asyncio.Lock:
        k = (leg.name, sym)
        if k not in self._send_locks:
            self._send_locks[k] = asyncio.Lock()
        return self._send_locks[k]

    async def send(self, leg: Leg, ops: list[Op], why: str | None = None,
                   urgent: bool | None = None) -> list[OpResult | None]:
        """Approve each op (vetoes are logged and skipped), submit the approved ones in one batch.
        Returns one result per op (None = vetoed, or no request budget). Places and modifies of one market on one
        leg are sent one batch at a time, so a second order is approved only after the first is on the adapter's
        books (the gate can then see it for self-cross; audit 2). Once the bot is closing, only cancels, hedges and
        unwinds go. `why` is journalled with every order: each trade carries its carry/rebalance/risk reason."""
        syms = sorted({op.symbol for op in ops if isinstance(op, (Place, Modify))})
        locks = [self._lock_for(leg, s) for s in syms]
        for lk in locks:
            await lk.acquire()
        try:
            return await self._send_locked(leg, ops, why, urgent)
        finally:
            for lk in reversed(locks):
                lk.release()

    async def _budget_ok(self, leg: Leg, approved: list, urgent: bool | None = None) -> bool:
        """Lighter Standard: 60 requests a minute for everything on the account. Urgent sends (IOCs, cancels) may
        use the last dn.hedge_limits.reserve of it and wait up to 2 s; everything else leaves the reserve alone
        and simply waits for a later tick."""
        lim = leg.limiter
        if lim is None:
            return True
        hl = self.d["hedge_limits"]
        n = len(approved) if hl["count"] == "tx" else 1
        if urgent is None:
            urgent = any(isinstance(a.op, (Cancel, CancelAll)) or getattr(a.op, "tif", None) == "ioc"
                         for a in approved)
        if lim.try_acquire(n, 0 if urgent else int(hl["reserve"])):
            return True
        if urgent and await lim.acquire(n, 0, max_wait=1.0):    # < the adapter's 2 s approval age
            return True
        now = self.clock()
        if now - self._budget_skip_said > 30:
            self._budget_skip_said = now
            log.warning("%s request budget: %d/%d used in the last minute; %s send deferred", leg.name, lim.used(),
                        lim.limit, "an URGENT" if urgent else "a routine")
            self.journal.write("budget_wait", leg=leg.name, used=lim.used(), urgent=urgent)
        return False

    async def _send_locked(self, leg: Leg, ops: list[Op], why: str | None = None,
                           urgent: bool | None = None) -> list[OpResult | None]:
        approved, idx = [], []
        for i, op in enumerate(ops):
            if self._closing and isinstance(op, (Place, Modify)) and getattr(op, "tag", None) not in ("hedge", "unwind"):
                continue
            try:
                approved.append(leg.risk.approve(op, approved))
                idx.append(i)
            except Veto as v:
                self._veto_note(leg, op, v)
        out: list[OpResult | None] = [None] * len(ops)
        if not approved:
            return out
        if not await self._budget_ok(leg, approved, urgent):
            return out
        try:
            rep = await leg.exchange.submit(approved)
        except Exception:  # noqa: BLE001 - one failed send must not kill the loop
            log.exception("%s submit failed", leg.name)
            self.errors += 1
            return out
        if rep.rate_limited:
            leg.breaches.append(self.clock())
            n = sum(1 for t in leg.breaches if self.clock() - t < 600)
            leg.risk.note_rate_breach(n)
            if leg.limiter is not None:
                leg.limiter.note_breach()                 # the venue said 429: back off the whole budget
        for i, r in zip(idx, rep.results):
            out[i] = r
            op = ops[i]
            if isinstance(op, (Place, Modify)):
                self.journal.write("order", leg=leg.name, op=type(op).__name__, sym=op.symbol,
                                   tag=getattr(op, "tag", None), side="sell" if op.is_ask else "buy",
                                   px=op.price, sz=op.size, cid=op.cid, ok=r.ok, detail=r.detail,
                                   reduce_only=getattr(op, "reduce_only", None), tif=getattr(op, "tif", None),
                                   why=why or self.why.get(op.symbol) or None)
        return out

    async def cancel_all(self, why: str) -> None:
        for leg in (self.tx, self.hl):
            if leg.exchange.live_orders():
                await self.send(leg, [CancelAll(None)])
        for s in self.markets:
            self.work[s] = None
        self.journal.write("cancel_all", why=why)

    # ------------------------------------------------------------------ the loops
    async def run(self) -> None:
        """Two loops. The SAFETY loop (every safety_tick_s, and at once after any fill) only protects the pair:
        STOP, hedging, the legging guard and stuck cancels. The MAIN loop plans and places TxFlow orders. A slow
        TxFlow send in the main loop therefore never delays a hedge or the STOP check (audit M4). A loop whose
        ticks keep failing cancels every resting order and stops the bot, so the supervisor restarts it (M1)."""
        safety = asyncio.create_task(self._loop("safety", self.safety_tick, self.d["safety_tick_s"], self.wake),
                                     name="dn-safety")
        try:
            await self._loop("main", self.tick, self.d["tick_s"], None)
        finally:
            self._stop_req = True
            self.wake.set()
            try:
                await asyncio.wait_for(asyncio.shield(safety), 12.0)   # finish an in-flight send (audit-3 L3)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                pass
            safety.cancel()
            await asyncio.gather(safety, return_exceptions=True)

    async def _loop(self, name: str, fn, period: float, wake: asyncio.Event | None) -> None:
        consecutive = 0
        while not self._stop_req:
            if wake is not None:
                try:
                    await asyncio.wait_for(wake.wait(), timeout=period)
                except asyncio.TimeoutError:
                    pass
                wake.clear()
            else:
                await asyncio.sleep(period)
            if self._stop_req:
                break
            failed = await fn()
            consecutive = consecutive + 1 if failed else 0
            if consecutive >= 5:
                self.fatal = f"{name} loop failed 5 ticks in a row"
                log.critical("FATAL: %s: cancelling every resting order and stopping (the supervisor restarts)",
                             self.fatal)
                self._alert("crit", "fatal", f"FATAL: {self.fatal}: orders cancelled, the bot stops")
                try:
                    await self.cancel_all(self.fatal)
                except Exception:  # noqa: BLE001
                    log.exception("emergency cancel failed")
                self.request_stop()
                break

    async def _stage(self, name: str, fn, *args) -> bool:
        """Run one stage; an exception is logged and reported as a failure, never propagated."""
        try:
            r = fn(*args)
            if asyncio.iscoroutine(r):
                await r
            return True
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            self.errors += 1
            log.exception("dn stage %s failed", name)
            return False

    def request_stop(self) -> None:
        self._stop_req = True
        self._closing = True
        self.wake.set()

    async def drain(self, timeout_s: float = 5.0) -> None:
        """Shutdown: after the cancels went out, keep hedging (only) until no TxFlow order rests and no market is
        naked, for at most `timeout_s` (a fill that lands while the cancels travel is hedged, audit-2 N10)."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                await asyncio.wait_for(self.safety_tick(), max(0.5, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                break
            if not self.tx.exchange.live_orders() and all(self.naked_usd(s) <= self.tol(s) for s in self.markets):
                return
            await asyncio.sleep(0.25)
        log.warning("shutdown drain timed out: orders %s, naked %s", len(self.tx.exchange.live_orders()),
                    {s: round(self.naked_usd(s), 2) for s in self.markets})

    async def safety_tick(self) -> bool:
        """Returns True when a stage failed."""
        now = self.clock()
        self.beat["safety"] = self.mono()
        gap = self.sus["safety"].check()
        if gap is not None:
            self._note_gap("safety", gap)
        ok = await self._stage("advance", self._advance, now)
        ok &= await self._stage("health", self._update_health, now)
        if self.pending_gap is not None:
            # a stall: reconcile both legs from the venues BEFORE any new order, hedge or otherwise
            ok &= await self._stage("stall", self._after_gap)
            if self.pending_gap is not None:
                return not ok
        flatten = self.flatten_active()
        if self.flatten_file_seen and not flatten and not self.flatten_done:
            self._flatten_aborted()
        try:
            stop = self.tx.risk.stop_file()          # FLATTEN hides STOP (LegRisk.stop_file): FLATTEN beats STOP
        except Exception:  # noqa: BLE001 - cannot read the folder: treat as STOP
            stop = True
        if flatten:
            ok &= await self._stage("flatten", self._flatten_tick)
        elif stop:
            ok &= await self._stage("stop", self._on_stop)
            return not ok
        if self.stopped and not flatten:
            self.stopped = False
            log.warning("STOP file gone: the bot stays paused until `resume`")
            self.pair_risk.paused = self.pair_risk.paused or "STOP file was present: `resume` when ready"
            self._sync_halts()
            self.save_state()
        for s in self.markets:
            ok &= await self._stage(f"hedge {s}", self._hedge, s, now)
        for s in self.markets:
            ok &= await self._stage(f"legging {s}", self._legging_guard, s, now)
        ok &= await self._stage("stuck-cancels", self._stuck_cancels, now)   # last: never delays a hedge
        return not ok

    async def tick(self) -> bool:
        """The main loop's tick (once per iteration: the heartbeat goes out here). True when a stage failed."""
        failed = await self._tick()
        self._heartbeat()
        return failed

    def _heartbeat(self) -> None:
        try:
            ok = (self.fatal is None and not self.stopped and not self.flatten_active() and
                  self.pair_risk.halted() is None and self.venue_up(self.tx) and self.venue_up(self.hl))
            alerts.heartbeat(ok=bool(ok), note="" if ok else (self.fatal or "halted or a venue is down"))
        except Exception:  # noqa: BLE001 - alerts never stop the bot
            log.exception("alerts.heartbeat failed")

    def _alert(self, level: str, key: str, text: str, every: float = 0.0) -> None:
        """alerts.alert that never raises; `every` rate-limits one key locally (seconds, on the bot's clock)."""
        now = self.clock()
        if every and now - self._alert_at.get(key, -1e18) < every:
            return
        self._alert_at[key] = now
        try:
            alerts.alert(level, key, text)
        except Exception:  # noqa: BLE001
            log.exception("alerts.alert failed")

    async def _tick(self) -> bool:
        now = self.clock()
        gap = self.sus["main"].check()
        if gap is not None:
            self._note_gap("main", gap)
        if self.flatten_active() or self.flatten_done:
            self.beat["main"] = self.mono()
            return False                                 # the safety loop owns FLATTEN
        try:
            stop = self.tx.risk.stop_file()
        except Exception:  # noqa: BLE001
            stop = True
        if stop or self.stopped:
            return False                                 # the safety loop owns STOP
        self.beat["main"] = self.mono()
        if self.pending_gap is not None:
            return False                                 # a stall is being reconciled: place nothing yet
        lag = self.beat["main"] - self.beat["safety"]
        if lag > 3.0:
            # the safety loop (hedges, STOP) is stuck while THIS loop kept running (a whole-process freeze shows up
            # as a gap on this loop's own detector and never reaches here): place nothing; after 60 s stop for a
            # restart (audit-2 N6)
            if lag > 60.0 and not self._stop_req:
                self.fatal = f"safety loop silent {lag:.0f} s"
                log.critical("FATAL: %s: stopping so the supervisor restarts the bot", self.fatal)
                self._alert("crit", "fatal", f"FATAL: {self.fatal}: the bot stops and is restarted")
                self.request_stop()
                return True
            if now - self._stall_logged >= 10.0:
                self._stall_logged = now
                log.error("safety loop silent %.0f s: no new orders until it is back", lag)
            return False
        ok = await self._stage("observe", self._observe, now)
        ok &= await self._stage("day", self._day, now)
        ok &= await self._stage("guards", self._guards, now)
        ok &= await self._stage("budget", self._budget, now)
        ok &= await self._stage("activity", self._activity, now)
        ok &= await self._stage("trade", self._trade, now)
        ok &= await self._stage("tuning", self._tune, now)
        ok &= await self._stage("accrue", self._accrue, now)
        if now - self._last_status >= 30:
            self._last_status = now
            log.info(self.status_line())
            for s in self.markets:
                if self.tx.exchange.pos_units(s) or self.hl.exchange.pos_units(s):
                    self.journal.write("quote", sym=s, **self._quote(s))
        eq = self.trusted_equity()
        if eq is not None:
            if self.ledger.start_equity is None:
                self.ledger.start_equity = eq
            self.ledger.pnl_usd = eq - self.ledger.start_equity
        if now - self._last_ledger_write >= 300:
            self._last_ledger_write = now
            self.journal.write("ledger", **self.ledger.as_dict())
            self.save_state()                            # the epoch ledger survives restarts (N9)
        self._last_tick = now
        return not ok

    # ------------------------------------------------------------------ stalls (sleep, RAM freeze)
    def _note_gap(self, loop: str, gap: Gap) -> None:
        """A loop was frozen for gap.seconds. Whichever loop sees it first, the stuck-loop guard's clock restarts
        (a whole-process freeze is not a stuck safety loop), and the safety loop reconciles before anything new."""
        self.beat["safety"] = self.beat["main"] = self.mono()
        pg = self.pending_gap
        if pg is None and gap.started_wall < self._gap_done_wall:
            return                                       # the same freeze, seen by the other loop after the reconcile
        if pg is None:
            self.pending_gap = {"gap": gap, "loops": {loop}, "t": self.clock(), "tries": 0, "announced": False}
        else:
            pg["loops"].add(loop)
            if gap.seconds > pg["gap"].seconds:
                pg["gap"] = gap

    async def _after_gap(self) -> None:
        """After a stall: cancel every resting order on both venues (they rested unwatched), reconcile positions,
        open orders and equity from the venues, re-check naked exposure (the hedge stage right after hedges it), skip
        the funding of the gap and re-seed a stale carry EMA. Retried every safety tick for up to
        dn.stall.recon_timeout_s; the pair never sits blocked for longer than that."""
        pg = self.pending_gap
        if pg is None:
            return
        gap: Gap = pg["gap"]
        now = self.clock()
        st = self.d["stall"]
        if not pg["announced"]:
            pg["announced"] = True
            self.stalls += 1
            log.error("STALL: %s (seen by %s): reconciling both legs before any new order", gap.describe(),
                      "+".join(sorted(pg["loops"])))
            self.journal.write("stall", seconds=round(gap.seconds, 1), wall_s=round(gap.wall_s, 1),
                               mono_s=round(gap.mono_s, 1), loops=sorted(pg["loops"]),
                               started=gap.started_wall)
            self._alert("warn", "stall", f"{gap.describe()}: reconciling both legs before any new order")
            await self._funding_gap(gap, now)
        pg["tries"] += 1
        timeout = float(st["recon_timeout_s"])
        failed = []
        for leg in (self.tx, self.hl):
            ex = leg.exchange
            try:
                fn = getattr(ex, "after_stall", None)
                if fn is not None:                       # the adapter cancels what the VENUE lists, then reconciles
                    await asyncio.wait_for(fn(gap.seconds), timeout)
                else:
                    if any(o.status != "cancelling" for o in ex.live_orders()):
                        await self.send(leg, [CancelAll(None)], why="stall: cancel everything", urgent=True)
                    # resync() is the adapters' post-stall read (Lighter: REST wins the position at once; dYdX:
                    # chain sequence + block height + a full indexer read); plain reconcile() is the fallback
                    rec = getattr(ex, "resync", None) or getattr(ex, "reconcile", None)
                    if rec is not None:
                        await asyncio.wait_for(rec(), timeout)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                failed.append(f"{leg.name}: {e!r}")
        if failed:
            if now - pg["t"] < timeout:
                log.warning("stall reconcile incomplete (%s): retrying", "; ".join(failed))
                return
            log.critical("stall reconcile still failing after %.0f s (%s): carrying on with the last known state",
                         now - pg["t"], "; ".join(failed))
            self._alert("crit", "stall:reconcile", "reconcile after a stall failed: " + "; ".join(failed))
        for s in self.markets:
            self.work[s] = None
            self.mhedge[s] = None
            self.hedge_cid[s] = None
            self.naked_since[s] = None                   # the naked timers restart from now, not from before the gap
            self.naked_ref[s] = None
        for k in list(self.unwind_cid):
            self.unwind_cid[k] = None
        naked = {s: round(self.naked_usd(s), 2) for s in self.markets if self.naked_usd(s) > self.tol(s)}
        self.journal.write("stall_reconciled", seconds=round(gap.seconds, 1), naked=naked,
                           positions={s: (self.tx.exchange.pos_units(s), self.hl.exchange.pos_units(s))
                                      for s in self.markets}, ok=not failed)
        if naked:
            log.critical("STALL: naked exposure after the reconcile: %s USD: hedging now", naked)
            self._alert("crit", "stall:naked", f"naked after a {gap.seconds:.0f} s stall: {naked} USD; hedging now")
        self.pending_gap = None
        self._gap_done_wall = self.clock()
        self.beat["safety"] = self.beat["main"] = self.mono()

    async def _funding_gap(self, gap: Gap, now: float) -> None:
        """Never apply one funding poll across a gap: FundingBook ignores a sample more than GAP_S after the last one,
        the gap's hourly payments are not booked as one, and for a long gap the EMA is re-seeded from settled history
        (dn_app._reseed_carry; where there is no history source the old EMA is kept, not jumped)."""
        self._funding_hour = int(now // 3600)
        self.journal.write("funding-gap", hours=round(gap.seconds / 3600.0, 2))
        if gap.seconds >= float(self.d["stall"]["reseed_after_h"]) * 3600.0 and self.on_gap_reseed is not None:
            try:
                await asyncio.wait_for(self.on_gap_reseed(gap.seconds), float(self.d["stall"]["recon_timeout_s"]))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("carry re-seed after the stall failed: %r (the old EMA is kept)", e)

    # ------------------------------------------------------------------ FLATTEN (flatten-only mode)
    def _flatten_file(self) -> bool:
        try:
            return (Path(self.tx.risk.root) / FLATTEN_FILE).exists()
        except Exception:  # noqa: BLE001
            return False

    def flatten_active(self) -> bool:
        return self._flatten_req is not None or self._flatten_file()

    def _is_flat(self) -> bool:
        """Both legs flat (dust under a venue's minimum order counts as flat: nothing could close it), nothing
        resting, no send with an unknown outcome."""
        for leg in (self.tx, self.hl):
            if leg.exchange.live_orders():
                return False
            for s in self.markets:
                u = leg.exchange.pos_units(s)
                if u and abs(u) * (leg.mid(s) or 0.0) >= self.venue_min_usd(leg, s) * 0.999:
                    return False
        return not any(self.tx_unsettled(s) or self.hedge_unsettled(s) for s in self.markets)

    def hedge_unsettled(self, sym: str) -> bool:
        fn = getattr(self.hl.exchange, "unsettled", None)
        return bool(fn and fn(sym))

    async def _flatten_tick(self) -> None:
        """Flatten-only: no new risk, cancel all, close BOTH legs together with reduce-only IOCs (the `flatten` path).
        With a venue down the other leg is NOT closed (that would leave the first one naked): it keeps hedging and
        alerts. It never gives up: it keeps trying and alerts every dn.exit.flatten_alert_s."""
        if self.flatten_done:
            return
        now = self.clock()
        file = self._flatten_file()
        if file and not self.flatten_file_seen:
            self.flatten_file_seen = True
            log.critical("FLATTEN file: no new risk; cancelling everything and closing BOTH legs")
            self.journal.write("flatten_mode", source="file")
            self._alert("crit", "flatten", "FLATTEN file present: closing both legs, then exiting")
        self.flattening = True
        if self._is_flat():
            await self._flatten_finish("file" if file else "request")
            return
        if self.venue_up(self.tx) and self.venue_up(self.hl):
            await self._flatten_step()
            only_orders = all(abs(l.exchange.pos_units(s)) * (l.mid(s) or 0.0) < self.venue_min_usd(l, s) * 0.999
                              for l in (self.tx, self.hl) for s in self.markets)
            if only_orders and any(o.status != "cancelling" for l in (self.tx, self.hl)
                                   for o in l.exchange.live_orders()):
                await self.cancel_all("flatten: only resting orders left")
            await self._stuck_cancels(now)
        every = float(self.d["exit"]["flatten_alert_s"])
        if now - self._flatten_alert_at >= every:
            self._flatten_alert_at = now
            left = {s: (self.tx.exchange.pos_units(s), self.hl.exchange.pos_units(s)) for s in self.markets
                    if self.tx.exchange.pos_units(s) or self.hl.exchange.pos_units(s)}
            down = [l.name for l in (self.tx, self.hl) if not self.venue_up(l)]
            self._alert("crit", "flatten:incomplete", f"FLATTEN not flat yet: positions {left}"
                        f"{'; venue down: ' + ','.join(down) if down else ''}")

    async def _flatten_finish(self, src: str) -> None:
        positions = {s: {"txflow": self.tx.exchange.pos_units(s), "hedge": self.hl.exchange.pos_units(s)}
                     for s in self.markets
                     if self.tx.exchange.pos_units(s) or self.hl.exchange.pos_units(s)}
        self.flatten_done = True
        self.journal.write("flattened", source=src, positions=positions)
        log.warning("FLATTEN done: both legs flat (%s)", positions or "no dust")
        if src == "file":
            root = Path(self.tx.risk.root) / "logs"
            root.mkdir(parents=True, exist_ok=True)
            marker = root / f"flattened-{dn_config.channel(self.mode, self.cfg)}.json"
            tmp = marker.with_suffix(".tmp")
            tmp.write_text(json.dumps({"t": time.time(), "ok": True, "positions": positions}), encoding="utf-8")
            tmp.replace(marker)
            self._alert("info", "flatten:done", "FLATTEN done: both legs flat; exiting")
            self.request_stop()

    def _flatten_aborted(self) -> None:
        self.flatten_file_seen = False
        self.flattening = False
        self.pair_risk.paused = (self.pair_risk.paused or
                                 "FLATTEN file was removed before both legs were flat: `resume` when ready")
        self._sync_halts()
        self.save_state()
        log.error("FLATTEN file removed before both legs were flat: the bot stays paused until `resume`")
        self.journal.write("flatten_aborted")
        self._alert("warn", "flatten", "FLATTEN file removed before flat: bot paused, positions kept")

    async def flatten_now(self, why: str, timeout_s: float = 90.0, pause=None) -> bool:
        """Close both legs in code (dn.exit.flatten_on_exit), for at most timeout_s; True when flat. `pause` replaces
        the 0.25 s sleep between ticks (tests drive a fake clock with it)."""
        self._flatten_req = why
        log.warning("flatten on exit (%s): closing both legs before the bot stops", why)
        self.journal.write("flatten_mode", source=why)
        end = self.mono() + timeout_s
        while self.mono() < end:
            await self.safety_tick()
            if self._is_flat():
                return True
            await (pause() if pause else asyncio.sleep(0.25))
        self._alert("crit", "flatten:incomplete", f"flatten on exit ({why}) did not get flat in {timeout_s:.0f} s: "
                    "positions stay open")
        return False

    def _advance(self, now: float) -> None:
        for leg in (self.tx, self.hl):
            adv = getattr(leg.exchange, "advance", None)
            if adv is not None:
                adv(now)

    def trusted_equity(self) -> float | None:
        """Pair equity, or None while any held market lacks a fresh, sane book on either leg: during a feed
        reconnect a missing mark drops one leg's unrealized P&L and a hedged pair reads as a loss (paper, 26 Oct:
        four false $10-21 loss halts, each in the minute TxFlow's feed reconnected)."""
        stale = self.d["outage"]["book_stale_s"]
        now = self.clock()
        for leg in (self.tx, self.hl):
            if not self.venue_up(leg):
                return None
            for s in self.markets:
                if not leg.exchange.pos_units(s):
                    continue
                bk = leg.book(s)
                if not bk.ready or bk.mid is None or bk.crossed or now - bk.updated > stale:
                    return None
        return self.pair_equity()

    def _day(self, now: float) -> None:
        self._sync_halts()
        eq = self.trusted_equity()
        pr = self.pair_risk
        if eq is not None and pr.start_equity is not None and pr.day_key == pr.utc_day() and \
                eq - pr.start_equity <= -float(pr.p["daily_loss_usd"]):
            # a real pair loss persists; a mark glitch does not: the halt waits dn.loss_confirm_s
            self._loss_seen = self._loss_seen or now
            if now - self._loss_seen < float(self.d["loss_confirm_s"]):
                eq = None
        else:
            self._loss_seen = None
        pr.tick_day(eq)
        self._sync_halts()
        if self.pair_risk.loss_halt and not self._was_loss_halted:
            # the day is over for this bot: after the flatten it stays flat until a human says `resume` (audit L4)
            self.exit_all = True
            self.save_state()
            log.error("pair loss halt: %s; positions %s, then flat until `resume`", self.pair_risk.loss_halt,
                      "flattened" if self.cfg["risk"].get("flatten_on_loss_halt", True) else "held")
            self._alert("crit", "halt:pair-loss", f"PAIR LOSS STOP: {self.pair_risk.loss_halt}; positions "
                        f"{'flattened' if self.cfg['risk'].get('flatten_on_loss_halt', True) else 'held'}, "
                        "flat until `resume`")
        self._was_loss_halted = bool(self.pair_risk.loss_halt)

    def _guards(self, now: float) -> None:
        if self.vg is not None and now - self._calendar_said >= 86400:
            self._calendar_said = now
            try:
                if self.vg.next_event(now) is None:
                    log.warning("volatility guard: no scheduled event left in data/events.yaml: pre-event advice "
                                "is off until the calendar is extended")
            except Exception:  # noqa: BLE001
                pass
        self._delever_guard(now)
        self._collateral_guard(now)
        self._outage_guard(now)

    def _set_hold_only(self, reason: str, until: float) -> None:
        if self.hold_only and self.hold_only.get("reason") == reason:
            return
        self.hold_only = {"reason": reason, "until": until}
        log.error("HOLD-ONLY until %s UTC: %s (no entries or increases; exits and hedges continue)",
                  datetime.fromtimestamp(until, timezone.utc).strftime("%Y-%m-%d %H:%M"), reason)
        self.journal.write("hold_only", reason=reason, until=until)
        self.save_state()

    def _budget(self, now: float) -> None:
        """The weekly net-cost budget: fees + legging - funding this epoch above dn.budget.weekly_cost_usd puts the
        bot on hold-only until the next epoch (Monday 00:00 UTC). Expired holds clear themselves."""
        self._roll_epoch(now)                            # a new epoch starts a new budget before it is checked
        if self.hold_only and now >= float(self.hold_only.get("until", 0)):
            log.warning("hold-only over (%s)", self.hold_only.get("reason"))
            self.journal.write("hold_only_end", reason=self.hold_only.get("reason"))
            self.hold_only = None
            self.save_state()
        cap = float(self.d["budget"]["weekly_cost_usd"])
        cost = self.ledger.as_dict()["cost_usd"]
        if cap > 0 and cost > cap:
            self._set_hold_only(f"weekly net cost ${cost:.2f} > budget ${cap:.2f}", self.ledger.epoch + 7 * 86400)

    async def _trade(self, now: float) -> None:
        pr = self.pair_risk
        halted = pr.halted()
        self.flattening = (self.urgent_flatten or (pr.paused is not None and pr.flatten) or
                           (bool(pr.loss_halt) and bool(self.cfg["risk"].get("flatten_on_loss_halt", True))))
        if self.flattening:
            await self._flatten_step()
        elif self.delever and self.delever["urgent"] and not (self.venue_up(self.tx) and self.venue_up(self.hl)):
            # never trim one leg alone: with a venue down, the trim would leave the other leg naked (audit 5, L1)
            if now - self._down_trim_said >= 60:
                self._down_trim_said = now
                log.critical("DELEVERAGE needs taker trims but %s is down: waiting (the outage guard and STOP "
                             "are the tools now)", "txflow" if not self.venue_up(self.tx) else "the hedge venue")
        elif self.delever and self.delever["urgent"]:
            # the distance kept shrinking: trim TxFlow with reduce-only IOCs; the hedges follow as IOCs too
            await self._cancel_work("delever")              # our own resting bid/ask would block the IOC (self-cross)
            for s in self.markets:
                u, goal = abs(self.tx.exchange.pos_units(s)), abs(self.plans[s].units)
                if u > goal + self.tx.specs[s].step:
                    await self._unwind(self.tx, s, u - goal)
        elif halted is not None:
            await self._cancel_work(f"halted: {halted[0]}")
        else:
            if now - self.last_plan >= self.d["plan_every_s"]:
                self._plan(now)
            for s in self.markets:
                await self._execute(s, now)

    async def _flatten_step(self) -> None:
        """Reduce-only IOCs on every reachable leg that holds a position. While flattening, hedges may only
        reduce (never re-open a leg being closed), so an outage flatten of the hedge leg is not undone (L6)."""
        await self._cancel_work("flatten")
        for s in self.markets:
            mk = self.maker_hedge(s)
            if mk is not None and mk.status != "cancelling":
                await self.send(self.hl, [Cancel(s, mk.cid)])   # flattening hedges with IOCs, not resting orders
            for leg in (self.tx, self.hl):
                u = leg.exchange.pos_units(s)
                if u and abs(u) * (leg.mid(s) or 0.0) < self.venue_min_usd(leg, s) * 0.999:
                    continue                             # dust: no venue would take it (audit 6, N3)
                if u and self.venue_up(leg) and not (leg is self.hl and self.hedge_busy(s)):
                    await self._unwind(leg, s, abs(u), why="risk: flatten (" + (self.pair_risk.paused or "loss halt or outage") + ")")

    def _tune(self, now: float) -> None:
        dt_h = max(0.0, min(now - self._last_tick, 60.0)) / 3600.0
        for s in self.markets:
            self.tuner.observe_held(s, abs(self.tx.exchange.pos_units(s)) * (self.tx.mid(s) or 0.0), dt_h)
        for name in self.tuner.step():
            self.journal.write("tuned", knob=name)

    async def _stuck_cancels(self, now: float) -> None:
        """Re-send cancels whose first try did not land, on both legs (audit H1). The adapter decides which
        (stuck_cancels), and they come back already approved by the gate; Lighter counts them in its budget."""
        for leg in (self.tx, self.hl):
            fn = getattr(leg.exchange, "stuck_cancels", None)
            pending = sum(1 for o in leg.exchange.live_orders() if o.status == "cancelling")
            if fn is None or (leg.limiter is not None and leg.limiter.available(0) < max(1, pending)):
                continue                                 # not enough budget for all of them: ask next tick
            ops = fn(now)
            if ops and await self._budget_ok(leg, ops, urgent=True):
                log.warning("re-sending %d stuck %s cancel(s)", len(ops), leg.name)
                rep = await leg.exchange.submit(ops)
                if rep.rate_limited:
                    leg.breaches.append(self.clock())
                    leg.risk.note_rate_breach(sum(1 for t in leg.breaches if self.clock() - t < 600))
                    if leg.limiter is not None:
                        leg.limiter.note_breach()

    # ------------------------------------------------------------------ halts
    def _sync_halts(self) -> None:
        pr = self.pair_risk
        for leg in (self.tx, self.hl):
            leg.risk.paused = pr.paused
            leg.risk.flatten = pr.flatten
            leg.risk.loss_halt = pr.loss_halt
            leg.risk.exchange_halt = getattr(leg.exchange, "fatal", None)

    def resume(self) -> str:
        """Console `resume`: clears pause, flatten, exit, outage flatten, and both legs' rate halts (L5)."""
        self.exit_all = False
        self.urgent_flatten = False
        for leg in (self.tx, self.hl):
            leg.risk.rate_halt = None
            leg.breaches.clear()
        msg = self.pair_risk.resume()
        self._sync_halts()
        self.save_state()
        return msg

    async def _on_stop(self) -> None:
        first = not self.stopped
        if first:
            self.stopped = True
            self._last_status = 0.0                      # say what stays open right away
            log.error("STOP file: cancelling every resting order on both venues; NOTHING is flattened")
            self._alert("warn", "stop", "STOP file: every resting order cancelled on both venues; positions stay open")
            self.pair_risk.paused = self.pair_risk.paused or "STOP file was present: `resume` when ready"
            self.save_state()                            # a restart (STOP file gone) must stay paused (audit-4 L4)
        if any(o.status != "cancelling" for l in (self.tx, self.hl) for o in l.exchange.live_orders()):
            await self.cancel_all("STOP file")
        await self._stuck_cancels(self.clock())          # a cancel lost to a 429 or an error is re-sent (audit 6, N2)
        open_pos = {s: (self.tx.exchange.pos_units(s), self.hl.exchange.pos_units(s)) for s in self.markets
                    if self.tx.exchange.pos_units(s) or self.hl.exchange.pos_units(s)}
        now = self.clock()
        if now - self._last_status >= 30:
            self._last_status = now
            if open_pos:
                naked = {s: round(self.naked_usd(s), 2) for s in open_pos
                         if self.naked_usd(s) > self.tol(s)}
                log.error("STOP: positions stay open (txflow, hedge units): %s%s", open_pos,
                          f"; NAKED delta USD {naked}" if naked else "")
                self.journal.write("stop_open_positions", positions=open_pos, naked=naked)
            else:
                log.warning("STOP: no position, no resting order; waiting")

    # ------------------------------------------------------------------ data
    def _update_health(self, now: float) -> None:
        """A venue is down when its feed is disconnected or silent, a book is missing, or (testnet/live) the
        adapter reports its account data stale. A quiet market (no book change) is not an outage: its own
        book age only blocks that market (book_problems)."""
        o = self.d["outage"]
        for leg in (self.tx, self.hl):
            f = leg.feed
            stale = (not getattr(f, "connected", True) or now - getattr(f, "last_msg", now) > o["feed_silent_s"]
                     or any(not leg.book(s).ready for s in self.markets))
            healthy = leg.exchange.healthy() if not leg.paper else True
            up = not stale and healthy
            if not up and leg.down_since is not None and now - leg.down_since > 300.0:
                self._alert("crit", f"venue-down:{leg.name}", f"{leg.name} venue down {(now - leg.down_since) / 60:.0f} "
                            "min", every=300.0)
            if up and leg.down_since is not None:
                log.warning("%s is back after %.0f s", leg.name, now - leg.down_since)
                self.journal.write("venue_up", leg=leg.name, down_s=round(now - leg.down_since, 1))
                leg.down_since = None
                self._restored_down.pop(leg.name, None)
                self.save_state()
            elif not up and leg.down_since is None:
                # a restart during an outage keeps the outage's start, so its flatten timer does not restart (N14)
                leg.down_since = min(now, self._restored_down.pop(leg.name, now))
                log.warning("%s down (stale book or account data): no new orders there", leg.name)
                self.journal.write("venue_down", leg=leg.name)
                self.save_state()
            elif up:
                self._restored_down.pop(leg.name, None)

    def _observe(self, now: float) -> None:
        depth = now - self._depth_at >= 10.0
        if depth:
            self._depth_at = now
        for s in self.markets:
            a, b = self.tx.mid(s), self.hl.mid(s)
            sp = self.tx.book(s).spread_bps
            max_sp = self.basis_max_spread_bps()
            if a and b and self.venue_up(self.tx) and self.venue_up(self.hl) and sp is not None and sp <= max_sp:
                self.basis.observe(s, a, b)             # a blown-out primary book's mid is not a price: not a sample
            if a and self.venue_up(self.tx):
                self.moves.observe(s, a)
                if self.vg is not None:
                    try:
                        self.vg.observe(s, a, now)       # the guard's live filter (off by default) needs prices
                    except Exception:  # noqa: BLE001 - optional module
                        log.exception("volguard observe failed")
            if depth and b and self.venue_up(self.hl):
                self.depth.observe(s, self.hl.book(s))

    def _accrue(self, now: float) -> None:
        dt = max(0.0, min(now - self._last_tick, 60.0))
        self._roll_epoch(now)
        L = self.ledger
        h = dt / 3600.0
        oi = sum(abs(self.tx.exchange.pos_units(s)) * (self.tx.mid(s) or 0.0) for s in self.markets)
        L.oi_usd_h += oi * h
        L.hl_oi_usd_h += self.hl.gross(self.markets) * h
        L.tvl_usd_h += (self.tx.equity() or 0.0) * h
        L.hours += h
        if oi > 0:
            L.hours_in_market += h
        hour = int(now // 3600)
        if self._funding_hour is None:
            self._funding_hour = hour
        elif hour > self._funding_hour:
            self._funding_hour = hour
            self._book_funding()

    def _book_funding(self) -> None:
        """One hourly funding payment per leg at the latest polled rate (+ = longs pay). Paper: it moves the
        simulated equity. Testnet/live: the venue moves the real equity; the ledger keeps this as an estimate."""
        stale = float(self.d["funding"]["stale_s"])
        for leg, venue in ((self.tx, TX), (self.hl, HEDGE)):
            for s in self.markets:
                u, r, mid = leg.exchange.pos_units(s), self.fb.get(venue, s), leg.mid(s)
                if not u or r is None or not mid:
                    continue
                age = self.clock() - self.fb.rate[(venue, s)][1]
                if age > stale:                          # polls failing: no rate to book (audit 8, L5c)
                    self.journal.write("funding-skip", leg=leg.name, sym=s, units=u, rate_age_s=round(age))
                    continue
                pay = -u * mid * r / 100.0
                if leg.paper:
                    leg.funding_paid += pay
                if leg is self.tx:
                    self.ledger.funding_tx += pay
                else:
                    self.ledger.funding_hl += pay
                self.journal.write("funding", leg=leg.name, sym=s, units=u, rate_pct_h=r, usd=round(pay, 6),
                                   estimate=not leg.paper)

    def _roll_epoch(self, now: float) -> None:
        e = epoch_start(now)
        if e != self.ledger.epoch:
            self.journal.write("epoch", **self.ledger.as_dict())
            self.ledgers.append(self.ledger.as_dict())
            self.ledger = Ledger(epoch=e)

    # ------------------------------------------------------------------ planning
    def total_target_usd(self) -> float:
        """The pair notional (dn.leverage x collateral, dn.notional_usd when set), capped at 95% of EACH leg's own
        leverage on its live equity: margin does not net across the venues, so the leg with less binds."""
        cap = pair_notional(self.cfg)
        for leg in (self.tx, self.hl):
            eq = leg.equity()
            if eq is not None and eq > 0:
                cap = min(cap, eq * self.lev[leg.name] * 0.95)
        return max(cap, 0.0)

    def depth_caps(self) -> dict[str, float]:
        """Most notional one market may get: dn.depth.max_frac of the thinner side of the hedge book within
        dn.depth.within_bps (EMA). An emergency IOC on the whole hedge then stays inside that band."""
        f = float(self.d["depth"]["max_frac"])
        return {s: v * f for s, v in self.depth.ema.items()}

    def _plan(self, now: float) -> None:
        self.last_plan = now
        mids = {s: self.tx.mid(s) for s in self.markets if self.tx.mid(s)}
        adj = self.tuner.cost_adjustments(self.markets) if self.tuner.enabled else None
        below = self.d["carry"].get("exit_below_pct_h")
        for s in self.markets:
            p, c = self.plans[s], self.fb.carry_exit(s)
            if below is not None and p.dir and c is not None and c * p.dir < float(below):
                acc, at = self._shortfall.get(s, (0.0, now)) if self._below_since.get(s) else (0.0, now)
                dt = min(max(0.0, now - at), 2.0 * float(self.d["plan_every_s"]))   # no catch-up after a gap (N6)
                self._shortfall[s] = (acc + (float(below) - c * p.dir) * dt / 3600.0, now)
                self._below_since[s] = self._below_since.get(s) or now
            else:
                self._below_since[s] = None
                self._shortfall.pop(s, None)
        new, reasons, rebalanced = self.planner.plan(self.plans, self.fb, self.total_target_usd(), now,
                                                     self.last_rebalance, mids, cost_adj=adj,
                                                     hold_only=bool(self.hold_only), cap_usd=self.depth_caps(),
                                                     below_since=self._below_since,
                                                     shortfall={s: v[0] for s, v in self._shortfall.items()})
        changed = any(new[s].changed_at != self.plans[s].changed_at for s in self.markets)
        if self.d["entry"].get("basis_exit_on_revert") and self.d["entry"].get("basis_k") is not None:
            hold = turnover(self.cfg)["min_hold_h"] * 3600
            for s in self.markets:
                p, dev = new[s], self.basis.dev(s)
                if p.dir and dev is not None and now - p.changed_at >= hold and p.dir * dev >= 0 \
                        and self.tx.exchange.pos_units(s):
                    new[s] = MarketPlan(0, 0.0, 0.0, now)
                    reasons.append(f"{s}:exit (basis back at its mean, {dev:+.1f} bps)")
        for s in self.markets:
            if new[s].changed_at != self.plans[s].changed_at:
                c = self.fb.carry(s)
                tag = next((r for r in reasons if r.startswith(f"{s}:") or r.startswith("scaled")), f"{s}:plan")
                self.why[s] = f"carry: {tag} (carry {'' if c is None else f'{c:+.5f}'}%/h)"
        self.plans = new
        if rebalanced:
            self.last_rebalance = now
        if changed or rebalanced:
            self.save_state()
            log.info("plan: %s", "; ".join(reasons))
            self.journal.write("plan", reasons=reasons, carry={s: self.fb.carry(s) for s in self.markets},
                               cost_adj=adj, plans={s: p.__dict__ for s, p in self.plans.items()})

    def goal_units(self, sym: str) -> float:
        """Signed TxFlow units this market should be at now (closes first when the direction flips)."""
        if self.exit_all or sym in self.disabled:
            return 0.0
        p = self.plans[sym]
        cur = self.tx.exchange.pos_units(sym)
        if cur and sgn(p.units) != sgn(cur):
            return 0.0
        return p.units

    # ------------------------------------------------------------------ execution (TxFlow maker orders)
    async def _cancel_work(self, why: str) -> None:
        for s in self.markets:
            cid = self.work[s]
            if cid is not None:
                o = self.tx.exchange.order(cid)
                if o is not None and o.status != "cancelling":
                    await self.send(self.tx, [Cancel(s, cid)])
                    self.journal.write("cancel", sym=s, cid=cid, why=why)
                if o is None:
                    self.work[s] = None

    def _touch_price(self, sym: str, buy: bool) -> float | None:
        """entry.offset_ticks: -1 = one tick inside the spread (when there is room), 0 = join the touch,
        k > 0 = k ticks behind it (tuned within its bounds by loop 1)."""
        bk = self.tx.book(sym)
        sp = self.tx.specs[sym]
        bb, ba = bk.best_bid, bk.best_ask
        if bb is None or ba is None:
            return None
        k = int(self.d["entry"]["offset_ticks"])
        gap_ticks = round((ba - bb) / sp.tick)
        if k < 0 and gap_ticks < 2:
            k = 0
        return sp.px_f(sp.px_i(bb) - k) if buy else sp.px_f(sp.px_i(ba) + k)

    async def _execute(self, sym: str, now: float) -> None:
        sp = self.tx.specs[sym]
        mid = self.tx.mid(sym)
        cid = self.work[sym]
        o = self.tx.exchange.order(cid) if cid is not None else None
        if cid is not None and o is None:
            self.work[sym] = None
        if mid is None:
            return
        cur = self.tx.exchange.pos_units(sym)
        diff = self.goal_units(sym) - cur
        min_usd = max(self.min_usd(self.tx, sym, mid), self.min_usd(self.hl, sym))   # its hedge must be tradable
        if abs(diff) * mid < min_usd:
            if o is not None and o.status != "cancelling":
                await self.send(self.tx, [Cancel(sym, o.cid)])
            return
        buy = diff > 0
        reduce = cur != 0 and sgn(diff) != sgn(cur)
        size = min(abs(diff), self.d["entry"]["slice_usd"] / mid)
        if reduce:
            size = min(size, abs(cur))
        size = sp.floor_sz(size)
        if size <= 0 or size * mid < min_usd:
            return
        blockers = self.exit_blockers(sym) if reduce else self.entry_blockers(sym, size if buy else -size)
        if reduce and not blockers and not self.delever and not self.exit_all and self.basis.warm(sym):
            blockers = self.basis_blockers(sym, size if buy else -size)   # voluntary exits wait for a fair basis
        if blockers:
            hard = [b for b in blockers if b in HARD_BLOCKERS]
            if hard and o is not None and o.status != "cancelling":
                await self.send(self.tx, [Cancel(sym, o.cid)])
                self.journal.write("cancel", sym=sym, cid=o.cid, why=hard[0])
            return
        why = ("exit: console exit or loss halt" if self.exit_all else "exit: market switched off"
               if sym in self.disabled else self.why.get(sym) or "carry")
        if self.d["entry"].get("mode") == "taker":
            await self._take(sym, buy, size, reduce, why, o)
            return
        px = self._touch_price(sym, buy)
        if px is None:
            return
        if o is not None:
            if o.status == "cancelling":
                return
            if o.is_ask == buy or o.reduce_only != reduce:
                await self.send(self.tx, [Cancel(sym, o.cid)])
                return
            moved = abs(px - o.price) / sp.tick >= self.d["entry"]["reprice_ticks"]
            too_big = o.size > size + sp.step / 2
            if (moved or too_big) and now - o.modified >= self.d["entry"]["min_rest_s"]:
                await self.send(self.tx, [Modify(sym, o.cid, px, min(o.size, size), is_ask=o.is_ask)], why=why)
            return
        cid = self.next_cid()
        res = await self.send(self.tx, [Place(sym, not buy, px, size, cid, tif="post_only", reduce_only=reduce,
                                              tag="exit" if reduce else "entry")], why=why)
        if res[0] is not None and res[0].ok:
            self.work[sym] = cid
            self.placed[cid] = (now, self.d["entry"]["offset_ticks"])
            if len(self.placed) > 5000:
                for old in sorted(self.placed)[:2500]:
                    del self.placed[old]

    async def _take(self, sym: str, buy: bool, size: float, reduce: bool, why: str, o) -> None:
        """entry.mode taker (dYdX: maker fills are unsupported on its thin books): an IOC within taker_slip_bps of
        the touch, sized to at most taker_depth_frac of the size quoted within taker_touch_bps of the touch, so our
        own order never eats the top quotes that set the premium (audit 8, M3: the whole depth inside the 40 bps
        limit let one slice take 12x the touch); slices on one market at least taker_gap_s apart, so the quotes
        can refill. The hedge follows."""
        if o is not None and o.status != "cancelling":
            await self.send(self.tx, [Cancel(sym, o.cid)])       # no resting order in taker mode
            return
        if self.unwind_live(self.tx, sym) or now_busy(self, sym):
            return
        e, sp, bk = self.d["entry"], self.tx.specs[sym], self.tx.book(sym)
        now = self.clock()
        if now - self._last_take.get(sym, -1e18) < float(e["taker_gap_s"]):
            return
        touch = bk.best_ask if buy else bk.best_bid
        if not touch:
            return
        slip, near = float(e["taker_slip_bps"]) / 1e4, float(e["taker_touch_bps"]) / 1e4
        px = self.tx.px(sym, touch * (1 + slip) if buy else touch * (1 - slip), up=not buy)
        lim = touch * (1 + near) if buy else touch * (1 - near)
        levels = sorted(bk.asks.items()) if buy else sorted(bk.bids.items(), reverse=True)
        depth = sum(sp.sz_f(s) for p, s in levels if (sp.px_f(p) <= lim if buy else sp.px_f(p) >= lim))
        size = sp.floor_sz(min(size, depth * float(e["taker_depth_frac"])))
        mid = self.tx.mid(sym) or touch
        if size <= 0 or size * mid < max(self.min_usd(self.tx, sym, mid), self.min_usd(self.hl, sym)):
            return
        cid = self.next_cid()
        self._last_take[sym] = now
        await self.send(self.tx, [Place(sym, not buy, px, size, cid, tif="ioc", reduce_only=reduce,
                                        tag="exit" if reduce else "entry")], why=why)

    # ------------------------------------------------------------------ hedging (Hyperliquid IOC)
    def _should_take(self, sym: str, net: float, now: float) -> str | None:
        """Why the hedge must cross the spread now, or None to keep it as a maker order."""
        if self.d["hedge"]["mode"] != "maker_first":
            return "mode taker"
        if self.flattening or self.urgent_flatten:
            return "flattening"
        if self._closing:
            return "closing"                             # shutdown: hedge with IOCs, never leave an order resting
        if self.delever and self.delever["urgent"]:
            return "delever"
        since = self.naked_since.get(sym)
        if since is None:
            return None
        if now - since >= self.d["hedge"]["maker_wait_s"]:
            return f"maker hedge unfilled {now - since:.0f} s"
        mid = self.tx.mid(sym)
        ref = self.naked_ref.get(sym)
        if mid and ref:
            adverse = (ref - mid) / ref * 1e4 if net > 0 else (mid - ref) / ref * 1e4
            if adverse >= self.d["hedge"]["maker_max_adverse_bps"]:
                return f"price ran {adverse:.1f} bps"
        return None

    async def _hedge(self, sym: str, now: float) -> None:
        if self.hedge_busy(sym) or not self.venue_up(self.hl):
            return
        if self.unwind_live(self.hl, sym) or self.unwind_live(self.tx, sym):
            return                                       # an unwind on either leg is in flight: wait for it (N2)
        if now - self.hedge_at[sym] < self.d["hedge"]["retry_s"] and self.hedge_cid[sym] is not None:
            return
        if self.naked_usd(sym) < self.venue_min_usd(self.hl, sym):
            self.hedge_fail.pop(sym, None)               # nothing hedgeable left: any old back-off is over
        sp = self.hl.specs[sym]
        bk = self.hl.book(sym)
        mid = bk.mid
        if mid is None or bk.best_bid is None or bk.best_ask is None:
            return
        tx_u, hl_u = self.tx.exchange.pos_units(sym), self.hl.exchange.pos_units(sym)
        net = tx_u + hl_u
        sell = net > 0
        mk = self.maker_hedge(sym)
        # one slice at most (max_order_usd), never more than the net (audit L1)
        size = sp.floor_sz(min(abs(net), self.cfg["risk"]["max_order_usd"] * 0.98 / mid))
        if size <= 0 or size * mid < self.min_usd(self.hl, sym, mid):
            if mk is not None and mk.status != "cancelling":    # a resting hedge for a net that is gone: urgent
                await self.send(self.hl, [Cancel(sym, mk.cid)], urgent=True)
            return
        reduce = hl_u != 0 and sgn(hl_u) == (1 if sell else -1) and size <= abs(hl_u) + 1e-12
        if self.flattening and not reduce:
            return                                       # while flattening, never re-open a leg being closed
        take = self._should_take(sym, net, now)
        if not take and mk is None and now < self.hedge_fail.get(sym, (0, 0.0))[1]:
            return              # the venue refused the last maker hedge: back off; an escalation never waits (audit 6)
        if mk is not None:
            # a resting maker hedge: keep it while it matches; otherwise cancel (re-placed next tick)
            if mk.status == "cancelling":
                return
            target = bk.best_ask if sell else bk.best_bid
            moved = abs(mk.price - target) >= max(sp.tick, mid * self.d["hedge"]["maker_reprice_bps"] / 1e4)
            wrong = (mk.is_ask != sell or abs(mk.size - size) > sp.step / 2
                     or (moved and now - mk.modified >= self.d["hedge"]["maker_min_rest_s"]))
            if take or wrong:      # only a reprice is routine; an escalation or a wrong side/size is urgent
                stale_side = mk.is_ask != sell or abs(mk.size - size) > sp.step / 2
                await self.send(self.hl, [Cancel(sym, mk.cid)], why=f"hedge: {take or 'touch moved or net changed'}",
                                urgent=bool(take) or stale_side)
            return
        cid = self.next_cid()
        why = f"hedge: TxFlow net {net:+.6f} units{f' ({take})' if take else ''}"
        if take:
            touch = bk.best_bid if sell else bk.best_ask
            slip = self.d["hedge"]["slip_bps"] / 1e4
            px = self.hl.px(sym, touch * (1 - slip) if sell else touch * (1 + slip), up=not sell)
            op = Place(sym, sell, px, size, cid, tif="ioc", reduce_only=reduce, tag="hedge")
            self.hedge_cid[sym], self.hedge_at[sym] = cid, now
        else:
            touch = bk.best_ask if sell else bk.best_bid              # join the passive side: a maker hedge
            px = touch
            op = Place(sym, sell, px, size, cid, tif="post_only", reduce_only=reduce, tag="hedge")
        self.hedge_touch[cid] = bk.best_bid if sell else bk.best_ask
        res = await self.send(self.hl, [op], why=why)
        if res[0] is not None and not res[0].ok:         # the VENUE refused it: retry 2 s, 4 s ... 30 s
            n = min(self.hedge_fail.get(sym, (0, 0.0))[0] + 1, 5)
            self.hedge_fail[sym] = (n, now + min(30.0, self.d["hedge"]["retry_s"] * 2 ** n))
        elif res[0] is not None:
            self.hedge_fail.pop(sym, None)
        if op.tif == "ioc":
            if res[0] is None or not res[0].ok:
                self.hedge_cid[sym] = None if res[0] is None else cid
            if res[0] is not None and res[0].ok and take not in ("mode taker", "flattening", "delever", "closing"):
                day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
                if self.taker_day[0] != day:
                    self.taker_day = [day, 0.0]
                self.taker_day[1] += size * mid
                cap = float(self.d["hedge"]["taker_cap_usd_day"])
                if cap > 0 and self.taker_day[1] > cap:
                    tomorrow = (int(now // 86400) + 1) * 86400.0
                    self._set_hold_only(f"taker hedges ${self.taker_day[1]:.0f} today > cap ${cap:.0f}", tomorrow)
        elif (res[0] is not None and res[0].ok) or self.hl.exchange.order(cid) is not None:
            self.mhedge[sym] = cid                       # an unknown outcome the adapter still tracks counts too
        if len(self.hedge_touch) > 2000:
            for old in sorted(self.hedge_touch)[:1000]:
                del self.hedge_touch[old]
        self.journal.write("hedge", sym=sym, net=net, side="sell" if sell else "buy", sz=size, px=px, tif=op.tif,
                           why=take, reduce_only=reduce, ok=None if res[0] is None else res[0].ok,
                           detail=None if res[0] is None else res[0].detail)

    async def _legging_guard(self, sym: str, now: float) -> None:
        lg = self.d["legging"]
        net_units = self.tx.exchange.pos_units(sym) + self.hl.exchange.pos_units(sym)
        mid = self.tx.mid(sym)                      # TxFlow terms: the unhedged fills' prices are TxFlow prices
        if mid is None and self.hl.mid(sym):
            mid = self.hl.mid(sym) * (1 + self.basis.ema.get(sym, 0.0) / 1e4)
        if mid is None:
            return
        if abs(net_units) * mid <= self.tol(sym):
            if self.naked_since[sym] is not None:
                self.journal.write("hedged", sym=sym, after_s=round(now - self.naked_since[sym], 2))
            self.naked_since[sym] = None
            self.naked_ref[sym] = None
            return
        if self.naked_since[sym] is None:
            self.naked_since[sym] = now
            # a maker fill is at the touch: measure from it. A taker fill crossed the spread, so its price sits half
            # a spread from the mid (20-25 bps on dYdX XMR) and read as "adverse" at once: measure from the mid
            # the fill left, i.e. how far the market moved while naked (paper run 27 Oct)
            # (the mid at the fill itself when the venue gave one, else the mid now; audit 9, N4)
            taker = self.d["entry"].get("mode") == "taker"
            fm = self._fill_mid.get(sym)
            at_fill = fm[0] if fm and now - fm[1] < 5.0 else mid
            self.naked_ref[sym] = at_fill if taker else (self.unhedged_vwap(sym, sgn(net_units)) or mid)
            return
        age = now - self.naked_since[sym]
        ref = self.naked_ref[sym] or mid
        adverse = (ref - mid) / ref * 1e4 if net_units > 0 else (mid - ref) / ref * 1e4
        if age >= lg["max_s"] or adverse >= lg["max_gap_bps"]:
            self._alert("crit", f"naked:{sym}", f"NAKED {sym} ${abs(net_units) * mid:.0f} for {age:.0f} s "
                        f"({adverse:.1f} bps adverse): past the legging limit", every=60.0)
        if age < lg["max_s"] and adverse < lg["max_gap_bps"]:
            return
        if self.hedge_busy(sym) and age < self.d["hedge"]["stale_s"] and adverse < lg["max_gap_bps"]:
            return    # a hedge in flight decides, unless it is overdue or the price ran away (audit L3, audit-2 N1)
        # naked too long or too far: cut the excess where it sits (reduce-only IOC), then cool down
        first = now >= self.cooldown_until
        if first:
            self.ledger.forced_flattens += 1
            log.error("LEGGING: %s naked %+.6f units ($%.0f) for %.1f s, %.1f bps adverse: flattening the excess",
                      sym, net_units, abs(net_units) * mid, age, adverse)
            self._alert("crit", f"flatten:{sym}", f"FORCED FLATTEN {sym}: naked ${abs(net_units) * mid:.0f} for "
                        f"{age:.0f} s, {adverse:.1f} bps adverse: the excess is being closed")
            self.journal.write("leg_flatten", sym=sym, net_units=net_units, age_s=round(age, 2),
                               adverse_bps=round(adverse, 2))
        self.cooldown_until = now + lg["cooldown_s"]
        if first:
            self.save_state()                        # a restart inside the cooldown must not re-enter (N14)
        await self._cancel_work("legging")
        mk = self.maker_hedge(sym)
        if mk is not None:                           # a resting hedge could still fill: cancel it, act next tick
            if mk.status != "cancelling":
                await self.send(self.hl, [Cancel(sym, mk.cid)])
            return
        tx_u, hl_u = self.tx.exchange.pos_units(sym), self.hl.exchange.pos_units(sym)
        net_units = tx_u + hl_u + self._hedge_inflight_units(sym)   # re-read after the await; a younger hedge IOC
        if abs(net_units) * mid <= self.tol(sym) or sgn(net_units) != sgn(tx_u + hl_u):   # still counts
            return
        if sgn(tx_u) == sgn(net_units) and self.venue_up(self.tx):
            await self._unwind(self.tx, sym, min(abs(net_units), abs(tx_u)), why="risk: legging guard (naked leg)")
        elif sgn(hl_u) == sgn(net_units) and self.venue_up(self.hl):
            await self._unwind(self.hl, sym, min(abs(net_units), abs(hl_u)), why="risk: legging guard (naked leg)")

    async def _unwind(self, leg: Leg, sym: str, units: float, why: str | None = None) -> None:
        """Reduce-only IOC on one leg, at most one slice, never more than the position, priced from the MID so a
        wide spread cannot get it vetoed by the unwind-slippage cap (audit L2). If our own resting order blocks
        it (self-cross), that market's orders are cancelled outright, whatever their status (audit H1)."""
        if units <= 0 or not self.venue_up(leg) or self.unwind_live(leg, sym):
            return
        key = (leg.name, sym)
        sp = leg.specs[sym]
        bk = leg.book(sym)
        pos = leg.exchange.pos_units(sym)
        mid = bk.mid
        if not pos or not mid:
            return
        sell = pos > 0
        slip = (self.cfg["risk"]["unwind"]["max_slippage_bps"] - 1.0) / 1e4
        raw = mid * (1 - slip) if sell else mid * (1 + slip)
        px = leg.px(sym, raw, up=sell)                   # rounded TOWARD the mid: stays inside the cap
        # sized at the LIMIT price, with a margin: the gate checks price x size there (audit-3 HIGH-1)
        size = sp.floor_sz(min(units, abs(pos), self.cfg["risk"]["max_order_usd"] * 0.98 / px))
        mn = sp.floor_sz(self.min_usd(leg, sym, mid) / px) + sp.step       # the venue's minimum, rounded up
        if size < mn:
            size = min(sp.floor_sz(abs(pos)), mn)                            # never more than the position
        if size <= 0 or size * px < self.venue_min_usd(leg, sym) * 0.999:
            return             # dust under the venue's minimum: it would be refused on every tick (audit 6, N3)
        cid = self.next_cid()
        why = why or ("delever (taker)" if self.delever and self.delever["urgent"] else "risk: unwind")
        self._unwind_busy.add(key)                       # reserved across the await: one unwind at a time (N3)
        try:
            res = await self.send(leg, [Place(sym, sell, px, size, cid, tif="ioc", reduce_only=True, tag="unwind")],
                                  why=why)
        finally:
            self._unwind_busy.discard(key)
        if res[0] is not None and res[0].ok:
            self.unwind_cid[key] = cid
            self.unwind_at[key] = self.clock()
        elif res[0] is None and leg.risk.last_veto == "self-cross":
            log.warning("unwind of %s on %s blocked by our own order: cancelling that market's orders", sym, leg.name)
            await self.send(leg, [CancelAll(sym)])       # `work` stays: _execute sees the order go (N3)

    # ------------------------------------------------------------------ guards
    def _delever_guard(self, now: float) -> None:
        """AUTO-DELEVERAGE. Each leg's liquidation distance is watched on its own (margin does not net across the
        venues). Below T (threshold_pct): every held market is trimmed on BOTH legs by one factor r, chosen so every
        leg is back at T x target_headroom: D(k) = (equity - k x maint) / (k x notional) >= T' gives
        k <= equity / (notional x T' + maint), maint implied by the venue's own distance. Trims go out as maker
        exits (the hedges follow); IOCs only if the distance keeps shrinking (urgent: below T x urgent_frac, or
        still below T after maker_wait_s). Never one leg alone: TxFlow is trimmed and the hedge follows it."""
        dl = self.d["deleverage"]
        L = self.ledger
        worst = None                                     # (distance / T, leg, sym, distance, T)
        for leg in (self.tx, self.hl):
            for s in self.markets:
                if not leg.exchange.pos_units(s):
                    continue
                ld = leg.exchange.liq_distance_pct(s)
                if ld is None:
                    continue
                attr = "worst_liq_tx" if leg is self.tx else "worst_liq_hl"
                cur = getattr(L, attr)
                setattr(L, attr, ld if cur is None else min(cur, ld))
                t = self.threshold_pct(s)
                if worst is None or ld / t < worst[0]:
                    worst = (ld / t, leg, s, ld, t)
        dv = self.delever
        if dv is not None:
            done = all(self._trim_left_usd(s) < self._trim_min_usd(s) for s in self.markets) and \
                all(self.naked_usd(s) <= self.tol(s) for s in self.markets)
            if not done and now - dv["t"] > 4 * dl["maker_wait_s"]:
                # stalled (no order could make progress): say so and let the guard start afresh (audit 5, M3)
                log.error("deleverage stalled for %.0f s: clearing it; positions %s", now - dv["t"],
                          {s: self.tx.exchange.pos_units(s) for s in self.markets})
                self.journal.write("delever_stalled", after_s=round(now - dv["t"], 1))
                self.delever = None
                self._delever_at = now
                self._delever_last_ratio = 1e9
                return
            if done:
                cost = self._cost_so_far() - dv["cost0"]
                L.delever_cost_usd += cost
                L.delever_usd += max(0.0, dv["usd0"] - self.leg_gross(self.tx))
                self.journal.write("delever_done", after_s=round(now - dv["t"], 1), cost_usd=round(cost, 4),
                                   urgent=dv["urgent"])
                log.warning("deleverage done in %.0f s (cost $%.2f)", now - dv["t"], cost)
                self.delever = None
                self._delever_at = now
                self._delever_last_ratio = worst[0] if worst is not None else 1e9
                self.save_state()
            else:
                if worst is not None and worst[0] < 1.0:     # still under T: deepen when a bigger cut is needed (L2)
                    r2 = self._trim_factor()
                    deeper = any(abs(self.tx.exchange.pos_units(s)) * r2 < abs(self.plans[s].units) * 0.95
                                 for s in self.markets if self.tx.exchange.pos_units(s))
                    if deeper:
                        self._apply_trim(r2, f"delever deeper x{r2:.2f}: {worst[1].name} {worst[2]} "
                                             f"{worst[3]:.2f}% < T {worst[4]:.2f}%", now)
                        self.journal.write("delever_deeper", factor=round(r2, 4), distance_pct=round(worst[3], 3))
                if not dv["urgent"] and worst is not None and (
                        worst[0] < dl["urgent_frac"] or (now - dv["t"] >= dl["maker_wait_s"] and worst[0] < 1.0)):
                    dv["urgent"] = True
                    L.delever_taker_events += 1
                    log.error("DELEVERAGE going taker: %s %s %.2f%% to liquidation (T %.2f%%) after %.0f s",
                              worst[1].name, worst[2], worst[3], worst[4], now - dv["t"])
                    self._alert("crit", "delever:taker", f"DELEVERAGE going taker: {worst[1].name} {worst[2]} "
                                f"{worst[3]:.2f}% to liquidation (T {worst[4]:.2f}%)")
                    self.journal.write("delever_urgent", leg=worst[1].name, sym=worst[2], distance_pct=round(worst[3], 3),
                                       threshold_pct=round(worst[4], 3))
                return
        if worst is None or worst[0] >= 1.0:
            self._delever_last_ratio = 1e9               # recovered: the next breach is judged afresh
            return
        if now - self._delever_at < dl["recheck_s"] and (
                worst[0] >= dl["urgent_frac"] or worst[0] >= self._delever_last_ratio - 1e-9):
            return     # let the venue re-price margin; urgent only on a reading that got worse since (audit 6)
        if not any(abs(self.tx.exchange.pos_units(s)) * (self.tx.mid(s) or 0.0) >= self._trim_min_usd(s)
                   for s in self.markets):
            if now - self._delever_at >= 600:            # nothing big enough to trade: say so every 10 min
                self._delever_at = now
                log.error("DELEVERAGE: %s %s %.2f%% to liquidation < T %.2f%% but every position is under a "
                          "minimum order: nothing to trim", worst[1].name, worst[2], worst[3], worst[4])
            return
        r = self._trim_factor()
        _, leg, sym, ld, t = worst
        why = f"delever x{r:.2f}: {leg.name} {sym} {ld:.2f}% to liquidation < T {t:.2f}%"
        self._apply_trim(r, why, now)
        urgent = worst[0] < dl["urgent_frac"]
        self.delever = {"t": now, "r": r, "urgent": urgent, "cost0": self._cost_so_far(),
                        "usd0": self.leg_gross(self.tx)}
        L.delever_events += 1
        if urgent:
            L.delever_taker_events += 1
        log.error("DELEVERAGE: %s; trimming both legs of every market to x%.2f (%s)", why, r,
                  "IOCs now" if urgent else "maker orders first")
        self._alert("crit" if urgent else "warn", "delever", f"DELEVERAGE: {why}; trimming both legs to x{r:.2f} "
                    f"({'IOCs now' if urgent else 'maker orders first'})")
        self.journal.write("delever", leg=leg.name, sym=sym, distance_pct=round(ld, 3), threshold_pct=round(t, 3),
                           factor=round(r, 4), urgent=urgent, move_1h_pct=self.moves.range_pct(sym),
                           plans={s: p.__dict__ for s, p in self.plans.items()})
        self.save_state()

    def _trim_factor(self) -> float:
        """r = min over legs and held markets of equity / (notional x T' + maint), maint implied by the venue's own
        distance; at most 0.95 (a trim is at least 5%). A leg whose equity reads None or <= 0 is skipped and reported:
        a bad reading must not flatten the pair (audit 5, L8)."""
        dl = self.d["deleverage"]
        r = 1.0
        for leg in (self.tx, self.hl):
            eq = leg.equity()
            for s in self.markets:
                u, mid, ld = leg.exchange.pos_units(s), leg.mid(s), leg.exchange.liq_distance_pct(s)
                if not u or not mid or ld is None:
                    continue
                if eq is None or eq <= 0:
                    log.critical("deleverage: %s equity reads %s with %s held: that leg is left out of the trim "
                                 "factor; check the venue", leg.name, eq, s)
                    continue
                n = abs(u) * mid
                maint = max(0.0, eq - ld / 100.0 * n)
                tgt = self.threshold_pct(s) * dl["target_headroom"] / 100.0
                r = min(r, eq / (n * tgt + maint))
        return max(0.0, min(r, 0.95))

    def _trim_min_usd(self, sym: str) -> float:
        return max(self.min_usd(self.tx, sym), self.min_usd(self.hl, sym))

    def _trim_left_usd(self, sym: str) -> float:
        """TxFlow notional still above the plan (0 when at or under it)."""
        mid = self.tx.mid(sym) or 0.0
        return max(0.0, abs(self.tx.exchange.pos_units(sym)) - abs(self.plans[sym].units)) * mid

    def _apply_trim(self, r: float, why: str, now: float) -> None:
        """Every held market's plan to |TxFlow position| x r. Each cut is at least one venue-minimum order, and a
        remainder smaller than one is closed too: a trim that no order can carry out never stalls (audit 5, M3)."""
        for s in self.markets:
            u = self.tx.exchange.pos_units(s)
            mid = self.tx.mid(s) or 0.0
            if not u or not mid:
                continue
            step = self.tx.specs[s].step
            mn = math.ceil(self._trim_min_usd(s) / mid / step - 1e-9) * step   # whole TxFlow steps, rounded UP
            keep = abs(u) * r
            if abs(u) - keep < mn:
                keep = max(0.0, abs(u) - mn)
            if keep * mid < self._trim_min_usd(s):
                keep = 0.0
            p = self.plans[s]
            self.plans[s] = MarketPlan(p.dir or sgn(u), keep * mid, sgn(u) * keep, now)
            self.why[s] = why

    def _cost_so_far(self) -> float:
        L = self.ledger
        return L.tx_fees + L.hl_fees + L.legging_cost

    def _leg_collateral_guard(self, now: float) -> None:
        """SINGLE-LEG COLLATERAL ALERT. Each leg on its own: its free margin under collateral.low_free_pct, or its
        liquidation distance on any held market under liq_alert_x_T x T. The imbalance alert below needs the OTHER
        leg to be over high_free_pct, which cannot happen at equal notional, so it never fired; this one does not look
        at the other leg. Says how much to move IN and which price direction hurts that leg (a short leg: rally; a
        long leg: drop). An active alert clears 2 points / 10% past its bar."""
        c = self.d["collateral"]
        active = self.leg_collateral
        for leg in (self.tx, self.hl):
            eq, f = leg.equity(), self.free_pct(leg)
            held = [s for s in self.markets if leg.exchange.pos_units(s)]
            if eq is None or f is None or not held:
                if active.pop(leg.name, None) is not None:
                    self.journal.write("collateral_leg_ok", leg=leg.name)
                continue
            on = leg.name in active
            gross = leg.gross(self.markets)
            reasons, usd, sym = [], 0.0, max(held, key=lambda s: abs(leg.exchange.pos_units(s)) * (leg.mid(s) or 0.0))
            if f < float(c["low_free_pct"]) + (2.0 if on else 0.0):
                target_free = 2.0 * float(c["low_free_pct"]) / 100.0
                need = gross / self.lev[leg.name] / max(1e-9, 1.0 - target_free) - eq
                usd = max(usd, need)
                reasons.append(f"free margin {f:.1f}% < {c['low_free_pct']:.0f}%")
            worst = None
            for s in held:
                ld = leg.exchange.liq_distance_pct(s)
                if ld is None:
                    continue
                bar = self.threshold_pct(s) * float(c["liq_alert_x_T"]) * (1.1 if on else 1.0)
                if ld < bar and (worst is None or ld / bar < worst[0]):
                    worst = (ld / bar, s, ld, bar)
            if worst is not None:
                _, sym, ld, bar = worst
                usd = max(usd, gross * (bar * 1.25 - ld) / 100.0)
                reasons.append(f"{sym} liquidation {ld:.1f}% away < {bar:.1f}%")
            if not reasons:
                if active.pop(leg.name, None) is not None:
                    log.warning("%s collateral back above its thresholds", leg.name)
                    self.journal.write("collateral_leg_ok", leg=leg.name)
                continue
            usd = max(5.0, round(max(usd, 0.0) / 5.0) * 5.0)
            u = leg.exchange.pos_units(sym)
            hurt = "a price rally" if u < 0 else "a price drop"
            other = self.hl if leg is self.tx else self.tx
            of = self.free_pct(other)
            src = other.venue if of is not None and of > float(c["high_free_pct"]) else "your wallet"
            alert = {"leg": leg.name, "sym": sym, "usd": usd, "reasons": reasons, "hurt_by": hurt, "from": src}
            new = not on
            active[leg.name] = alert
            if new or now - self._leg_coll_said.get(leg.name, -1e18) >= c["alert_every_min"] * 60:
                self._leg_coll_said[leg.name] = now
                text = (f"COLLATERAL {leg.name} {sym}: {'; '.join(reasons)}. Move about ${usd:.0f} INTO {leg.venue} "
                        f"from {src} ({leg.name} is {'short' if u < 0 else 'long'}: {hurt} hurts it). "
                        f"`rebase +{usd:.0f}` once it arrives")
                log.critical(text)
                self.journal.write("collateral_leg_alert", **alert)
                self._alert("crit", f"collateral:{leg.name}:{sym}", text)

    def _collateral_guard(self, now: float) -> None:
        """COLLATERAL-IMBALANCE ALERT: one leg's free margin under collateral.low_free_pct while the other's is over
        high_free_pct. Says how much to move where (the amount that evens out both legs' free margin); the bot never
        moves funds. Shown in `status`, the monitor (tools/dn_status.py) and the log."""
        c = self.d["collateral"]
        self._leg_collateral_guard(now)
        legs = {}
        for leg in (self.tx, self.hl):
            eq, f = leg.equity(), self.free_pct(leg)
            if eq is None or f is None:
                return
            legs[leg.name] = (leg, eq, f, leg.gross(self.markets) / self.lev[leg.name])
        alert = None
        for lo, hi in ((TX, HEDGE), (HEDGE, TX)):
            (l_leg, l_eq, l_f, l_im), (h_leg, h_eq, h_f, h_im) = legs[lo], legs[hi]
            on = self.collateral is not None and self.collateral["to"] == l_leg.venue
            band = 2.0 if on else 0.0                    # hysteresis: an active alert clears 2 points past its bar
            if l_f < c["low_free_pct"] + band and h_f > c["high_free_pct"] - band:
                # free% equal on both after moving t: l_im / (l_eq + t) = h_im / (h_eq - t)
                t = (l_im * h_eq - h_im * l_eq) / (l_im + h_im) if l_im + h_im > 0 else (h_eq - l_eq) / 2
                alert = {"from": h_leg.venue, "to": l_leg.venue, "usd": max(5.0, round(t / 5.0) * 5.0),
                         "free_pct": {TX: round(legs[TX][2], 1), HEDGE: round(legs[HEDGE][2], 1)}}
        if alert is None:
            if self.collateral is not None:
                log.warning("collateral back in balance (free margin txflow %.0f%%, hedge %.0f%%)",
                            legs[TX][2], legs[HEDGE][2])
                self.journal.write("collateral_ok", free_pct={TX: round(legs[TX][2], 1), HEDGE: round(legs[HEDGE][2], 1)})
                self.collateral = None
            return
        new = self.collateral is None or self.collateral["to"] != alert["to"]
        if new or now - self._collateral_said >= c["alert_every_min"] * 60:
            self._collateral_said = now
            log.warning("COLLATERAL: free margin txflow %.0f%%, hedge %.0f%%: move about $%.0f from %s to %s. Transfers "
                        "are manual: `rebase -%.0f` before sending, `rebase +%.0f` once it arrives",
                        legs[TX][2], legs[HEDGE][2], alert["usd"], alert["from"], alert["to"], alert["usd"],
                        alert["usd"])
            self.journal.write("collateral_alert", **alert)
        self.collateral = alert

    def _activity(self, now: float) -> None:
        """WEEKLY GENUINE-ACTIVITY FLOOR (dn.activity, off at weekly_usd 0). Paces TxFlow volume evenly over the
        epoch with carry-backed plan changes only, one slice per min_gap_h at most:
          rotate  a slice from the held market most over its carry weight to the paying market most under it;
          grow    a paying market into free room;
          relaxed (relax_entry_pct_h > 0, nothing held) the best carry, if it misses a round trip by at most that.
        A market that received a slice is not a donor for a day, and the reverse (no cycling). Nothing qualifies:
        the floor stays unmet and the journal says so. Hold-only (budget) stops it: its cost is in the budget."""
        a = self.d["activity"]
        W = float(a["weekly_usd"])
        if (W <= 0 or self.hold_only or self.delever or self.exit_all or self.flattening or self.urgent_flatten
                or self.pair_risk.halted() is not None or now - self.activity_at < a["min_gap_h"] * 3600):
            return
        L = self.ledger
        behind = W * min(1.0, (now - L.epoch) / (7 * 86400)) - L.tx_volume
        sl = float(a["slice_usd"])
        if behind < sl:
            return
        mids = {s: self.tx.mid(s) for s in self.markets if self.tx.mid(s)}
        total = self.total_target_usd()
        hold_h = turnover(self.cfg)["min_hold_h"] * 3600
        recent = self._act_last
        dirs, nets = {}, {}
        for s in self.markets:
            c, p = self.fb.carry(s), self.plans[s]
            if c is None or s not in mids or s in self.disabled:
                continue
            d = p.dir or (1 if c >= 0 else -1)
            nets[s] = self.planner.net_rate(c * d)
            if p.dir or (nets[s] >= 0 and self.planner.decide(s, p, self.fb, now)[1] == "enter"):   # re-entry cooldown
                dirs[s] = d
        held = sum(p.usd for p in self.plans.values() if p.dir)
        w = self.planner.weights({s: d for s, d in dirs.items() if nets.get(s, -1) >= 0 or self.plans[s].dir}, self.fb)
        caps = self.depth_caps()
        gap = {s: total * w.get(s, 0.0) - self.plans[s].usd for s in dirs}
        donors = [s for s in dirs if self.plans[s].dir and -gap[s] >= sl and now - self.plans[s].changed_at >= hold_h
                  and not (recent.get(s, ("", -1e18))[0] == "in" and now - recent[s][1] < 86400)]
        takers = [s for s in dirs if nets.get(s, -1) >= 0 and gap[s] >= sl and self.plans[s].usd + sl <= caps.get(s, math.inf)
                  and not (recent.get(s, ("", -1e18))[0] == "out" and now - recent[s][1] < 86400)]
        move = None
        if takers:
            to = max(takers, key=lambda s: gap[s])
            frm = max((s for s in donors if s != to), key=lambda s: -gap[s], default=None)
            if frm is not None:
                move = ("rotate", frm, to, min(sl, -gap[frm], gap[to]))
            elif total - held >= sl:
                move = ("grow", None, to, min(sl, gap[to], total - held))
        if move is None and a["relax_entry_pct_h"] > 0 and held <= 0 and nets:
            best = max(nets, key=lambda s: nets[s])
            if nets[best] >= -float(a["relax_entry_pct_h"]) and total >= sl:
                c = self.fb.carry(best)
                move = ("relaxed", None, best, sl)
                dirs[best] = 1 if c >= 0 else -1
        if move is None:
            if now - self._activity_short_said >= 6 * 3600:
                self._activity_short_said = now
                log.warning("activity floor: $%.0f behind schedule ($%.0f/week) and no carry-backed trade available",
                            behind, W)
                self.journal.write("activity_short", behind_usd=round(behind, 2), weekly_usd=W,
                                   nets={s: round(v, 6) for s, v in nets.items()})
            return
        kind, frm, to, usd = move
        if usd < self.d["hedge"]["min_usd"]:
            return
        why = (f"activity-floor {kind}: ${usd:.0f} {'from ' + frm + ' ' if frm else ''}to {to} "
               f"(net carry {nets.get(to, 0):+.5f}%/h{'' if not frm else f' vs {nets.get(frm, 0):+.5f}'}; "
               f"${behind:.0f} behind the ${W:.0f}/week floor)")
        if frm is not None:
            p = self.plans[frm]
            keep = max(p.usd - usd, 0.0)
            self.plans[frm] = MarketPlan(p.dir, keep, p.dir * keep / mids[frm], now)
            self.why[frm] = why
        p = self.plans[to]
        d = p.dir or dirs[to]
        grow = p.usd + usd
        self.plans[to] = MarketPlan(d, grow, d * grow / mids[to], now)
        self.why[to] = why
        self._act_last = {**recent, to: ("in", now), **({frm: ("out", now)} if frm else {})}
        self.activity_at = now
        L.activity_trades += 1
        log.info(why)
        self.journal.write("activity", move=kind, frm=frm, to=to, usd=round(usd, 2), behind_usd=round(behind, 2),
                           why=why)
        self.save_state()

    def _outage_guard(self, now: float) -> None:
        lim = self.d["outage"]["flatten_after_min"] * 60.0
        if lim <= 0 or self.urgent_flatten:
            return
        for down, up in ((self.tx, self.hl), (self.hl, self.tx)):
            if down.down_since is not None and up.down_since is None and now - down.down_since >= lim:
                self.urgent_flatten = True
                self.pair_risk.paused = (f"{down.name} unreachable {lim / 60:.0f} min: the {up.name} leg is being "
                                         f"flattened; check both venues, then `resume`")
                self.save_state()
                log.critical("OUTAGE: %s down for %.0f min; flattening the %s leg. When %s returns its leg is "
                             "naked: the hedger closes it (reduce-only) while the bot stays paused", down.name,
                             (now - down.down_since) / 60, up.name, down.name)
                self.journal.write("outage_flatten", down=down.name, flatten=up.name)
                self._alert("crit", "outage-flatten", f"OUTAGE: {down.name} down {lim / 60:.0f} min: flattening the "
                            f"{up.name} leg; bot paused")

    # ------------------------------------------------------------------ console helpers
    def status_line(self) -> str:
        h = self.pair_risk.halted()
        parts = [f"dn-{self.mode} {self.tx.venue}+{self.hl.venue}"]
        f2 = lambda x: "-" if x is None else f"{x:.1f}"                     # noqa: E731
        for s in self.markets:
            t, g = self.tx.exchange.pos_units(s), self.hl.exchange.pos_units(s)
            c = self.fb.carry(s)
            b = self.basis.last.get(s)
            p = self.plans[s]
            parts.append(f"{s} tx {t:+.4f} hl {g:+.4f} naked ${self.naked_usd(s):.0f} tgt "
                         f"{'L' if p.dir > 0 else 'S' if p.dir < 0 else '-'}${p.usd:.0f} "
                         f"carry {'' if c is None else f'{c:+.5f}'}%/h basis "
                         f"{'' if b is None else f'{b:+.1f}'} liq {f2(self.tx.exchange.liq_distance_pct(s))}/"
                         f"{f2(self.hl.exchange.liq_distance_pct(s))}% T {self.threshold_pct(s):.1f}%")
        eq_t, eq_h = self.tx.equity(), self.hl.equity()
        day = self.pair_risk.day_pnl(self.pair_equity())
        L = self.ledger
        lev = lambda leg, eq: "-" if not eq else f"{leg.gross(self.markets) / eq:.1f}/{self.lev[leg.name]:g}x"  # noqa: E731
        parts.append(f"eq tx {eq_t if eq_t is None else round(eq_t, 2)} hl {eq_h if eq_h is None else round(eq_h, 2)} "
                     f"day {day if day is None else round(day, 2)} lev tx {lev(self.tx, eq_t)} hl {lev(self.hl, eq_h)}"
                     + (f" req {self.hl.limiter.used()}/{self.hl.limiter.limit}" if self.hl.limiter else ""))
        parts.append(f"epoch pnl ${L.pnl_usd:+.2f} funding ${L.funding_tx + L.funding_hl:+.2f} fees "
                     f"${L.tx_fees + L.hl_fees:.2f} legging ${L.legging_cost:.2f} edge ${L.maker_edge_usd:+.2f} vol "
                     f"${L.tx_volume:,.0f}/{L.hl_volume:,.0f} avgOI ${L.oi_usd_h / L.hours if L.hours else 0:,.0f}/"
                     f"{L.hl_oi_usd_h / L.hours if L.hours else 0:,.0f} taker-hedge ${L.taker_hedge_usd:,.0f} "
                     f"delever {L.delever_events}/{L.delever_taker_events} ${L.delever_cost_usd:.2f}")
        if self.hold_only:
            parts.append(f"HOLD-ONLY ({self.hold_only.get('reason')})")
        if self.delever:
            parts.append(f"DELEVER x{self.delever['r']:.2f}{' TAKER' if self.delever['urgent'] else ''}")
        adv = self.advice()
        if adv is not None:
            parts.append(f"EVENT {getattr(adv.event, 'name', '?')} in {max(adv.starts_in_s, 0) / 60:.0f} min: new risk "
                         f"<= x{adv.leverage_scale:g} leverage, trims at T/{adv.adl_scale:g}")
        if self.collateral:
            c = self.collateral
            parts.append(f"COLLATERAL: move ~${c['usd']:.0f} {c['from']} -> {c['to']} (free % {c['free_pct']})")
        parts.append(f"halt {h[0] if h else 'no'}{' STOP' if self.stopped else ''}"
                     f"{' EXIT' if self.exit_all else ''}{' FLATTEN' if self.urgent_flatten else ''}"
                     f"{' down:' + ','.join(l.name for l in (self.tx, self.hl) if l.down_since) if (self.tx.down_since or self.hl.down_since) else ''}")
        return " | ".join(parts)

    def pos_text(self) -> str:
        rows = ["market   txflow units   hedge units   net units   naked $   tx liq%   hl liq%"]
        for s in self.markets:
            t, g = self.tx.exchange.pos_units(s), self.hl.exchange.pos_units(s)
            lt, lh = self.tx.exchange.liq_distance_pct(s), self.hl.exchange.liq_distance_pct(s)
            rows.append(f"{s:<6} {t:>14.5f} {g:>13.5f} {t + g:>11.5f} {self.naked_usd(s):>9.2f} "
                        f"{'-' if lt is None else f'{lt:.1f}':>9} {'-' if lh is None else f'{lh:.1f}':>9}")
        return "\n".join(rows)

    def orders_text(self) -> str:
        rows = []
        for leg in (self.tx, self.hl):
            for o in leg.exchange.live_orders():
                rows.append(f"  {leg.name:<7} {o.symbol:<4} {'sell' if o.is_ask else 'buy ':<4} {o.size:>10.5f} @ "
                            f"{o.price:<12} {o.tif:<9} {o.tag:<7} {o.status:<10} cid {o.cid}")
        return "resting/in-flight orders:\n" + ("\n".join(rows) if rows else "  (none)")

    def plan_text(self) -> str:
        rows = [f"turnover {self.d['turnover']} {turnover(self.cfg)}; alloc {self.d['alloc']['mode']}; "
                f"total target ${self.total_target_usd():,.0f}/leg"]
        for s in self.markets:
            p = self.plans[s]
            c, tf, hf = self.fb.carry(s), self.fb.get(TX, s), self.fb.get(HEDGE, s)
            age_h = (self.clock() - p.changed_at) / 3600 if p.changed_at else None
            net = None if c is None else self.planner.net_rate(abs(c))
            rows.append(f"  {s}: net carry after a round trip {'-' if net is None else f'{net:+.5f}'}%/h; "
                        f"exit below {self.planner.exit_threshold():+.5f}%/h")
            rows.append(f"  {s}: {'long' if p.dir > 0 else 'short' if p.dir < 0 else 'none'} TxFlow ${p.usd:,.0f} "
                        f"({p.units:+.5f} u), held {'-' if age_h is None else f'{age_h:.1f} h'}; funding %/h tx "
                        f"{tf} hl {hf} carry ema {c}; basis {self.basis.last.get(s)} ema {self.basis.ema.get(s)}")
        return "\n".join(rows)
