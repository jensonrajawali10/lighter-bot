"""Position and P&L accounting from fills (average-cost). Used by paper mode as the book of record,
and by live/testnet as the bot's own cross-check against the exchange's account data."""
from __future__ import annotations

from dataclasses import dataclass, field

from .orders import Fill


@dataclass
class Pos:
    size: float = 0.0               # signed base units, + long
    avg_px: float = 0.0
    realized: float = 0.0           # USD, before fees
    fees: float = 0.0               # USD paid (positive = cost)
    volume: float = 0.0             # USD notional filled
    n_fills: int = 0
    n_buy: int = 0
    n_sell: int = 0

    def apply(self, f: Fill) -> None:
        signed = -f.size if f.is_ask else f.size
        self.volume += f.price * f.size
        self.fees += f.fee_usd
        self.n_fills += 1
        if f.is_ask:
            self.n_sell += 1
        else:
            self.n_buy += 1
        if self.size == 0 or (self.size > 0) == (signed > 0):
            new = self.size + signed
            self.avg_px = (self.avg_px * abs(self.size) + f.price * abs(signed)) / abs(new)
            self.size = new
            return
        closing = min(abs(signed), abs(self.size))
        self.realized += closing * (f.price - self.avg_px) * (1 if self.size > 0 else -1)
        new = self.size + signed
        if abs(new) < 1e-12:
            self.size, self.avg_px = 0.0, 0.0
        elif (new > 0) == (self.size > 0):           # reduced but not flipped
            self.size = new
        else:                                        # flipped through zero: the remainder opens at f.price
            self.size, self.avg_px = new, f.price

    def unrealized(self, mark: float) -> float:
        return self.size * (mark - self.avg_px) if self.size else 0.0


@dataclass
class PositionBook:
    pos: dict[str, Pos] = field(default_factory=dict)

    def get(self, sym: str) -> Pos:
        return self.pos.setdefault(sym, Pos())

    def apply(self, f: Fill) -> None:
        self.get(f.symbol).apply(f)

    def size(self, sym: str) -> float:
        return self.pos[sym].size if sym in self.pos else 0.0

    def missing_marks(self, marks: dict[str, float]) -> list[str]:
        """Markets with an open position but no mark: net_pnl() silently leaves their unrealized P&L out, so
        an equity built from these marks is not a number a loss halt may act on."""
        return [s for s, p in self.pos.items() if abs(p.size) > 1e-12 and not marks.get(s)]

    def net_pnl(self, marks: dict[str, float]) -> float:
        """Realized - fees + unrealized at `marks`. A position without a mark contributes no unrealized P&L:
        callers that act on the result must check missing_marks() (or pass last-trusted marks)."""
        tot = 0.0
        for s, p in self.pos.items():
            tot += p.realized - p.fees
            if p.size and s in marks:
                tot += p.unrealized(marks[s])
        return tot

    def volume(self) -> float:
        return sum(p.volume for p in self.pos.values())
