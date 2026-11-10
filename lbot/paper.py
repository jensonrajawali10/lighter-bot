"""PaperExchange: simulated resting orders filled only by REAL trades from the live tape.

Fill model (deliberately conservative, documented in docs/design.md):
  * an order starts resting `latency_place` after it is sent and stops `latency_cancel` after a
    cancel is sent (trades inside that window still fill it: this is the adverse selection a slow
    client really suffers);
  * a post-only order that would cross the book when it arrives is rejected, as on the exchange;
  * queue: we join BEHIND whatever size is already at our price (`queue_ahead`); same-price trades
    consume the queue first and only the excess fills us; the queue only shrinks when the real level
    shrinks (queue_ahead = min(queue_ahead, level size));
  * a trade THROUGH our price (a buyer paying above our ask, a seller below our bid) fills us
    completely, because it swept every better-priced order;
  * modify = the old order keeps trading until the new price/size arrives, then re-queues at the back;
  * fills are makers at OUR price; fee = fee_bps x notional (Standard tier: 0).
Nothing is ever sent anywhere.
"""
from __future__ import annotations

import logging
import time
from typing import Callable

from .exchange import Exchange, OpResult, SubmitReport
from .marketdata import LighterFeed, Trade
from .markets import MarketSpec
from .orders import (Approved, Cancel, CancelAll, Fill, LiveOrder, Modify, Place)
from .positions import PositionBook

log = logging.getLogger("lbot.paper")


