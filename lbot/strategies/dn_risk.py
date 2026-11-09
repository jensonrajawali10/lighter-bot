"""The order gate for one leg of the delta-neutral pair: the core RiskManager plus the pair rules.

Every order either venue will ever see still goes through approve() and comes out as an Approved (the
adapters accept nothing else). What this subclass adds:

  hedge   (Hyperliquid post-only or IOC that may OPEN a position): the only order on the hedge leg that may
          open risk, and the only non-reduce IOC the bot sends. It is approved
          only when it shrinks the pair's net delta and does not overshoot it, stays within dn.hedge.slip_bps
          of the touch it takes, within risk.max_dev_bps of the mid, under the per-market inventory cap and
          the hedge leverage cap, and the hedge leg is not near liquidation. A STOP file
          vetoes it like everything else; other halts (kill, loss halt) do not, because a hedge only removes risk.
  entry   (TxFlow post-only that opens risk) additionally needs the pair to be fit for it: both venues up, no
          naked leg, no hedge in flight, and room on the hedge leg to hedge the WHOLE order.
  exit    (TxFlow post-only reduce-only) needs the hedge venue up, so its hedge can follow.

Halts: the STOP file stops everything. Every other halt still allows reduce-only orders and hedges, because
in a pair a one-legged position is the risk: completing or flattening it must stay possible.
"""
from __future__ import annotations

from typing import Protocol

from ..orders import Approved, Modify, Op, Place, _mint
from ..risk import RiskManager


class PairView(Protocol):
    def net_units(self, sym: str) -> float: ...                 # TxFlow units + hedge units (+ in flight)
    def entry_blockers(self, sym: str, units: float) -> list[str]: ...
    def exit_blockers(self, sym: str) -> list[str]: ...
    def hedge_room_ok(self, sym: str, add_usd: float) -> str | None: ...


FLATTEN_FILE = "FLATTEN"


class FlattenBeatsStop:
    """Mixin for a RiskManager: while the FLATTEN file exists the STOP file does not count. STOP vetoes every order,
    reduce-only ones included, and a flatten has to send exactly those: FLATTEN beats STOP."""

    def stop_file(self) -> bool:
        return super().stop_file() and not (self.root / FLATTEN_FILE).exists()


class PairRisk(FlattenBeatsStop, RiskManager):
    """The pair-level manager (daily loss, pause): same STOP rule as the legs."""


