"""The market-making engine: one instance per account (live/testnet) or per paper variant.

Each tick, per market: evaluate kill conditions -> compute fair from the reference -> compute target
quotes (quoting.py) -> diff against our resting orders -> every resulting op passes
RiskManager.approve() -> one batch to the exchange under the request budget.

What it never does: cross its own orders, take liquidity except reduce-only unwinds, open a position
with a taker order, trade a market whose reference is stale or in conflict, or send anything while
halted. Quotes rest until the price moves; there is no timer-driven cancel/replace.
"""
from __future__ import annotations

import asyncio
import dataclasses
import heapq
import itertools
import json
import logging
import math
import os
import time
from collections import deque
from pathlib import Path
from typing import Callable

from . import alerts
from . import config as cfgmod
from .exchange import Exchange
from .journal import Journal
from .marketdata import LighterFeed
from .markets import MarketSpec
from .orders import (CID_FLOOR, MAX_CLIENT_ORDER_INDEX, Approved, Cancel, CancelAll, Fill, LiveOrder, Modify, Op,
                     Place, Veto)
from .quoting import compute_quotes
from .marketdata import Trade
from .ratelimit import SlidingWindow
from .reference import Reference, RefQuote
from .risk import RiskManager, guard_reasons
from .suspend import SuspendDetector
from .volguard import VolGuard

log = logging.getLogger("lbot.engine")
CID_EPOCH_MS = 1_767_225_600_000        # 2026-01-01T00:00:00Z
VG_PREFIXES = ("event:", "window:", "vol:")   # volatility-guard reasons (lbot/volguard.py)
CID_RESERVE = 60_000_000                # cid units (= 60 s of clock) reserved on disk ahead of the last cid issued
STALL_THRESHOLD_S = 30.0                # a loop iteration this much later than expected is a stall (sleep, RAM)
LOSS_UNTRUSTED_CAP_S = 60.0             # untrusted time tolerated inside one loss-confirm window, then halt on the last trusted equity
REST_MARK_EVERY_S = 10.0                # a blind market's REST mark is re-read this often ...
REST_MARK_MAX_AGE_S = 60.0              # ... and used while it is at most this old
FLATTEN_RETRY_S = 3.0                   # a full flatten retries its reduce-only IOC this often (an unwind: 30 s)


class CidExhausted(RuntimeError):
    """The next client order index would pass Lighter's maximum (2**48 - 1)."""


class VolEst:
    """EWMA of squared fair-price moves, scaled to a 1-minute standard deviation in bps."""

    def __init__(self, tau_s: float):
        self.tau = max(1.0, tau_s)
        self.var_per_s = 0.0
        self.last: tuple[float, float] | None = None
        self.n = 0

    def update(self, t: float, fair: float) -> None:
        if self.last is not None:
            dt = t - self.last[0]
            if dt > 0:
                r = (fair / self.last[1] - 1.0) * 1e4
                a = 1.0 - math.exp(-dt / self.tau)
                self.var_per_s += a * (r * r / dt - self.var_per_s)
                self.n += 1
        self.last = (t, fair)

    def sigma_bps(self, horizon_s: float = 60.0) -> float:
        return math.sqrt(max(0.0, self.var_per_s) * horizon_s) if self.n >= 20 else 0.0