class PaperExchange(Exchange):
    name = "paper"

    def __init__(self, feed: LighterFeed, specs: dict[str, MarketSpec], capital_usd: float,
                 latency_place_s: float, latency_cancel_s: float, fee_bps: float = 0.0,
                 clock: Callable[[], float] = time.time, mmr: float = 0.024,
                 latency_taker_s: float = 0.4, taker_fee_bps: float | None = None,
                 modify_keeps_queue: bool = False):
        self.feed = feed
        self.specs = specs
        self.capital = capital_usd
        self.lat_place = latency_place_s
        self.lat_cancel = latency_cancel_s
        self.lat_taker = latency_taker_s
        self.fee_bps = fee_bps                      # maker fills
        self.maker_fee_bps = fee_bps
        self.taker_fee_bps = fee_bps if taker_fee_bps is None else taker_fee_bps
        self.modify_keeps_queue = modify_keeps_queue  # TxFlow modify2 keeps the order's sequence number
        self.clock = clock
        self.mmr = mmr
        self.orders: dict[int, LiveOrder] = {}
        self.mark_max_age_s = 300.0                 # a last-trusted mark older than this no longer counts
        self.mark_override: dict[str, float] = {}   # engine: REST marks for markets whose book feed is blind
        self._mark_cache: dict[str, tuple[float, float]] = {}      # sym -> (last trusted mid, when)
        self._pending_mod: dict[int, tuple[float, float, float]] = {}   # cid -> (price, size, at)
        self.book = PositionBook()
        self.fills: list[Fill] = []
        self.rejects = 0
        self.post_only_rejects = 0
        self.submitted = 0
        self.cancels = 0
        self.modifies = 0

    # ------------------------------------------------------------------ Exchange port
    async def submit(self, ops: list[Approved]) -> SubmitReport:
        self.require_approved(ops)
        now = self.clock()
        rep = SubmitReport(requests_used=1)
        for a in ops:
            op = a.op
            if isinstance(op, Place):
                self.submitted += 1
                if op.cid in self.orders:
                    rep.results.append(OpResult(False, "duplicate-cid"))
                    continue
                self.orders[op.cid] = LiveOrder(
                    cid=op.cid, symbol=op.symbol, is_ask=op.is_ask, price=op.price, size=op.size,
                    orig_size=op.size, created=now, modified=now, status="pending",
                    reduce_only=op.reduce_only, tag=op.tag, tif=op.tif,
                    active_at=now + (self.lat_taker if op.tif == "ioc" else self.lat_place))
                rep.results.append(OpResult(True, "accepted"))
            elif isinstance(op, Modify):
                self.modifies += 1
                o = self.orders.get(op.cid)
                if o is None or o.status == "cancelling":
                    rep.results.append(OpResult(False, "unknown-order"))
                    continue
                self._pending_mod[op.cid] = (op.price, op.size, now + max(self.lat_place, self.lat_cancel))
                o.modified = now
                rep.results.append(OpResult(True, "modify-accepted"))
            elif isinstance(op, Cancel):
                self.cancels += 1
                o = self.orders.get(op.cid)
                if o is None:
                    rep.results.append(OpResult(False, "unknown-order"))
                    continue
                o.status = "cancelling"
                o.cancel_at = now + self.lat_cancel
                self._pending_mod.pop(op.cid, None)
                rep.results.append(OpResult(True, "cancel-accepted"))
            elif isinstance(op, CancelAll):
                for o in self.orders.values():
                    if op.symbol is None or o.symbol == op.symbol:
                        if o.status != "cancelling":
                            o.status = "cancelling"
                            o.cancel_at = now + self.lat_cancel
                if op.symbol is None:
                    self._pending_mod.clear()
                rep.results.append(OpResult(True, "cancel-all-accepted"))
        self.advance(now)
        return rep

    def live_orders(self, sym: str | None = None) -> list[LiveOrder]:
        return [o for o in self.orders.values() if sym is None or o.symbol == sym]

    def order(self, cid: int) -> LiveOrder | None:
        return self.orders.get(cid)

    def pos_units(self, sym: str) -> float:
        return self.book.size(sym)

    def marks(self) -> dict[str, float]:
        """Live mids, with the LAST TRUSTED mid (at most mark_max_age_s old) standing in for a market whose book
        has no mid right now (a feed reconnect, the 00:00 UTC roll): dropping its mark would drop that
        position's unrealized P&L and read as a loss. Older than that the market is simply missing
        (marks_missing())."""
        now = self.clock()
        out: dict[str, float] = {}
        for s, b in self.feed.books.items():
            if s in self.mark_override:
                out[s] = self.mark_override[s]
            elif b.mid:
                self._mark_cache[s] = (b.mid, now)
                out[s] = b.mid
            else:
                c = self._mark_cache.get(s)
                if c is not None and now - c[1] <= self.mark_max_age_s:
                    out[s] = c[0]
        return out

    def marks_missing(self) -> list[str]:
        """Markets holding a position for which no live or recent-enough mark exists."""
        return self.book.missing_marks(self.marks())

    def equity(self) -> float | None:
        return self.capital + self.book.net_pnl(self.marks())

    def liq_distance_pct(self, sym: str) -> float | None:
        marks = self.marks()
        gross = sum(abs(p.size) * marks.get(s, 0.0) for s, p in self.book.pos.items())
        mark = marks.get(sym)
        pos = self.book.size(sym)
        eq = self.equity()
        if not pos or not mark or eq is None or gross <= 0:
            return None
        return max(0.0, min(100.0, (eq - self.mmr * gross) / (abs(pos) * mark) * 100.0))

    # ------------------------------------------------------------------ simulation
    def advance(self, now: float | None = None) -> None:
        """Activate arrived orders, apply arrived modifies and cancels."""
        now = self.clock() if now is None else now
        for cid in list(self.orders):
            o = self.orders[cid]
            pm = self._pending_mod.get(cid)
            if pm and now >= pm[2] and o.status != "cancelling":
                del self._pending_mod[cid]
                if self.modify_keeps_queue and o.status == "open":
                    # amended in place: no re-queue at the back. Moving to a new price, assume half the level
                    # arrived before our original time (the venue keeps our sequence, the book does not say
                    # where that puts us); a size-only change keeps the queue exactly.
                    bk = self.feed.books[o.symbol]
                    if abs(pm[0] - o.price) > 1e-12:
                        if bk.ready and ((not o.is_ask and bk.best_ask is not None and pm[0] >= bk.best_ask) or
                                         (o.is_ask and bk.best_bid is not None and pm[0] <= bk.best_bid)):
                            self.post_only_rejects += 1           # an amendment that would cross is refused:
                            continue                             # the order stays where it was
                        o.queue_ahead = 0.5 * bk.size_at(pm[0], o.is_ask)
                    o.price, o.size, o.orig_size = pm[0], pm[1], pm[1]
                    continue
                o.price, o.size = pm[0], pm[1]
                o.orig_size = pm[1]
                o.status = "pending"
                o.active_at = now
            if o.status == "pending" and now >= o.active_at:
                self._activate(o, now)
            if o.status == "cancelling" and o.cancel_at is not None and now >= o.cancel_at:
                del self.orders[cid]
                self._pending_mod.pop(cid, None)

    def _activate_ioc(self, o: LiveOrder, now: float) -> None:
        """Reduce-only taker order: walks the REAL book at arrival time, fills what is inside its
        limit, cancels the rest. Standard tier charges no taker fee; fee_bps applies if set."""
        sp = self.specs[o.symbol]
        bk = self.feed.books[o.symbol]
        left = o.size
        got = cost = 0.0
        if bk.ready:
            if o.is_ask:      # selling into bids, best first
                levels = sorted(bk.bids.items(), reverse=True)
                ok = lambda p: sp.px_f(p) >= o.price - 1e-12
            else:
                levels = sorted(bk.asks.items())
                ok = lambda p: sp.px_f(p) <= o.price + 1e-12
            for p, s in levels:
                if left <= sp.step / 2 or not ok(p):
                    break
                take = min(left, sp.sz_f(s))
                got += take
                cost += take * sp.px_f(p)
                left -= take
        del self.orders[o.cid]
        if got > 0:
            px = cost / got
            f = Fill(o.symbol, o.is_ask, px, sp.floor_sz(got) or got, now, o.cid,
                     fee_usd=cost * self.taker_fee_bps / 1e4, maker=False, mid=bk.mid)
            self.book.apply(f)
            self.fills.append(f)
            if self.on_fill:
                self.on_fill(f)
        if self.on_order_event:
            self.on_order_event("ioc-done", o, f"filled {got:.6f} of {o.size:.6f}")

    def _activate(self, o: LiveOrder, now: float) -> None:
        if o.tif == "ioc":
            self._activate_ioc(o, now)
            return
        bk = self.feed.books[o.symbol]
        if bk.ready:
            ba, bb = bk.best_ask, bk.best_bid
            if (not o.is_ask and ba is not None and o.price >= ba) or (o.is_ask and bb is not None and o.price <= bb):
                self.post_only_rejects += 1
                self.rejects += 1
                if self.on_order_event:
                    self.on_order_event("rejected", o, "post-only would cross")
                del self.orders[o.cid]
                return
            o.queue_ahead = bk.size_at(o.price, o.is_ask)
        o.status = "open"
        if self.on_order_event:
            self.on_order_event("open", o, "")

    def on_book(self, sym: str) -> None:
        """Real level shrank: the queue ahead of us cannot be longer than the level itself."""
        bk = self.feed.books[sym]
        for o in self.orders.values():
            if o.symbol == sym and o.status in ("open", "cancelling") and o.queue_ahead > 0:
                lvl = bk.size_at(o.price, o.is_ask)
                if lvl < o.queue_ahead:
                    o.queue_ahead = lvl

    @staticmethod
    def _taker_key(tr: Trade):
        """One taker order = the trades of one taker account at one timestamp on one side (it may sweep several
        levels). Unknown accounts: each trade on its own."""
        acct = tr.bid_account if tr.taker_is_buy else tr.ask_account
        if acct in (None, -1, ""):
            return ("trade", tr.trade_id, tr.ts_ms)
        return (acct, tr.ts_ms, tr.taker_is_buy)

    def on_trades(self, sym: str, trades: list[Trade]) -> None:
        now = self.clock()
        self.advance(now)
        # how much each real taker order can still fill of OUR orders in this batch: a trade through our price
        # would have hit us first, but never for more than the taker order's own size
        self._taker_left: dict = {}
        for tr in trades:
            k = self._taker_key(tr)
            self._taker_left[k] = self._taker_left.get(k, 0.0) + tr.size
        for tr in trades:
            for o in sorted(self.orders.values(), key=lambda x: (x.created, x.cid)):
                if o.symbol != sym or o.status not in ("open", "cancelling") or o.size <= 1e-12:
                    continue
                if o.status == "cancelling" and o.cancel_at is not None and now >= o.cancel_at:
                    continue
                if now < o.active_at:
                    continue
                self._match(o, tr, now)

    def _match(self, o: LiveOrder, tr: Trade, now: float) -> None:
        if o.is_ask:
            if not tr.taker_is_buy:
                return
            through, at = tr.price > o.price + 1e-12, abs(tr.price - o.price) <= 1e-12
        else:
            if tr.taker_is_buy:
                return
            through, at = tr.price < o.price - 1e-12, abs(tr.price - o.price) <= 1e-12
        if not (through or at):
            return
        avail = tr.size
        if at:
            take = min(o.queue_ahead, avail)
            o.queue_ahead -= take
            avail -= take
            if avail <= 1e-12:
                return
        key = self._taker_key(tr)
        left = getattr(self, "_taker_left", {}).get(key, tr.size)
        qty = min(o.size, avail if at else o.size, left)
        if qty <= 1e-12:
            return
        qty = self.specs[o.symbol].floor_sz(qty) or qty
        if qty <= 1e-12:
            return
        if hasattr(self, "_taker_left"):
            self._taker_left[key] = left - qty
        fee = qty * o.price * self.fee_bps / 1e4
        f = Fill(o.symbol, o.is_ask, o.price, qty, now, o.cid, fee_usd=fee, maker=True,
                 mid=self.feed.books[o.symbol].mid,
                 counterparty=tr.bid_account if tr.taker_is_buy else tr.ask_account)
        o.size -= qty
        self.book.apply(f)
        self.fills.append(f)
        if o.size <= self.specs[o.symbol].step / 2:
            self.orders.pop(o.cid, None)
            self._pending_mod.pop(o.cid, None)
        if self.on_fill:
            self.on_fill(f)
