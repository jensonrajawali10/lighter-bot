"""Order intents, tracked orders, fills, and the Approved wrapper.

`Approved` is how "no order without risk checks" is enforced structurally: an exchange adapter only
accepts Approved items, and only RiskManager (which holds the module-private _MINT token) can build
one. A raw Place/Modify can be constructed by anyone but can never reach an exchange.
"""
from __future__ import annotations

from dataclasses import dataclass, field

_MINT = object()          # held only by risk.py

# Lighter client_order_index: 0 means "none"; the signer (lighter-go txtypes.MaxClientOrderIndex) accepts up to
# 2**48 - 1. Engine.new_cid issues (ms since 2026-01-01) * 1000, which is above CID_FLOOR from the first hours of
# 2026 on and reaches the maximum around 2035. An order whose client index is outside [CID_FLOOR, MAX] was not
# placed by this bot (a hand-placed order has 0), so only the startup sweep ever cancels it.
CID_FLOOR = 10 ** 10
MAX_CLIENT_ORDER_INDEX = (1 << 48) - 1


def is_own_cid(cid: int) -> bool:
    return CID_FLOOR <= int(cid) <= MAX_CLIENT_ORDER_INDEX


@dataclass(frozen=True)
class Place:
    symbol: str
    is_ask: bool
    price: float
    size: float
    cid: int                         # client order index, unique across markets
    tif: str = "post_only"           # post_only | ioc
    reduce_only: bool = False
    tag: str = "quote"               # quote | unwind | flatten


@dataclass(frozen=True)
class Modify:
    symbol: str
    cid: int
    price: float
    size: float
    is_ask: bool = False             # carried for the risk checks, not sent


@dataclass(frozen=True)
class Cancel:
    symbol: str
    cid: int


@dataclass(frozen=True)
class CancelAll:
    symbol: str | None = None        # None = every market


Op = Place | Modify | Cancel | CancelAll


@dataclass(frozen=True)
class Approved:
    op: Op
    reason: str = ""
    t: float | None = None           # when the gate approved it; adapters refuse stale approvals
    # not an __init__ field: dataclasses.replace(approved, op=other) cannot carry the token across
    _token: object = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self):
        if _MINTING.get(id(self)) is not True:
            raise PermissionError("Approved can only be minted by RiskManager")
        object.__setattr__(self, "_token", _MINT)


_MINTING: dict[int, bool] = {}


def _mint(op: Op, reason: str = "", t: float | None = None) -> Approved:
    obj = Approved.__new__(Approved)
    _MINTING[id(obj)] = True
    try:
        Approved.__init__(obj, op, reason, t)
    finally:
        _MINTING.pop(id(obj), None)
    return obj


@dataclass
class LiveOrder:
    cid: int
    symbol: str
    is_ask: bool
    price: float
    size: float                      # remaining
    orig_size: float
    created: float
    modified: float
    status: str = "pending"          # pending | open | cancelling
    exch_id: int | None = None
    reduce_only: bool = False
    tag: str = "quote"
    tif: str = "post_only"
    active_at: float = 0.0           # paper: when the order starts resting (placement latency)
    queue_ahead: float = 0.0         # paper: size queued in front of us at our price
    cancel_at: float | None = None   # paper: when a cancel takes effect
    alt: tuple | None = None         # (price, size) the venue may still hold after an unconfirmed modify


@dataclass(frozen=True)
class Fill:
    symbol: str
    is_ask: bool                     # True = we sold
    price: float
    size: float
    ts: float
    cid: int
    fee_usd: float = 0.0
    maker: bool = True
    fair: float | None = None        # fair price when it happened, for mark-out analysis
    mid: float | None = None
    counterparty: object = None      # paper: the taker's account (concentration analysis); live: None


class Veto(Exception):
    """RiskManager refused an op; `.reason` is a short code used in the journal counters."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason
