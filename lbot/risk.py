"""Risk: the only place that can mint an Approved order, plus the kill conditions.

Every Place/Modify an exchange will ever see went through RiskManager.approve(). Cancels are always
approved (they only reduce risk). Halts:

  FLATTEN file   flatten-only: no new risk, everything resting is cancelled, every position is closed with
                 reduce-only orders (the engine does that and then exits 0); beats STOP
  STOP file      hard stop: no new orders of any kind, everything resting is cancelled, positions are kept
  paused         console `kill`: same as STOP until `resume`
  daily loss     equity fell `daily_loss_usd` below the 00:00-UTC equity: cancel, optionally flatten
                 with reduce-only orders; survives restarts (start-of-day equity is persisted) and
                 `resume` does NOT clear it
  rate breach    repeated 429/405: stop quoting until `resume`
"""
from __future__ import annotations

import json
import logging
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Protocol

from .markets import Book, MarketSpec
from .orders import (Approved, Cancel, CancelAll, LiveOrder, Modify, Op, Place, Veto, _mint)
from .reference import RefQuote

log = logging.getLogger("lbot.risk")


class RiskView(Protocol):
    def now(self) -> float: ...
    def fair(self, sym: str) -> float | None: ...
    def mark(self, sym: str) -> float | None: ...
    def pos_units(self, sym: str) -> float: ...
    def live_orders(self, sym: str | None = None) -> list[LiveOrder]: ...
    def equity(self) -> float | None: ...
    def liq_distance_pct(self, sym: str) -> float | None: ...
    def guard_reasons(self, sym: str) -> list[str]: ...
    def order(self, cid: int) -> LiveOrder | None: ...


# --------------------------------------------------------------------------------------------
# kill conditions evaluated per market (pure; the engine adds hysteresis)

def guard_reasons(*, book: Book | None, ref: RefQuote | None, now: float, book_now: float,
                  p: dict, liq_distance_pct: float | None = None,
                  ref_dislocation_bps: float = 30.0) -> list[str]:
    out: list[str] = []
    if book is None or not book.ready:
        out.append("book-not-ready")
    else:
        if book_now - book.updated > p["book_stale_s"]:
            out.append("book-stale")
        if book.crossed:
            out.append("book-crossed")
        sp = book.spread_bps
        if sp is not None and sp > p["max_spread_bps"]:
            out.append("spread-blowout")
    if ref is None:
        out.append("ref-stale")
    else:
        if ref.div_bps > p.get("max_div_bps_ref", 1e9):
            out.append("ref-conflict")
        if not ref.warm:
            out.append("ref-cold")
        if book is not None and book.ready and book.mid:
            if abs(ref.fair / book.mid - 1.0) * 1e4 > ref_dislocation_bps:
                out.append("ref-dislocation")
    if liq_distance_pct is not None and liq_distance_pct < p["min_liq_distance_pct"]:
        out.append("liq-distance")
    return out


# --------------------------------------------------------------------------------------------

CORRUPT = "corrupt"


class DayStore:
    """Start-of-UTC-day equity, the daily-loss halt and a fail-closed pause, persisted so a restart can
    reset none of them. `load` returns None (no record for today), CORRUPT (a file exists but cannot be
    read: the caller fails closed and the bad file is kept aside), or (start_equity, loss_halt, pause)."""

    def __init__(self, path: Path | None):
        self.path = path

    def load(self, today: str):
        if not self.path or not self.path.exists():
            return None
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            if d.get("date") != today:
                return None
            start = float(d["start_equity"])
            if not math.isfinite(start):
                return CORRUPT
            return start, d.get("loss_halt"), d.get("pause")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return CORRUPT

    def quarantine(self) -> None:
        """Keep an unreadable file for a human to look at instead of overwriting it."""
        if self.path and self.path.exists():
            try:
                self.path.replace(self.path.with_name(f"{self.path.name}.corrupt-{int(time.time())}"))
            except OSError:
                log.exception("could not move the unreadable day file aside")

    def save(self, today: str, start_equity: float, loss_halt: str | None = None,
             pause: str | None = None) -> bool:
        if not self.path:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"date": today, "start_equity": start_equity, "loss_halt": loss_halt,
                                       "pause": pause}), encoding="utf-8")
            tmp.replace(self.path)
            return True
        except OSError:
            log.exception("could not persist day state")
            return False