class Engine:
    def __init__(self, *, name: str, cfg: dict, mode: str, specs: dict[str, MarketSpec],
                 feed: LighterFeed, ref: Reference, exchange: Exchange, risk: RiskManager,
                 journal: Journal, limiter: SlidingWindow, variant: dict | None = None,
                 clock: Callable[[], float] = time.time, observe_ref: bool = True):
        self.name = name
        self.cfg = cfg
        self.mode = mode
        self.specs = specs
        self.feed = feed
        self.ref = ref
        self.ex = exchange
        self.risk = risk
        self.journal = journal
        self.limiter = limiter
        self.clock = clock
        self.observe_ref = observe_ref
        self.root = cfg["_root"]
        self.rp = cfgmod.risk_params(cfg, variant)
        self.qp = {s: cfgmod.quote_params(cfg, s, variant) for s in specs}
        # a maker fill must at least pay its own fee: min_edge never below the maker fee + margin
        self.maker_fee_bps = float(getattr(exchange, "maker_fee_bps", 0.0) or 0.0)
        for q in self.qp.values():
            q["min_edge_bps"] = max(q["min_edge_bps"], self.maker_fee_bps + q.get("fee_margin_bps", 0.5)
                                    if self.maker_fee_bps > 0 else q["min_edge_bps"])
        self.lim = {**cfg["limits"], **((variant or {}).get("limits") or {})}   # paper variants may override
        # volatility guard: scheduled blackouts and the 1-minute filter only pull quotes / refuse new risk;
        # positions are never closed by it (reduce-only exits and loss halts work as before)
        self.vg = VolGuard.from_cfg(cfg, self.root, clock=clock, variant=variant)
        self.vg.on_trip = self._on_vol_trip
        vp = self.vg.p
        ne = self.vg.next_event(clock())
        log.info("[%s] volguard: event blackouts %s, windows %s, live filter %s (shadow %s), pair advice %s; "
                 "next event %s", name, "on" if self.vg.event_blackout else "off",
                 "on" if vp["windows"]["enabled"] else "off", "on" if vp["live"]["enabled"] else "off",
                 "on" if vp["live"].get("shadow") else "off", "on" if vp["pair"]["enabled"] else "off",
                 f"{ne.kind} in {(ne.start - clock()) / 3600:.1f} h" if ne else "none")
        risk.view = self
        self.vol = {s: VolEst(self.qp[s]["vol_window_s"]) for s in specs}
        self._fair: dict[str, float | None] = {s: None for s in specs}
        self._rq: dict[str, RefQuote | None] = {s: None for s in specs}
        self._guards: dict[str, list[str]] = {s: ["start"] for s in specs}
        self._bad_until: dict[str, float] = {s: 0.0 for s in specs}
        self._pull_until: dict[tuple[str, bool], float] = {}
        self._unwind_after: dict[str, float] = {s: 0.0 for s in specs}
        self._cancel_all_at = 0.0
        self._last_batch = 0.0
        self._last_cid = 0
        self._cid_path: Path | None = None
        self._cid_reserved = 0
        if mode != "paper":                 # a venue sees our cids: never reuse one across restarts
            self._cid_path = Path(self.root) / "state" / f"cid-{cfgmod.channel_name(cfg, mode)}-{name}.json"
            self._load_cid_mark()
        self._stop = False
        self.finished: str | None = None    # "stop" | "flattened": the engine ended on purpose (exit 0)
        self.flattened_positions: dict[str, float] = {}
        self._errors = 0
        tick_s = cfg["tick_ms"] / 1000.0
        self.stall = SuspendDetector(expected_s=tick_s, threshold_s=STALL_THRESHOLD_S)
        self._loss_active = False                       # equity is past the daily-loss limit and the confirm timer runs
        self._loss_trusted_s = 0.0                      # trusted time spent past the limit (the confirm timer)
        self._loss_untrusted_s = 0.0                    # untrusted time inside this window (paused timer, capped)
        self._loss_last_t: float | None = None
        self._loss_last_eq: float | None = None         # the last trusted equity past the limit
        self._blind_since: dict[str, float] = {}        # sym -> since when a held market has had no trusted book
        self._blind_alert_at: dict[str, float] = {}
        self._rest_marks: dict[str, tuple[float, float]] = {}      # sym -> (REST mark, when)
        self._rest_poll_at: dict[str, float] = {}
        self._mark_ov: dict[str, float] = {}            # REST marks standing in for blind books
        self._loss_alerted = False
        self._halt_key: str | None = None
        self._flatten_since: float | None = None
        self._flatten_alert_at = 0.0
        self._markouts: list = []                      # heap of (due, seq, horizon, fill): due order, not fill order
        self._mo_seq = itertools.count()
        self.markouts_skipped = 0
        self.mo_sum: dict[int, float] = {}
        self.mo_n: dict[int, int] = {}
        self.edge_sum = 0.0
        self.edge_n = 0
        self.t_start = clock()
        self.ticks = 0
        self.up_ticks = {s: 0 for s in specs}          # ticks with both sides resting
        self.live_ticks = {s: 0 for s in specs}
        self.sent = {"place": 0, "modify": 0, "cancel": 0, "batches": 0}
        self.deferred = 0
        self.last_status = 0.0
        self.max_abs_inv = {s: 0.0 for s in specs}
        self.min_inv = {s: 0.0 for s in specs}
        self.max_inv = {s: 0.0 for s in specs}
        self.fills_n = 0
        self.guard_secs: dict[str, float] = {}
        self.disabled: set[str] = set()                 # console `quote off <market>`
        self._dec: dict[str, object] = {}
        self._tape: dict[str, deque] = {sym: deque() for sym in specs}     # (t, signed USD) of Lighter trades
        self._flow_abs = {sym: 0.0 for sym in specs}
        self._flow_t = {sym: 0.0 for sym in specs}
        self._post_fill_until: dict[tuple[str, bool], float] = {}
        self.pulls = {"slow": 0, "fast": 0, "flow": 0}
        self._veto_logged: dict[tuple, float] = {}
        feed.on_trades.append(self._on_tape)
        self._half_sum = {s: 0.0 for s in specs}
        self._half_n = {s: 0 for s in specs}
        exchange.on_fill = self._on_fill

    # ------------------------------------------------------------------ RiskView
    def now(self) -> float: return self.clock()
    def fair(self, sym): return self._fair.get(sym)
    def mark(self, sym): return self._mark_ov.get(sym) or self.feed.books[sym].mid
    def pos_units(self, sym): return self.ex.pos_units(sym)
    def live_orders(self, sym=None): return self.ex.live_orders(sym)
    def equity(self): return self.ex.equity()
    def liq_distance_pct(self, sym): return self.ex.liq_distance_pct(sym)
    def guard_reasons(self, sym): return self._guards.get(sym, ["unknown"])
    def order(self, cid): return self.ex.order(cid)

    # ------------------------------------------------------------------ tape
    def _on_tape(self, sym: str, trades: list[Trade]) -> None:
        if sym not in self._tape:
            return
        now = self.clock()
        d = self._tape[sym]
        for t in trades:
            d.append((now, (1.0 if t.taker_is_buy else -1.0) * t.price * t.size))
        while d and d[0][0] < now - 30.0:
            d.popleft()

    def flow(self, sym: str, window_s: float) -> float:
        """Signed taker flow on Lighter over the last window (USD): + buyers lifting, - sellers hitting."""
        lim = self.clock() - window_s
        return sum(v for t, v in self._tape[sym] if t >= lim)

    # ------------------------------------------------------------------ helpers
    def new_cid(self) -> int:
        """A client order index no earlier order of ours (this run or any previous one) has used, inside Lighter's
        range [1, 2**48 - 1] (we stay in [CID_FLOOR, max], orders.is_own_cid). It follows the clock
        ((ms since 2026-01-01) * 1000, so 1000 per ms), and on testnet/live a block of cids is reserved on disk
        ahead of what has been issued (CID_RESERVE), so a restart, or a clock that moved backwards, starts above
        every cid ever sent. Raises CidExhausted at the range's end instead of wrapping or truncating."""
        c = (int(self.clock() * 1000) - CID_EPOCH_MS) * 1000
        nxt = max(self._last_cid + 1, c, CID_FLOOR)
        if nxt > MAX_CLIENT_ORDER_INDEX:
            raise CidExhausted(f"client order index {nxt} is past Lighter's maximum {MAX_CLIENT_ORDER_INDEX}")
        if self._cid_path is not None and nxt > self._cid_reserved:
            self._reserve_cids(nxt)
        self._last_cid = nxt
        return nxt

    def _load_cid_mark(self) -> None:
        try:
            if self._cid_path.exists():
                self._cid_reserved = int(json.loads(self._cid_path.read_text(encoding="utf-8"))["reserved"])
                self._last_cid = max(self._last_cid, self._cid_reserved)
        except (OSError, ValueError, KeyError, TypeError):
            log.error("[%s] cid state file %s unreadable: starting from the clock", self.name, self._cid_path)
            try:
                self._cid_path.replace(self._cid_path.with_name(self._cid_path.name + f".corrupt-{int(time.time())}"))
            except OSError:
                pass

    def _reserve_cids(self, nxt: int) -> None:
        """Persist the end of the next block of cids BEFORE any of them is used. Fails closed: a write error
        raises, the tick fails, and repeated failures pause the engine."""
        new = min(nxt + CID_RESERVE, MAX_CLIENT_ORDER_INDEX)
        self._cid_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._cid_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"reserved": new}), encoding="utf-8")
        os.replace(tmp, self._cid_path)
        self._cid_reserved = new

    def inv_usd(self, sym: str) -> float:
        m = self.mark(sym)
        return self.pos_units(sym) * m if m else 0.0

    def _on_fill(self, f: Fill) -> None:
        fair = self._fair.get(f.symbol)
        f = dataclasses.replace(f, fair=fair)
        self.fills_n += 1
        side = -1 if f.is_ask else 1
        edge_bps = None
        if fair and f.maker:
            edge_bps = side * (fair - f.price) / f.price * 1e4
            self.edge_sum += edge_bps
            self.edge_n += 1
        if self.cfg["paper"]["mark_outs_s"]:
            for h in self.cfg["paper"]["mark_outs_s"]:
                heapq.heappush(self._markouts, (f.ts + h, next(self._mo_seq), h, f))
        q = self.qp.get(f.symbol)
        if q and q["post_fill_bps"] > 0 and f.maker:
            self._post_fill_until[(f.symbol, f.is_ask)] = f.ts + q["post_fill_s"]
        bk = self.feed.books.get(f.symbol)
        self.journal.write("fill", sym=f.symbol, side="sell" if f.is_ask else "buy", px=f.price,
                           size=f.size, usd=round(f.price * f.size, 4), fee=f.fee_usd, cid=f.cid,
                           maker=f.maker, fair=fair, edge_bps=edge_bps,
                           pos=self.pos_units(f.symbol), engine=self.name, cp=f.counterparty,
                           refmv250=round(self.ref.move_bps(f.symbol, 0.25), 3),
                           refmv1s=round(self.ref.move_bps(f.symbol, 1.0), 3),
                           flow1s=round(self.flow(f.symbol, 1.0), 1) if f.symbol in self._tape else None,
                           imb=None if bk is None or bk.imbalance() is None else round(bk.imbalance(), 3))

    def _process_markouts(self, now: float) -> None:
        while self._markouts and self._markouts[0][0] <= now:
            due, _, h, f = heapq.heappop(self._markouts)
            mid = self.mark(f.symbol)
            if not mid or now - due > 5.0:          # missed (sleep, stall): the price then is unknown, skip
                self.markouts_skipped += 1
                continue
            side = -1 if f.is_ask else 1
            mo = side * (mid - f.price) / f.price * 1e4
            self.mo_sum[h] = self.mo_sum.get(h, 0.0) + mo
            self.mo_n[h] = self.mo_n.get(h, 0) + 1
            self.journal.write("markout", sym=f.symbol, h=h, bps=round(mo, 3), engine=self.name)

    # ------------------------------------------------------------------ guards
    def _eval_guards(self, sym: str, now: float) -> None:
        bk = self.feed.books[sym]
        if self.observe_ref and bk.ready and bk.mid:
            self.ref.observe_lighter(sym, bk.mid)
        rq = self.ref.quote(sym)
        self._rq[sym] = rq
        if rq is not None:
            self.vg.observe(sym, rq.fair, now)
        gp = {**self.rp, "max_div_bps_ref": self.cfg["ref"]["max_div_bps"]}
        r = guard_reasons(book=bk, ref=rq, now=now, book_now=self.feed.clock(), p=gp,
                          liq_distance_pct=self.liq_distance_pct(sym))
        r = r + self.vg.reasons(sym, now)
        if sym in self.disabled:
            r = ["disabled"] + r
        if not self.ex.healthy():
            r = r + ["exchange-unhealthy"]
        prev = self._guards[sym]
        if r:
            self._bad_until[sym] = now + 3.0
            self._guards[sym] = r
        elif now < self._bad_until[sym]:
            self._guards[sym] = ["hold"]
        else:
            self._guards[sym] = []
        if bool(prev) != bool(self._guards[sym]) or (prev and self._guards[sym] and prev[0] != self._guards[sym][0]):
            self.journal.write("guard", sym=sym, reasons=self._guards[sym], engine=self.name)
            log.info("[%s] %s guard: %s", self.name, sym, self._guards[sym] or "clear")
        for g in self._guards[sym]:
            self.guard_secs[f"{sym}:{g}"] = self.guard_secs.get(f"{sym}:{g}", 0.0) + self.cfg["tick_ms"] / 1000
        self._fair[sym] = rq.fair if (rq and not any(x for x in self._guards[sym] if x not in ("hold",))) else \
            (rq.fair if rq else None)

    def _on_vol_trip(self, sym: str, kind: str, rng: float, move: float) -> None:
        """A minute crossed the live thresholds: journaled whether or not the filter is enforced (shadow)."""
        self.journal.write("volguard", sym=sym, trip=kind, range_bps=round(rng, 1), move_bps=round(move, 1),
                           enforced=bool(self.vg.p["live"]["enabled"]), engine=self.name)

    # ------------------------------------------------------------------ planning
    def _own(self, sym: str, is_ask: bool) -> list[LiveOrder]:
        return sorted((o for o in self.live_orders(sym) if o.is_ask == is_ask and o.tag == "quote"),
                      key=lambda o: o.created)

    def plan_market(self, sym: str, now: float) -> tuple[list[Op], list[Op]]:
        """(urgent_ops, routine_ops) for one market. Urgent = removing quotes that are unsafe right
        now (kill conditions, toxic move, quote inside min_edge): sent at once, from the reserve."""
        ops: list[Op] = []
        urg: list[Op] = []
        orders = [o for o in self.live_orders(sym)]
        guards = self._guards[sym]
        if guards and all(g.startswith(VG_PREFIXES) for g in guards):
            return self.plan_reducing(sym)
        if guards:
            for o in orders:
                if o.status != "cancelling" and o.tag in ("quote", "reduce"):
                    urg.append(Cancel(sym, o.cid))
            return urg, ops
        for o in orders:                                   # a blackout's reducing quote ends with the blackout
            if o.tag == "reduce" and o.status != "cancelling":
                urg.append(Cancel(sym, o.cid))
        fair = self._fair[sym]
        bk = self.feed.books[sym]
        mid = bk.mid
        if fair is None or mid is None:
            return urg, ops
        q = self.qp[sym]
        self.vol[sym].update(now, fair)
        # toxicity guard: the reference just jumped toward one of our quotes
        mv = self.ref.move_bps(sym, q["pull_window_s"])
        if mv >= q["pull_move_bps"]:
            self._pull_until[(sym, True)] = now + q["pull_hold_s"]       # price rising: asks in danger
            self.pulls["slow"] += 1
        elif mv <= -q["pull_move_bps"]:
            self._pull_until[(sym, False)] = now + q["pull_hold_s"]
            self.pulls["slow"] += 1
        if q["fast_move_bps"] > 0:                                       # same idea, much faster and finer
            fv = self.ref.move_bps(sym, q["fast_window_s"])
            if abs(fv) >= q["fast_move_bps"]:
                key = (sym, fv > 0)
                if now >= self._pull_until.get(key, 0.0):
                    self.pulls["fast"] += 1
                self._pull_until[key] = max(self._pull_until.get(key, 0.0), now + q["fast_hold_s"])
        if q["flow_k"] > 0:                                              # Lighter's own tape runs one way
            f1 = self.flow(sym, q["flow_window_s"])
            dt = max(0.0, now - self._flow_t[sym]) if self._flow_t[sym] else 0.0
            self._flow_t[sym] = now
            thr = max(q["flow_min_usd"], q["flow_k"] * self._flow_abs[sym])
            if abs(f1) >= thr:
                key = (sym, f1 > 0)
                if now >= self._pull_until.get(key, 0.0):
                    self.pulls["flow"] += 1
                self._pull_until[key] = max(self._pull_until.get(key, 0.0), now + q["flow_hold_s"])
            a = 1.0 - math.exp(-dt / 300.0) if dt else 0.0
            self._flow_abs[sym] += a * (abs(f1) - self._flow_abs[sym])
        pull_ask = now < self._pull_until.get((sym, True), 0.0)
        pull_bid = now < self._pull_until.get((sym, False), 0.0)
        inv = self.inv_usd(sym)
        # the per-market cap shrinks as the other markets use up the gross budget, so the quoting
        # maths (not a stream of vetoes) stops the side that would breach it
        others = sum(self.risk.worst_abs_usd(s2) for s2 in self.specs if s2 != sym)
        room = max(0.0, self.rp["max_gross_usd"] - others - abs(inv))
        cap = self.rp["max_inventory_usd"]
        bid_x = q["post_fill_bps"] if now < self._post_fill_until.get((sym, False), 0.0) else 0.0
        ask_x = q["post_fill_bps"] if now < self._post_fill_until.get((sym, True), 0.0) else 0.0
        dec = compute_quotes(self.specs[sym], fair, bk.best_bid, bk.best_ask, inv, self.vol[sym].sigma_bps(),
                             q, cap, self.rp["soft_inv_frac"], pull_bid, pull_ask, bid_x, ask_x, room)
        self._dec[sym] = dec
        for is_ask, tgt in ((False, dec.bid), (True, dec.ask)):
            mine = self._own(sym, is_ask)
            for extra in mine[1:]:                                   # never more than one per side
                if extra.status != "cancelling":
                    urg.append(Cancel(sym, extra.cid))
            lo = mine[0] if mine else None
            if lo is None:
                if tgt is not None:
                    ops.append(Place(sym, is_ask, tgt.price, tgt.size, self.new_cid(), "post_only", False, "quote"))
                continue
            if lo.status == "cancelling":
                continue
            if tgt is None:
                (urg if (pull_ask if is_ask else pull_bid) else ops).append(Cancel(sym, lo.cid))
                continue
            if lo.status == "pending":
                continue
            # Asymmetric repricing: a quote that fair has moved TOWARD loses edge, so it follows
            # quickly; one that fair has moved AWAY from only costs fill chance, so it waits until it
            # is far off. This keeps updates (and the 60 req/min budget) for moves that matter.
            sign = 1.0 if not is_ask else -1.0
            danger_bps = sign * (lo.price - tgt.price) / fair * 1e4       # >0: quote now too close to fair
            th_near = max(q["reprice_bps"], q["reprice_frac"] * dec.half_spread_bps)
            th_far = max(q["reprice_far_bps"], q["reprice_far_frac"] * dec.half_spread_bps)
            size_diff = abs(tgt.size - lo.size) / tgt.size
            too_old = now - lo.modified > q["max_order_age_s"]
            aggressive = ((not is_ask and lo.price > fair * (1 - q["min_edge_bps"] / 1e4) + 1e-9) or
                          (is_ask and lo.price < fair * (1 + q["min_edge_bps"] / 1e4) - 1e-9))
            want = (danger_bps >= th_near or -danger_bps >= th_far or size_diff > 0.5 or too_old)
            if want and (aggressive or now - lo.modified >= q["min_rest_s"]):
                (urg if aggressive else ops).append(Modify(sym, lo.cid, tgt.price, tgt.size, is_ask))
        return urg, ops

    def plan_reducing(self, sym: str) -> tuple[list[Op], list[Op]]:
        """While ONLY the volatility guard blocks a market: no new risk, but inventory is not frozen either. All
        quotes come down except one post-only, reduce-only order on the side that shrinks the position, at the
        normal half-spread from fair (never through the touch, never larger than the position). The guard
        itself never closes anything: this order only fills if the market comes to it."""
        urg: list[Op] = []
        ops: list[Op] = []
        sp, bk, q, fair = self.specs[sym], self.feed.books[sym], self.qp[sym], self._fair[sym]
        pos = self.pos_units(sym)
        target = None
        if fair and bk.ready and abs(pos) >= sp.min_base:
            is_ask = pos > 0
            half = q["half_spread_bps"] / 1e4
            px = sp.ceil_px(fair * (1 + half)) if is_ask else sp.floor_px(fair * (1 - half))
            if is_ask and bk.best_bid is not None:
                px = max(px, sp.ceil_px(bk.best_bid + sp.tick))
            if not is_ask and bk.best_ask is not None:
                px = min(px, sp.floor_px(bk.best_ask - sp.tick))
            size = sp.floor_sz(min(q["size_usd"] / fair, abs(pos)))
            if size >= max(sp.min_size(px), sp.min_base):
                target = (is_ask, px, size)
        keep = None
        for o in self.live_orders(sym):
            if o.status == "cancelling":
                continue
            if target and keep is None and o.tag == "reduce" and o.is_ask == target[0]:
                keep = o
            else:
                urg.append(Cancel(sym, o.cid))
        if target is None:
            return urg, ops
        is_ask, px, size = target
        if keep is None:
            ops.append(Place(sym, is_ask, px, size, self.new_cid(), "post_only", True, "reduce"))
        elif keep.status != "pending" and (abs(keep.price - px) / fair * 1e4 > q["reprice_far_bps"]
                                           or keep.size > abs(pos) + 1e-12):
            ops.append(Modify(sym, keep.cid, px, size, is_ask))
        return urg, ops

    def plan_unwind(self, sym: str, now: float, *, full: bool = False) -> list[Op]:
        """Reduce-only taker order, only when inventory is near the cap (or `full` = flatten).
        Our own quotes on the side it would hit are cancelled FIRST, and the IOC is only sent once
        none of them is left: an unwind must never trade against our own resting order. The IOC is sent whole,
        whatever max_order_usd says: risk.approve exempts reduce-only IOCs from that cap (see the comment
        there), so a flatten of a $400 position with a $150 cap is one order, not a veto."""
        u = self.rp["unwind"]
        if not full and not u["enabled"]:
            return []
        bk = self.feed.books[sym]
        mid = bk.mid
        if not self._book_trusted(sym):
            mid = self._mark_ov.get(sym)         # a blind book: price the exit off the REST mark, or not at all
            if mid is None:
                return []
        pos = self.pos_units(sym)
        inv = pos * mid
        cap = self.rp["max_inventory_usd"]
        if full:
            if abs(inv) < 1e-9 or abs(pos) < self.specs[sym].min_base:
                return []
            reduce_units = abs(pos)
        else:
            if abs(inv) < u["trigger_frac"] * cap:
                return []
            reduce_units = (abs(inv) - u["target_frac"] * cap) / mid
        if now < self._unwind_after[sym]:
            return []
        sp = self.specs[sym]
        size = min(sp.floor_sz(reduce_units), sp.floor_sz(abs(pos)))
        if size < sp.min_base:
            return []
        is_ask = pos > 0                       # long -> sell
        slip = u["max_slippage_bps"] * 0.5
        limit = sp.floor_px(mid * (1 - slip / 1e4)) if is_ask else sp.ceil_px(mid * (1 + slip / 1e4))
        # opposite-side orders could trade with the IOC; a resting reduce-only order on our side could
        # fill together with it and overshoot the position: both go first
        opp = [o for o in self.live_orders(sym) if o.is_ask != is_ask or o.tag == "reduce"]
        if opp:
            return [Cancel(sym, o.cid) for o in opp if o.status != "cancelling"]
        # any quote on our own side stays: it cannot be hit by our sell
        self._unwind_after[sym] = now + (FLATTEN_RETRY_S if full else 30.0)
        return [Place(sym, is_ask, limit, size, self.new_cid(), "ioc", True, "flatten" if full else "unwind")]

    # ------------------------------------------------------------------ dispatch
    async def dispatch(self, ops: list[Op], *, urgent: bool, now: float) -> None:
        seen: set = set()
        uniq: list[Op] = []
        for op in ops:                                   # one cancel per order per batch, however many reasons
            k = (type(op).__name__, getattr(op, "symbol", None), getattr(op, "cid", None)) \
                if isinstance(op, (Cancel, CancelAll)) else None
            if k is not None and k in seen:
                continue
            if k is not None:
                seen.add(k)
            uniq.append(op)
        ops = uniq
        if not ops:
            return
        only_cancels = all(isinstance(o, (Cancel, CancelAll)) for o in ops)
        if not urgent and not only_cancels and now - self._last_batch < self.lim["min_batch_gap_s"]:
            return
        approved: list[Approved] = []
        for op in sorted(ops, key=lambda o: 0 if isinstance(o, (Cancel, CancelAll)) else
                         1 if isinstance(o, Modify) else 2):
            try:
                # earlier ops of this same batch count toward this one's caps and self-cross check
                approved.append(self.risk.approve(op, batch=approved))
            except Veto as v:
                k = (v.reason, getattr(op, "symbol", None))
                if now - self._veto_logged.get(k, -1e9) >= 10.0:          # counted always, logged at most every 10 s
                    self._veto_logged[k] = now
                    self.journal.write("veto", reason=v.reason, op=type(op).__name__,
                                       sym=getattr(op, "symbol", None), engine=self.name,
                                       n=self.risk.vetoes.get(v.reason, 0))
        if not approved:
            return
        reserve = 0 if (urgent or only_cancels) else self.lim["reserve"]
        per_tx = self.lim.get("count", "tx") == "tx"
        for k in range(0, len(approved), 12):
            chunk = approved[k:k + 12]
            # conservative by default: every transaction in a batch spends one unit of the 60/min budget
            if not self.limiter.try_acquire(len(chunk) if per_tx else 1, reserve=reserve if k == 0 else 0):
                if k == 0:
                    self.deferred += 1
                break
            if k == 0:
                self._last_batch = now
            rep = await self.ex.submit(chunk)
            self.sent["batches"] += 1
            for a, r in zip(chunk, rep.results):
                kind = type(a.op).__name__.lower()
                self.sent["cancel" if kind.startswith("cancel") else kind] += 1
                self.journal.write("op", what=kind, sym=getattr(a.op, "symbol", None),
                                   cid=getattr(a.op, "cid", None), px=getattr(a.op, "price", None),
                                   size=getattr(a.op, "size", None),
                                   side=("ask" if getattr(a.op, "is_ask", None) else "bid")
                                   if hasattr(a.op, "is_ask") else None,
                                   ok=r.ok, detail=r.detail, engine=self.name)
            if rep.rate_limited:
                # Lighter's 429 is a 60 s firewall ban; TxFlow's is a per-second bucket with Retry-After
                n = self.limiter.note_breach(rep.retry_after if rep.retry_after is not None else 60.0)
                self.risk.note_rate_breach(n)
                break

    # ------------------------------------------------------------------ the tick
    async def tick(self) -> None:
        now = self.clock()
        self.ticks += 1
        if hasattr(self.ex, "advance"):
            self.ex.advance(now)
        await self._watch_blind(now)
        self.risk.tick_day(self.risk_equity(now))
        self.risk.exchange_halt = getattr(self.ex, "fatal", None)
        for sym in self.specs:
            self._eval_guards(sym, now)
        self._process_markouts(now)
        for sym in self.specs:
            iv = self.inv_usd(sym)
            self.max_abs_inv[sym] = max(self.max_abs_inv[sym], abs(iv))
            self.min_inv[sym] = min(self.min_inv[sym], iv)
            self.max_inv[sym] = max(self.max_inv[sym], iv)
        stuck = self.ex.stuck_cancels(now) if hasattr(self.ex, "stuck_cancels") else []
        if stuck:
            await self.dispatch([a.op for a in stuck], urgent=True, now=now)
        h = self.risk.halted()
        self._note_halt(h)
        if h is not None:
            await self._halt_actions(h, now)
            self._after_halt(h, now)
            return
        self._flatten_since = None
        self._flatten_alert_at = 0.0
        urgent_ops: list[Op] = []
        routine_ops: list[Op] = []
        for sym in self.specs:
            u, r = self.plan_market(sym, now)
            urgent_ops += u
            routine_ops += r
            urgent_ops += self.plan_unwind(sym, now)
            urgent_ops += self.plan_blind_flatten(sym, now)
        # uptime bookkeeping
        for sym, dec in self._dec.items():
            if not self._guards[sym]:
                self._half_sum[sym] += dec.half_spread_bps
                self._half_n[sym] += 1
        for sym in self.specs:
            lo = self.live_orders(sym)
            if any(o.tag == "quote" for o in lo):
                self.live_ticks[sym] += 1
            if any(o.tag == "quote" and o.is_ask and o.status == "open" for o in lo) and \
                    any(o.tag == "quote" and not o.is_ask and o.status == "open" for o in lo):
                self.up_ticks[sym] += 1
        if urgent_ops:
            await self.dispatch(urgent_ops, urgent=True, now=now)
        if routine_ops:
            await self.dispatch(routine_ops, urgent=False, now=now)
        if now - self.last_status >= 30.0:
            self.last_status = now
            self.journal.write("status", **self.status_dict())

    async def _halt_actions(self, h: tuple[str, bool], now: float) -> None:
        reason, allow_reduce = h
        live = [o for o in self.live_orders() if o.status != "cancelling"]
        if live and now - self._cancel_all_at >= 5.0:
            self._cancel_all_at = now
            await self.dispatch([CancelAll(None)], urgent=True, now=now)
        if allow_reduce and not self.live_orders():
            ops: list[Op] = []
            for sym in self.specs:
                ops += self.plan_unwind(sym, now, full=True)
            await self.dispatch(ops, urgent=True, now=now)
        if now - self.last_status >= 30.0:
            self.last_status = now
            self.journal.write("status", halted=reason, **self.status_dict())

    # ------------------------------------------------------------------ blind feed
    def _book_trusted(self, sym: str) -> bool:
        bk = self.feed.books[sym]
        return bool(bk.ready and bk.mid is not None and not bk.crossed
                    and self.feed.clock() - bk.updated <= self.rp["book_stale_s"])

    def _held(self, sym: str) -> bool:
        return abs(self.pos_units(sym)) >= 1e-12 or bool(self.live_orders(sym))

    def blind_syms(self) -> list[str]:
        """Held markets (position or resting orders) that have had no trusted book for > risk.blind_alert_s."""
        now = self.clock()
        lim = float(self.rp["blind_alert_s"])
        return [s for s, t in self._blind_since.items() if now - t >= lim]

    async def _watch_blind(self, now: float) -> None:
        """Stage 1 (> blind_alert_s without a trusted book on a held market): crit alert `blind:<sym>`, unhealthy
        heartbeat (loop_once). Stage 2: read a REST mark every REST_MARK_EVERY_S and use it for equity, the loss
        check and the exit price. Stage 3 (> blind_flatten_s, testnet/live) is plan_blind_flatten."""
        ov: dict[str, float] = {}
        for sym in self.specs:
            if self._book_trusted(sym) or not self._held(sym):
                if self._blind_since.pop(sym, None) is not None:
                    self.journal.write("blind_clear", sym=sym, engine=self.name)
                    self._blind_alert_at.pop(sym, None)
                continue
            since = self._blind_since.setdefault(sym, now)
            if now - since < float(self.rp["blind_alert_s"]):
                continue
            if now - self._blind_alert_at.get(sym, -1e9) >= 30.0:
                self._blind_alert_at[sym] = now
                pos = self.pos_units(sym)
                self.journal.write("blind", sym=sym, seconds=round(now - since), pos=pos, engine=self.name)
                self._alert("crit", f"blind:{sym}", f"BLIND on {sym}: no trusted order book for {now - since:.0f} s "
                            f"with position {pos:+.6f} / {len(self.live_orders(sym))} order(s): loss halt and exits "
                            "need a REST mark")
            fetch = getattr(self.ex, "fetch_rest_mark", None)
            if fetch is not None and now - self._rest_poll_at.get(sym, -1e9) >= REST_MARK_EVERY_S:
                self._rest_poll_at[sym] = now
                try:
                    m = await asyncio.wait_for(fetch(sym), 3.0)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    m = None
                    log.warning("[%s] REST mark for %s failed: %r", self.name, sym, e)
                if m and m > 0:
                    self._rest_marks[sym] = (float(m), now)
            rm = self._rest_marks.get(sym)
            if rm is not None and now - rm[1] <= REST_MARK_MAX_AGE_S:
                ov[sym] = rm[0]
        self._mark_ov = ov
        self.ex.mark_override = ov

    def plan_blind_flatten(self, sym: str, now: float) -> list[Op]:
        """Stage 3: a held market blind for > risk.blind_flatten_s on testnet/live, with a fresh REST mark: close it
        with a reduce-only IOC priced off that mark (plan_unwind's slippage limit applies)."""
        t = self._blind_since.get(sym)
        if t is None or self.mode == "paper" or now - t < float(self.rp["blind_flatten_s"]):
            return []
        if sym not in self._mark_ov or abs(self.pos_units(sym)) < self.specs[sym].min_base:
            return []
        ops = self.plan_unwind(sym, now, full=True)
        if any(isinstance(o, Place) for o in ops):
            self.journal.write("blind_flatten", sym=sym, mark=self._mark_ov[sym], engine=self.name)
            self._alert("crit", f"blind-flatten:{sym}", f"BLIND {now - t:.0f} s on {sym}: flattening off the REST mark "
                        f"{self._mark_ov[sym]}")
        return ops

    # ------------------------------------------------------------------ trusted equity
    def trusted_equity(self, now: float | None = None) -> float | None:
        """Equity, or None while it cannot be trusted for a loss decision: a market with a position has no
        fresh, sane book (not ready, no mid, crossed, stale), or the venue adapter reports a position it had no
        mark for. A missing mark drops that position's unrealized P&L, and a hedged or round-tripped book then
        reads as a loss (pair bot, 26 Oct: four false $10-21 halts, each in the minute a feed reconnected)."""
        eq = self.equity()
        if eq is None:
            return None
        for sym in self.specs:
            if abs(self.pos_units(sym)) < 1e-12:
                continue
            if not self._book_trusted(sym) and sym not in self._mark_ov:
                return None                      # (a fresh REST mark stands in for a blind book)
        mm = getattr(self.ex, "marks_missing", None)
        if mm is not None and mm():
            return None
        return eq

    def risk_equity(self, now: float) -> float | None:
        """What the daily-loss check sees. Trusted equity, and once it is past the limit, nothing until the loss has
        held for risk.loss_confirm_s of TRUSTED time (a real loss persists, a mark glitch does not). Untrusted
        ticks PAUSE that timer instead of clearing it (a flapping feed must not defeat the halt), but at most
        LOSS_UNTRUSTED_CAP_S of untrusted time is tolerated inside one window: after that the loss halts on the last
        trusted equity. None also stops the 00:00 UTC day roll from taking a start equity missing marks, and from
        rolling while a loss-halt flatten is unfinished (the roll would clear the halt)."""
        rk = self.risk
        if rk.loss_halt and rk.day_key != rk.utc_day() and not self.is_flat():
            return None
        eq = self.trusted_equity(now)
        dt = 0.0 if self._loss_last_t is None else max(0.0, now - self._loss_last_t)
        self._loss_last_t = now
        if eq is None:
            if self._loss_active:
                self._loss_untrusted_s += dt
                if self._loss_untrusted_s >= LOSS_UNTRUSTED_CAP_S and self._loss_last_eq is not None:
                    return self._loss_last_eq
            return None
        if (rk.start_equity is not None and rk.day_key == rk.utc_day()
                and eq - rk.start_equity <= -float(rk.p["daily_loss_usd"])):
            if self._loss_active:
                self._loss_trusted_s += dt
            self._loss_active = True
            self._loss_last_eq = eq
            if self._loss_trusted_s < float(self.rp.get("loss_confirm_s", 0.0)):
                return None
            return eq
        self._loss_active = False
        self._loss_trusted_s = self._loss_untrusted_s = 0.0
        self._loss_last_eq = None
        return eq

    # ------------------------------------------------------------------ alerts, flatten, kill files
    def _alert(self, level: str, key: str, text: str) -> None:
        try:
            alerts.alert(level, key, f"[{self.name}] {text}")
        except Exception:  # noqa: BLE001 - an alert must never stop the kill path
            log.exception("[%s] alert failed", self.name)

    def _note_halt(self, h: tuple[str, bool] | None) -> None:
        """Alert when a halt starts (once per kind): daily loss is crit; FLATTEN / STOP / console kill and the
        other halts are warn."""
        rk = self.risk
        if not rk.loss_halt:
            self._loss_alerted = False           # the day rolled / the halt cleared: the next one alerts again
        if rk.loss_halt and not self._loss_alerted:
            self._loss_alerted = True
            self._alert("crit", "halt:daily-loss", f"DAILY-LOSS HALT: {rk.loss_halt}")
        if h is None:
            self._halt_key = None
            return
        reason = h[0]
        if reason == "FLATTEN file":
            key = "kill:flatten-file"
        elif reason == "STOP file":
            key = "kill:stop-file"
        elif rk.paused and reason == rk.paused and "console" in reason:
            key = "kill:console"
        else:
            key = "halt:" + reason.split()[0].lower()
        if key == self._halt_key:
            return
        self._halt_key = key
        if reason.startswith("daily loss"):
            return                                                          # the crit alert above
        self.journal.write("halt", reason=reason, reduce_only=h[1], engine=self.name)
        self._alert("warn", key, f"{reason}: no new risk" + (", flattening" if h[1] else ", cancelling"))

    def is_flat(self) -> bool:
        """No resting order and no position above the venue's minimum size (dust below it cannot be closed)."""
        return not self.live_orders() and all(abs(self.pos_units(s)) < self.specs[s].min_base for s in self.specs)

    def begin_flatten(self, reason: str) -> None:
        """Flatten-only mode without a file (a clean exit): no new risk, cancel all, close every position."""
        self.risk.paused = reason
        self.risk.flatten = True

    def _after_halt(self, h: tuple[str, bool], now: float) -> None:
        reason, reduce_ok = h
        if reduce_ok and not self.is_flat():
            # a flatten that takes long is an emergency: crit once the timeout passes, then every flatten_alert_every_s
            ex = self.cfg["exit"]
            self._flatten_since = self._flatten_since if self._flatten_since is not None else now
            if (now - self._flatten_since >= float(ex["flatten_timeout_s"])
                    and now - self._flatten_alert_at >= float(ex["flatten_alert_every_s"])):
                self._flatten_alert_at = now
                pos = {s: round(self.pos_units(s), 8) for s in self.specs if abs(self.pos_units(s)) > 1e-12}
                self._alert("crit", "flatten-incomplete",
                            f"NOT FLAT {now - self._flatten_since:.0f} s after flatten began ({reason}): {pos}, "
                            f"{len(self.live_orders())} order(s) resting. Still trying.")
            return
        self._flatten_since = None
        self._flatten_alert_at = 0.0
        if reason == "FLATTEN file" and self.is_flat():
            self.flattened_positions = {s: self.pos_units(s) for s in self.specs}
            self.finished = "flattened"
            self.journal.write("flattened", positions=self.flattened_positions, engine=self.name)
            log.warning("[%s] FLATTEN complete: flat, exiting", self.name)
            self._stop = True
        elif reason == "STOP file" and not self.live_orders():
            self.finished = "stop"
            self.journal.write("stopped", engine=self.name)
            log.warning("[%s] STOP file: all orders cancelled, positions kept, exiting", self.name)
            self._stop = True

    # ------------------------------------------------------------------ the loop
    async def _on_stall(self, gap) -> None:
        """The loop was frozen (laptop sleep, RAM stall): every quote we have resting is stale and our view of the
        venue may be wrong. Cancel everything, re-read orders, positions and equity from the venue, hold quoting
        for a moment, tell the operator, then carry on."""
        now = self.clock()
        log.warning("[%s] STALL: %s", self.name, gap.describe())
        self.journal.write("stall", seconds=round(gap.seconds, 1), wall_s=round(gap.wall_s, 1),
                           mono_s=round(gap.mono_s, 1), engine=self.name)
        self._alert("warn", "stall", gap.describe())
        try:
            await self.dispatch([CancelAll(None)], urgent=True, now=now)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("[%s] cancel-all after a stall failed", self.name)
            self.journal.write("error", where="stall-cancel", err=repr(e)[:300], engine=self.name)
        rs = getattr(self.ex, "resync", None)
        if rs is not None:
            try:
                await rs()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - the adapter stays unhealthy until a read lands
                log.exception("[%s] resync after a stall failed", self.name)
                self.journal.write("error", where="stall-resync", err=repr(e)[:300], engine=self.name)
        now = self.clock()
        for sym in self.specs:
            self._bad_until[sym] = max(self._bad_until[sym], now + 3.0)     # quote again only after a calm moment
        self._unwind_after = {s: 0.0 for s in self.specs}

    async def loop_once(self) -> None:
        """One iteration of run(): stall check, tick, heartbeat."""
        gap = self.stall.check()
        if gap is not None:
            await self._on_stall(gap)
        try:
            await self.tick()
            self._errors = 0
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._errors += 1
            log.exception("[%s] tick failed (%d in a row)", self.name, self._errors)
            self.journal.write("error", where="tick", err=repr(e)[:300], engine=self.name)
            if self._errors >= 5 and not self.risk.paused:
                self.risk.paused = f"engine fault: {e!r}"[:120]
                log.error("[%s] PAUSED after repeated tick failures", self.name)
                self._alert("crit", "engine-fault", f"ENGINE FAULT, paused after {self._errors} failed ticks: {e!r}"[:300])
        try:
            h = self.risk.halted()
            blind = self.blind_syms()
            alerts.heartbeat(ok=(h is None and bool(self.ex.healthy()) and not blind),
                             note=f"{self.name} halted: {h[0]}" if h else (f"{self.name} blind: {blind}" if blind else ""))
        except Exception:  # noqa: BLE001
            log.exception("[%s] heartbeat failed", self.name)

    async def run(self) -> None:
        tick_s = self.cfg["tick_ms"] / 1000.0
        self.stall.reset()
        while not self._stop:
            t0 = time.monotonic()
            await self.loop_once()
            await asyncio.sleep(max(0.0, tick_s - (time.monotonic() - t0)))

    def request_stop(self) -> None:
        self._stop = True

    async def shutdown(self, wait_s: float = 8.0) -> None:
        """Pause (so an in-flight tick can place nothing new), cancel everything we have resting, and wait
        (briefly) for the venue to confirm, re-cancelling anything still open. At shutdown a cancel goes out
        even if the request budget is spent: a 429 is better than orders left behind."""
        self._stop = True
        if not self.risk.paused:
            self.risk.paused = "shutting down"
        try:
            t0 = time.monotonic()
            last_all = -1e9
            while self.live_orders() and time.monotonic() - t0 < wait_s:
                now = self.clock()
                if hasattr(self.ex, "advance"):
                    self.ex.advance(now)
                ops = []
                if any(o.status != "cancelling" for o in self.live_orders()) and time.monotonic() - last_all >= 2.0:
                    last_all = time.monotonic()
                    ops.append(self.risk.approve(CancelAll(None)))
                if hasattr(self.ex, "stuck_cancels"):
                    ops += self.ex.stuck_cancels(now, after_s=2.0)
                if ops:
                    self.limiter.try_acquire(len(ops))
                    await self.ex.submit(ops)
                await asyncio.sleep(0.2)
        except Exception:  # noqa: BLE001
            log.exception("[%s] shutdown cancel-all failed", self.name)
        self.journal.write("stop", **self.status_dict())

    # ------------------------------------------------------------------ reporting
    def status_dict(self) -> dict:
        eq = self.equity()
        marks = {s: self.mark(s) for s in self.specs}
        dt = max(1e-9, self.clock() - self.t_start)
        d = {
            "engine": self.name, "mode": self.mode, "uptime_s": round(dt),
            "equity": None if eq is None else round(eq, 4),
            "day_pnl": None if self.risk.day_pnl(eq) is None else round(self.risk.day_pnl(eq), 4),
            "inv_usd": {s: round(self.inv_usd(s), 2) for s in self.specs},
            "guards": {s: g for s, g in self._guards.items() if g},
            "fills": self.fills_n, "sent": dict(self.sent), "deferred": self.deferred,
            "req_used_60s": self.limiter.used(), "vetoes": dict(self.risk.vetoes),
            "up_pct": {s: round(100 * self.up_ticks[s] / max(1, self.ticks), 1) for s in self.specs},
            "pulls": dict(self.pulls),
            "half_bps": {s: round(self._half_sum[s] / self._half_n[s], 2) for s in self.specs if self._half_n[s]},
            "sigma_bps": {s: round(self.vol[s].sigma_bps(), 2) for s in self.specs},
        }
        if hasattr(self.ex, "book"):
            d["volume_usd"] = round(self.ex.book.volume(), 2)
            d["pnl_net"] = round(self.ex.book.net_pnl({s: m for s, m in marks.items() if m}), 4)
            d["realized"] = round(sum(p.realized for p in self.ex.book.pos.values()), 4)
            d["fees"] = round(sum(p.fees for p in self.ex.book.pos.values()), 4)
        return d

    def status_line(self) -> str:
        d = self.status_dict()
        h = self.risk.halted()
        inv = " ".join(f"{s}:{v:+.0f}" for s, v in d["inv_usd"].items())
        return (f"[{self.name}] {'HALTED ' + h[0] if h else 'quoting'} eq={d['equity']} "
                f"day={d['day_pnl']} inv[{inv}] fills={d['fills']} req60={d['req_used_60s']} "
                f"guards={d['guards'] or '-'}")