class LegRisk(FlattenBeatsStop, RiskManager):
    def __init__(self, *a, leg: str, dn: dict, pair: PairView | None = None, **kw):
        super().__init__(*a, **kw)
        self.leg = leg                    # "txflow" | "hedge"
        self.dn = dn
        self.pair = pair

    def halted(self) -> tuple[str, bool] | None:
        h = super().halted()
        if h is None:
            return None
        reason, _ = h
        if self.stop_file():
            return reason, False
        return reason, True               # reduce-only exits and hedges stay possible

    def stop_halt(self) -> tuple[str, bool] | None:
        """For the hedge venue's adapter, which re-checks a halt right before sending and lets only reduce-only
        orders through one: only STOP stops a hedge (the gate already vetoes every non-hedge, non-reduce order under
        any halt). With `halted` wired there, an OPENING hedge was refused under kill or a rate halt and the TxFlow
        fill stayed naked until the legging guard flattened it (audit 5, M1)."""
        return ("STOP file", False) if self.stop_file() else None

    def approve(self, op: Op, batch: list[Approved] | None = None) -> Approved:
        if isinstance(op, Place) and op.tag == "hedge":
            return self._approve_hedge(op, batch)
        if (isinstance(op, Place) and op.tif == "ioc" and op.tag in ("entry", "exit") and self.leg == "txflow"
                and self.dn["entry"].get("mode") == "taker"):
            return self._approve_taker(op, batch)
        if isinstance(op, (Place, Modify)) and self.pair is not None:
            if isinstance(op, Modify):                    # a modify keeps the resting order's tag and side
                cur = self.view.order(op.cid) if self.view is not None else None
                tag, reduce, is_ask = (cur.tag, cur.reduce_only, cur.is_ask) if cur else (None, False, op.is_ask)
            else:
                tag, reduce, is_ask = op.tag, op.reduce_only, op.is_ask
            if tag == "entry" and not reduce:
                b = self.pair.entry_blockers(op.symbol, -op.size if is_ask else op.size)
                if b:
                    raise self._veto(f"pair:{b[0]}")
            elif tag == "exit":
                b = self.pair.exit_blockers(op.symbol)
                if b:
                    raise self._veto(f"pair:{b[0]}")
        return super().approve(op, batch)

    def _approve_taker(self, op: Place, batch: list[Approved] | None) -> Approved:
        """entry.mode taker (dYdX primary leg): the core gate takes liquidity only to reduce, so this path re-applies
        its caps to an IOC entry or exit: STOP and every halt stop an entry (an exit stays possible, reduce-only),
        the pair's entry/exit blockers, the primary book's guards (all for an entry; missing, crossed or stale for an
        exit), one IOC in flight per market, at most taker_slip_bps (+2) through the touch and max_dev_bps from the
        mid, max order, and for an entry the inventory, gross, leverage and liquidation-distance caps; never a
        self-cross."""
        v = self.view
        if self.pair is None or v is None:
            raise self._veto("no-pair")
        if self.stop_file():
            raise self._veto("halted:stop")
        entry = op.tag == "entry"
        if entry and (op.reduce_only or self.halted() is not None):
            raise self._veto("halted" if self.halted() else "entry-must-open")
        spec = self.specs.get(op.symbol)
        if spec is None or not (op.price > 0 and op.size > 0):
            raise self._veto("bad-order")
        b = (self.pair.entry_blockers(op.symbol, -op.size if op.is_ask else op.size) if entry
             else self.pair.exit_blockers(op.symbol))
        if b:
            raise self._veto(f"pair:{b[0]}")
        # the primary book's own guards, as the core gate applies them to every opening order: an entry needs all of
        # them clear; an exit at least a book that is there, uncrossed and fresh (a paper IOC on a ghost level would
        # fill at a price the venue never had; audit 8, M1)
        g = v.guard_reasons(op.symbol)
        bad = g if entry else [r for r in g if r in ("book-not-ready", "book-crossed", "book-stale")]
        if bad:
            raise self._veto(f"guard:{bad[0]}")
        old = self.clock() - float(self.dn["hedge"]["stale_s"])     # an IOC older than that is lost (audit 9, N8)
        busy = [o for o in v.live_orders(op.symbol) if o.tif == "ioc" and o.tag in ("entry", "exit")
                and o.created >= old]
        busy += [a for a in batch or [] if isinstance(a.op, Place) and a.op.symbol == op.symbol and a.op.tif == "ioc"
                 and a.op.tag in ("entry", "exit")]
        if busy:
            raise self._veto("taker-in-flight")          # one IOC per market at a time (audit 8, L2)
        mid, touch = v.fair(op.symbol), v.touch(op.symbol, op.is_ask)
        if not mid or not touch:
            raise self._veto("no-fair")
        if (op.price / touch - 1.0) * 1e4 * (1 if not op.is_ask else -1) > float(self.dn["entry"]["taker_slip_bps"]) + 2:
            raise self._veto("taker-slippage")
        if abs(op.price / mid - 1.0) * 1e4 > self.p["max_dev_bps"]:
            raise self._veto("price-dev")
        notional = op.price * op.size
        if notional > self.p["max_order_usd"] + 1e-9:
            raise self._veto("max-order-usd")
        pos = v.pos_units(op.symbol)
        signed = -op.size if op.is_ask else op.size
        if not entry:
            if not op.reduce_only or pos == 0 or (signed > 0) == (pos > 0) or op.size > abs(pos) + 1e-12:
                raise self._veto("reduce-only-wrong-way")
        else:
            own = abs(pos + signed) * op.price
            if own > self.p["max_inventory_usd"] + 1e-6 and abs(pos + signed) > abs(pos):
                raise self._veto("max-inventory")
            gross = sum(abs(v.pos_units(s)) * (v.mark(s) or 0.0) for s in self.specs if s != op.symbol) + own
            if gross > self.p["max_gross_usd"] + 1e-6:
                raise self._veto("max-gross")
            eq = v.equity()
            if eq is None or eq <= 0 or gross / eq > self.p["leverage_cap"] + 1e-9:
                raise self._veto("leverage-cap")
            ld = v.liq_distance_pct(op.symbol)
            if ld is not None and ld < self.p["min_liq_distance_pct"]:
                raise self._veto("liq-distance")
        for o_cid, o_ask, o_px, _ in self._orders(op.symbol, batch):      # never trade with our own order
            if o_cid != op.cid and o_ask != op.is_ask:
                if (not op.is_ask and op.price >= o_px) or (op.is_ask and op.price <= o_px):
                    raise self._veto("self-cross")
        return _mint(op, op.tag, self.clock())

    def _approve_hedge(self, op: Place, batch: list[Approved] | None) -> Approved:
        v = self.view
        if self.leg != "hedge":
            raise self._veto("hedge-wrong-leg")
        if self.pair is None or v is None:
            raise self._veto("no-pair")
        if self.stop_file():
            raise self._veto("halted:stop")
        if op.tif not in ("ioc", "post_only"):
            raise self._veto("hedge-must-be-ioc-or-post-only")    # maker first, IOC when it must cross
        spec = self.specs.get(op.symbol)
        if spec is None:
            raise self._veto("unknown-market")
        if not (op.price > 0 and op.size > 0):
            raise self._veto("bad-price-or-size")
        net = self.pair.net_units(op.symbol)
        signed = -op.size if op.is_ask else op.size
        # the hedge must shrink the pair's net delta and never push it through zero by more than one step
        if net == 0 or (signed > 0) == (net > 0):
            raise self._veto("hedge-wrong-way")
        if abs(signed) > abs(net) + spec.step * 1.01:
            raise self._veto("hedge-overshoot")
        mid = v.fair(op.symbol)
        touch = v.touch(op.symbol, op.is_ask) if hasattr(v, "touch") else mid
        if mid is None or not touch:
            raise self._veto("no-fair")
        # slippage is measured from the side the IOC takes (the touch), not the mid: a wide spread must not veto
        # every hedge while entries are still allowed (audit M2); a sanity bound vs the mid still applies
        slip = (op.price / touch - 1.0) * 1e4 * (1 if not op.is_ask else -1)
        if slip > self.dn["hedge"]["slip_bps"] + 2.0:          # + rounding to Hyperliquid's 5 significant figures
            raise self._veto("hedge-slippage")
        if abs(op.price / mid - 1.0) * 1e4 > self.p["max_dev_bps"]:
            raise self._veto("price-dev")
        notional = op.price * op.size
        if notional > self.p["max_order_usd"] + 1e-9:
            raise self._veto("max-order-usd")
        pos = v.pos_units(op.symbol)
        reduces = pos != 0 and (signed > 0) != (pos > 0) and abs(signed) <= abs(pos) + 1e-12
        if not reduces and abs(pos + signed) * op.price > self.p["max_inventory_usd"] * 1.05:
            raise self._veto("hedge-max-inventory")         # never mirror a misread TxFlow position past the cap
        if op.reduce_only and not reduces:
            raise self._veto("reduce-only-wrong-way")
        for o_cid, o_ask, o_px, _ in self._orders(op.symbol, batch):   # never trade with our own order
            if o_cid != op.cid and o_ask != op.is_ask:
                if (not op.is_ask and op.price >= o_px) or (op.is_ask and op.price <= o_px):
                    raise self._veto("self-cross")
        if not reduces:
            why = self.pair.hedge_room_ok(op.symbol, notional)
            if why:
                raise self._veto(f"hedge:{why}")
        return _mint(op, "hedge", self.clock())