class RiskManager:
    def __init__(self, params: dict, capital_usd: float, specs: dict[str, MarketSpec], root: Path,
                 view: RiskView | None = None, day_store: DayStore | None = None,
                 clock: Callable[[], float] = time.time):
        self.p = params
        self.capital = capital_usd
        self.specs = specs
        self.root = Path(root)
        self.view = view
        self.day = day_store or DayStore(None)
        self.clock = clock
        self.paused: str | None = None
        self.flatten = False                   # console `flatten`: reduce-only exits allowed while paused
        self.loss_halt: str | None = None
        self.rate_halt: str | None = None
        self.exchange_halt: str | None = None  # set by the engine from exchange.fatal (e.g. error 52002)
        self.start_equity: float | None = None
        self._persisted_pause: str | None = None
        self.day_key: str | None = None
        self.vetoes: dict[str, int] = {}
        self.last_veto: str | None = None

    # ------------------------------------------------------------------ halts
    def stop_file(self) -> bool:
        return (self.root / self.p["kill_file"]).exists()

    def flatten_file(self) -> bool:
        return (self.root / self.p.get("flatten_file", "FLATTEN")).exists()

    def halted(self) -> tuple[str, bool] | None:
        """(reason, reduce_only_allowed) while no new risk may be added, else None."""
        if self.flatten_file():                   # FLATTEN beats STOP: a position must be able to leave
            return "FLATTEN file", True
        if self.stop_file():
            return "STOP file", False
        if self.paused:
            return self.paused, self.flatten
        if self.rate_halt:
            return self.rate_halt, False
        if self.exchange_halt:
            return self.exchange_halt, True       # reduce-only exits stay possible
        if self.loss_halt:
            return self.loss_halt, bool(self.p.get("flatten_on_loss_halt", True))
        return None

    def utc_day(self) -> str:
        return datetime.fromtimestamp(self.clock(), timezone.utc).strftime("%Y-%m-%d")

    def tick_day(self, equity: float | None) -> None:
        """Called every engine tick: roll the day, enforce the daily loss limit."""
        if equity is None:
            return
        today = self.utc_day()
        if today != self.day_key:
            stored = self.day.load(today)
            self.day_key = today
            self.loss_halt = None
            if stored is CORRUPT:
                # cannot know today's start: keep the bad file, and stay paused (also across restarts)
                # until a human has checked P&L and typed `resume`
                self.day.quarantine()
                self.start_equity = equity
                self.paused = "day state file unreadable (kept as .corrupt-*): check P&L by hand, then `resume`"
                self._persisted_pause = self.paused
                log.error("PAUSED: %s", self.paused)
                self._save(today)
            elif stored is None:
                self.start_equity = equity
                self._save(today)
            else:
                self.start_equity, self.loss_halt, pause = stored       # halt and pause survive restarts
                if pause:
                    self.paused = self._persisted_pause = pause
        pnl = equity - (self.start_equity if self.start_equity is not None else equity)
        if pnl <= -self.p["daily_loss_usd"] and not self.loss_halt:
            self.loss_halt = f"daily loss {pnl:.2f} USD <= -{self.p['daily_loss_usd']:.2f}"
            log.error("HALT: %s", self.loss_halt)
            self._save(today)

    def _save(self, today: str | None = None) -> None:
        ok = self.day.save(today or self.utc_day(), self.start_equity, self.loss_halt, self._persisted_pause)
        if not ok and not self.paused:
            # a limit that cannot be remembered across a restart is not a limit: stop adding risk
            self.paused = "cannot write the day state file: fix the disk/permissions, then `resume`"
            log.error("PAUSED: %s", self.paused)

    def rebase(self, amount: float | None) -> str:
        """Console `rebase <transfer USD>`: tell the bot about money YOU moved: `rebase 250` after a
        deposit, `rebase -100` after (or just before) a withdrawal. Today's start equity moves by exactly
        that amount, so trading P&L is untouched. Only while paused (a deliberate act), and never while the
        daily-loss halt is on: a halt cannot be talked away; it clears at 00:00 UTC. Every rebase is logged."""
        if amount is None or not math.isfinite(amount):
            return "usage: rebase <transfer USD>  (deposit: positive, withdrawal: negative)"
        if self.loss_halt:
            return f"refused: the daily-loss halt is on ({self.loss_halt}); it clears at 00:00 UTC"
        if not self.paused:
            return "refused: pause first (`kill`), then rebase, then `resume`"
        if self.start_equity is None:
            return "no start equity yet"
        old = self.start_equity
        self.start_equity = old + amount
        self._save()
        log.warning("day start equity rebased by %+.2f (%.2f -> %.2f) for a transfer", amount, old,
                    self.start_equity)
        return f"day start equity {old:.2f} -> {self.start_equity:.2f} ({amount:+.2f}); still paused: `resume`"

    def day_pnl(self, equity: float | None) -> float | None:
        if equity is None or self.start_equity is None:
            return None
        return equity - self.start_equity

    def note_rate_breach(self, count_10min: int) -> None:
        if count_10min >= self.p["rate_breaches_halt"] and not self.rate_halt:
            self.rate_halt = f"{count_10min} rate-limit answers in 10 min"
            log.error("HALT: %s", self.rate_halt)

    def resume(self) -> str:
        """Console `resume`: clears pause and rate halt. The daily-loss halt and STOP file stay."""
        self.paused = None
        self.flatten = False
        self.rate_halt = None
        if self._persisted_pause:                 # a human acknowledged it: clear it on disk too
            self._persisted_pause = None
            self._save()
        if self.flatten_file():
            return "FLATTEN file still present: delete it first"
        if self.stop_file():
            return "STOP file still present: delete it first"
        if self.loss_halt:
            return f"resumed, but the daily-loss halt stays until 00:00 UTC ({self.loss_halt})"
        return "resumed"

    # ------------------------------------------------------------------ order checks
    def _veto(self, reason: str) -> Veto:
        self.vetoes[reason] = self.vetoes.get(reason, 0) + 1
        self.last_veto = reason
        return Veto(reason)

    def _orders(self, sym: str, batch: list[Approved] | None = None) -> list[tuple[int, bool, float, float]]:
        """(cid, is_ask, price, size) of our orders on `sym` as they will be once `batch` (ops already
        approved for the same send) lands: its modifies applied, its places added. Cancels are NOT
        subtracted: a cancelling order can still fill until the cancel lands, so it keeps counting."""
        out = {o.cid: (o.cid, o.is_ask, o.price, o.size) for o in self.view.live_orders(sym)}
        for o in self.view.live_orders(sym):
            if getattr(o, "alt", None):            # a modify the venue has not confirmed: count both prices
                out[-o.cid - 1] = (-o.cid - 1, o.is_ask, o.alt[0], o.alt[1])
        for a in batch or []:
            op = a.op
            if isinstance(op, Place) and op.symbol == sym:
                out[op.cid] = (op.cid, op.is_ask, op.price, op.size)
            elif isinstance(op, Modify) and op.cid in out:
                cid, is_ask, _, _ = out[op.cid]
                out[op.cid] = (cid, is_ask, op.price, op.size)
        return list(out.values())

    def _worst_abs_usd(self, sym: str, extra_side: bool | None = None, extra_usd: float = 0.0,
                       exclude_cid: int | None = None, batch: list[Approved] | None = None) -> float:
        """Largest |inventory| in USD this market could reach if every resting order on one side
        filled (plus `extra_usd` on `extra_side` for the order being approved)."""
        v = self.view
        mark = v.mark(sym) or 0.0
        pos = v.pos_units(sym) * mark
        live = {o.cid: o for o in v.live_orders(sym)}
        # an unconfirmed modify leaves two versions of ONE order (LiveOrder.alt): the venue holds one or the
        # other, so the caps count the larger, not the sum (the self-cross check still sees both prices)
        per: dict[int, tuple[bool, float]] = {}
        for cid, ask_, px, sz in self._orders(sym, batch):
            if cid == exclude_cid:
                continue
            owner = cid
            if cid not in live and cid < 0 and getattr(live.get(-cid - 1), "alt", None):
                owner = -cid - 1
            n = sz * px
            prev = per.get(owner)
            per[owner] = (ask_, max(n, prev[1]) if prev else n)
        if extra_side is not None and exclude_cid in per and per[exclude_cid][0] == extra_side:
            extra_usd = max(extra_usd, per.pop(exclude_cid)[1])   # re-approving an order whose old version may rest
        bid = sum(n for ask_, n in per.values() if not ask_)
        ask = sum(n for ask_, n in per.values() if ask_)
        if extra_side is False:
            bid += extra_usd
        elif extra_side is True:
            ask += extra_usd
        return max(abs(pos + bid), abs(pos - ask))

    def worst_abs_usd(self, sym: str) -> float:
        """Public: the largest |inventory| (USD) this market could reach if one whole side filled."""
        return self._worst_abs_usd(sym)

    def approve(self, op: Op, batch: list[Approved] | None = None) -> Approved:
        """Mint an Approved for `op` or raise Veto. This is the ONLY way to reach an exchange.
        `batch`: ops already approved for the same send; they count toward this one's caps and self-cross."""
        if isinstance(op, (Cancel, CancelAll)):
            return _mint(op, "cancel", self.clock())
        if not isinstance(op, (Place, Modify)):
            raise self._veto("unknown-op")
        v = self.view
        if v is None:
            raise self._veto("no-view")
        if isinstance(op, Modify):
            cur = v.order(op.cid)
            if cur is None:
                raise self._veto("modify-unknown-order")
            sym, is_ask, reduce_only, tag, tif = cur.symbol, cur.is_ask, cur.reduce_only, cur.tag, "post_only"
            cid = op.cid
        else:
            sym, is_ask, reduce_only, tag, tif, cid = (op.symbol, op.is_ask, op.reduce_only, op.tag,
                                                      op.tif, op.cid)
        price, size = op.price, op.size
        spec = self.specs.get(sym)
        if spec is None:
            raise self._veto("unknown-market")
        if not (price > 0 and size > 0):
            raise self._veto("bad-price-or-size")
        if tif not in ("post_only", "ioc"):
            raise self._veto("bad-tif")
        if tif == "ioc" and not reduce_only:
            raise self._veto("ioc-must-reduce")           # we never take liquidity to open risk
        if tag == "quote" and tif != "post_only":
            raise self._veto("quote-must-be-post-only")
        h = self.halted()
        if h is not None:
            reason, allow_reduce = h
            if not (reduce_only and allow_reduce):
                raise self._veto(f"halted:{reason.split()[0].lower()}")
        guards = v.guard_reasons(sym)
        if guards and not reduce_only:
            raise self._veto(f"guard:{guards[0]}")
        notional = price * size
        # max_order_usd caps ONE ORDER THAT CAN ADD RISK (a typo, a runaway size). A reduce-only IOC (tif "ioc"
        # is always reduce-only, checked above) is exempt, so a full flatten / unwind of a position larger than
        # max_order_usd completes in one order instead of being vetoed for ever. Why exempt rather than slice
        # into <= max_order_usd IOCs: it cannot add risk (the reduce-only check below caps it at |position|, the
        # slippage limit still prices it), one order is one transaction against the 60/min budget and one
        # nonce (slices multiply both and leave a half-flat book if the budget or a rate limit stops the
        # run), and there is no new code path to get wrong.
        if notional > self.p["max_order_usd"] + 1e-9 and tif != "ioc":
            raise self._veto("max-order-usd")
        fair = v.fair(sym)
        mark = v.mark(sym)
        if tif == "post_only":
            if fair is None:
                raise self._veto("no-fair")
            if abs(price / fair - 1.0) * 1e4 > self.p["max_dev_bps"]:
                raise self._veto("price-dev")
        else:
            if mark is None:
                raise self._veto("no-mark")
            slip = (price / mark - 1.0) * 1e4 * (1 if not is_ask else -1)
            if slip > self.p["unwind"]["max_slippage_bps"] + 1e-9:
                raise self._veto("unwind-slippage")
        # a reduce-only order may never grow the position
        pos = v.pos_units(sym)
        if reduce_only:
            if (is_ask and pos <= 0) or ((not is_ask) and pos >= 0) or size > abs(pos) + 1e-12:
                raise self._veto("reduce-only-wrong-way")
        # self-cross: our own orders (resting, cancelling, or approved in this same batch) must never be
        # able to trade against each other; an IOC reaches every opposite order at or inside its limit
        for o_cid, o_ask, o_px, _ in self._orders(sym, batch):
            if o_cid == cid:
                continue
            if o_ask != is_ask:
                if (not is_ask and price >= o_px) or (is_ask and price <= o_px):
                    raise self._veto("self-cross")
        if not reduce_only:
            # Caps bind on the WORST case: every resting order on one side filling. An order that does not
            # raise that worst case (a reducing quote) is always allowed, even while the account is over a
            # cap; otherwise an over-cap account could never quote its way back down.
            before = self._worst_abs_usd(sym, exclude_cid=cid, batch=batch)
            own = self._worst_abs_usd(sym, is_ask, notional, exclude_cid=cid, batch=batch)
            adds = own > before + 1e-9
            if adds:
                if own > self.p["max_inventory_usd"] + 1e-6:
                    raise self._veto("max-inventory")
                gross = own + sum(self._worst_abs_usd(o, batch=batch) for o in self.specs if o != sym)
                if gross > self.p["max_gross_usd"] + 1e-6:
                    raise self._veto("max-gross")
                eq = v.equity()
                if eq is None or eq <= 0:
                    raise self._veto("no-equity")
                if gross / eq > self.p["leverage_cap"] + 1e-9:
                    raise self._veto("leverage-cap")
                ld = v.liq_distance_pct(sym)
                if ld is not None and ld < self.p["min_liq_distance_pct"]:
                    raise self._veto("liq-distance")
        return _mint(op, tag, self.clock())
