"""DydxExchange: the dYdX v4 order venue for the pair's PRIMARY leg (XMR premium: SHORT XMR-USD perp).

Scope, on purpose narrow: TAKER ONLY. Entries and reduce-only exits are short-term IOC limit orders (good_til_block =
height + ~15) and short-term cancels. Post-only/resting orders, modifies and long-term orders are refused with a clear
error (the XMR config is taker-only; dn_config.check_dydx_taker_only makes the gate and build refuse any other mode).

Same port and safety properties as TxFlowExchange:
  * submit() takes only Approved ops (every order passed RiskManager.approve(); internal cancels too);
  * a real-money env is refused unless mode is live AND live_ok (set only on the gated live path) AND the dYdX
    eligibility flags are in the config (check_pair_gate is the first check, this the second);
  * a place whose approval is older than 2 s, or that meets a halt that started after it was approved, is dropped
    right before signing (cancels always go);
  * the trader key lives only in dydx_signer.RealDydxSigner and is registered with the log filter; the owner's key
    never exists on this machine (dydx_creds refuses a mnemonic).

How truth works (the indexer is the authority, not the chain tx result):
  * a broadcast that passes CheckTx only means "in the mempool". Fills, positions, equity and order status come from
    the indexer: REST /addresses/{a}/subaccountNumber/{n}, /orders, /fills (cross-check every reconcile_s) and the WS
    channel v4_subaccounts. Fills are de-duplicated by fill id and delivered once via on_fill.
  * IDEMPOTENT ORDER IDS: dYdX's OrderId = (owner, subaccount, client_id uint32, flags, clob pair). The bot's cid is a
    large int; each cid gets ONE uint32 client_id (time-based: seconds since epoch in the high 22 bits, a counter in
    the low 10, floored at the NEXT second at start, so a restart can never reuse an id a previous run sent inside the
    short-term expiry window). The (client_id, good_til_block) pair is recorded and logged BEFORE the send. A retry after a
    timeout, a sequence-mismatch or a repeated submit of the same cid re-sends the IDENTICAL OrderId + GTB, so the chain
    can hold at most one such order. An order the indexer never shows is treated as expired once GTB + a margin has
    passed AND an indexer read after that moment confirms it (expire_at).
  * the account sequence is kept here (the trader signs with TxOptions that carry the owner's account number and
    sequence, so the client's own sequence manager is off): refreshed from the chain at start and on a mismatch,
    then the identical order is re-sent once.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Callable

import websockets

from .config import SecretFilter
from .dydx import DydxEnv, ticker
from .dydx_creds import DydxCreds
from .dydx_signer import (DydxSigner, SequenceMismatch, ShortTermCancel, ShortTermOrder, SignerError, TxResult)
from .envs import EnvError
from .exchange import Exchange, OpResult, SubmitReport
from .orders import Approved, Cancel, CancelAll, Fill, LiveOrder, Modify, Place
from .ratelimit import SlidingWindow

log = logging.getLogger("lbot.dydx.ex")

QUOTE_QUANTUMS_ATOMIC_RESOLUTION = -6        # USDC, as in the client's Market.calculate_subticks
OPEN_STATUS = {"OPEN", "BEST_EFFORT_OPENED"}
DEAD_STATUS = {"FILLED", "CANCELED", "BEST_EFFORT_CANCELED"}
CLIENT_ID_BITS_LOW = 10
CLIENT_ID_BITS_HIGH = 22


def ref_ok(v) -> bool:
    """A reference/permission note counts only when it is a non-blank STRING (None/False/0 from a blank YAML value must not)."""
    return isinstance(v, str) and bool(v.strip())


def _f(x, default=0.0):
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------------------------- encoding
@dataclass(frozen=True)
class MarketParams:
    """A perpetual market's chain parameters, read from the indexer at start (never hard-coded per network)."""
    sym: str
    ticker: str
    clob_pair_id: int
    atomic_resolution: int
    quantum_conversion_exponent: int
    step_base_quantums: int
    subticks_per_tick: int
    imf: float
    mmf: float
    raw: dict = field(compare=False, hash=False, repr=False, default_factory=dict)

    @classmethod
    def from_indexer(cls, sym: str, m: dict) -> "MarketParams":
        return cls(sym, m.get("ticker") or ticker(sym), int(m["clobPairId"]), int(m["atomicResolution"]),
                   int(m["quantumConversionExponent"]), int(m["stepBaseQuantums"]), int(m["subticksPerTick"]),
                   _f(m.get("initialMarginFraction")), _f(m.get("maintenanceMarginFraction")), dict(m))

    @property
    def _size_exp(self) -> int:
        return -self.atomic_resolution

    @property
    def _price_exp(self) -> int:
        return self.atomic_resolution - self.quantum_conversion_exponent - QUOTE_QUANTUMS_ATOMIC_RESOLUTION

    @property
    def tick(self) -> float:
        return float(Decimal(self.subticks_per_tick) / Decimal(10) ** self._price_exp)

    @property
    def step(self) -> float:
        return float(Decimal(self.step_base_quantums) / Decimal(10) ** self._size_exp)

    def quantums(self, size) -> int:
        """Base quantums, rounded DOWN to the step (0 when under one step: the client would round such a size UP to
        the minimum, trading more than asked, so the adapter refuses it instead)."""
        raw = Decimal(str(size)) * Decimal(10) ** self._size_exp
        return int((raw / self.step_base_quantums).to_integral_value(ROUND_FLOOR)) * self.step_base_quantums

    def subticks(self, price, *, up: bool = False) -> int:
        """Subticks for a price, rounded to a whole tick: down for a buy limit, UP for a sell limit (the cap
        never moves toward a worse fill); at least one tick."""
        raw = Decimal(str(price)) * Decimal(10) ** self._price_exp
        mode = ROUND_CEILING if up else ROUND_FLOOR
        n = int((raw / self.subticks_per_tick).to_integral_value(mode)) * self.subticks_per_tick
        return max(n, self.subticks_per_tick)

    # floats that the client's Market.order() floors back to exactly (quantums, subticks): the middle of the step
    # or tick, so binary float error can never push the result one step down
    def size_for_client(self, quantums: int) -> float:
        return float((Decimal(quantums) + Decimal(self.step_base_quantums) / 2) / Decimal(10) ** self._size_exp)

    def price_for_client(self, subticks: int) -> float:
        return float((Decimal(subticks) + Decimal(self.subticks_per_tick) / 2) / Decimal(10) ** self._price_exp)

    def units(self, quantums: int) -> float:
        return float(Decimal(quantums) / Decimal(10) ** self._size_exp)


class ClientIds:
    """uint32 client ids, strictly increasing within a run and never reused across runs inside the expiry window.

    Layout: seconds since epoch (22 bits, wraps every 48 days) << 10 | counter. A run starts at the second after next
    (so an older run's ids are behind it), and, when `state` is given, never below the last id any run wrote there
    (the value is saved BEFORE the id is used), which also covers several restarts inside one second."""

    def __init__(self, clock: Callable[[], float] = time.time, state: Path | None = None):
        self.clock = clock
        self.state = Path(state) if state else None
        floor = ((int(clock()) + 2) & ((1 << CLIENT_ID_BITS_HIGH) - 1)) << CLIENT_ID_BITS_LOW
        self._last = floor - 1
        if self.state is not None:
            try:
                self._last = max(self._last, int(json.loads(self.state.read_text(encoding="utf-8"))["last"]) + 1)
            except (OSError, ValueError, KeyError, TypeError):
                pass

    def next(self) -> int:
        base = (int(self.clock()) & ((1 << CLIENT_ID_BITS_HIGH) - 1)) << CLIENT_ID_BITS_LOW
        nxt = base if base > self._last else self._last + 1
        if nxt >= 1 << 32:                       # the 22-bit second counter wrapped: ids that old expired long ago
            nxt -= 1 << 32
        self._last = nxt
        if self.state is not None:
            try:
                self.state.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.state.with_suffix(".tmp")
                tmp.write_text(json.dumps({"last": nxt}), encoding="utf-8")
                tmp.replace(self.state)
            except OSError as e:
                log.warning("dydx client-id state not saved (%r): relying on the time floor", e)
        return nxt


@dataclass
class SentOrder:
    """Written (and logged) BEFORE the broadcast; a retry reuses it unchanged."""
    cid: int
    client_id: int
    sym: str
    is_sell: bool
    quantums: int
    subticks: int
    reduce_only: bool
    gtb: int
    height: int
    sent_at: float
    expire_at: float
    unknown: bool = False                        # the outcome of the send is not known
    oid: str | None = None                       # the indexer's order uuid, once seen
    seen: bool = False


# ---------------------------------------------------------------------------------------------- adapter
class DydxExchange(Exchange):
    name = "dydx"

    def __init__(self, *, env: DydxEnv, creds: DydxCreds, specs: dict, feed, cfg: dict, mode: str, rest=None,
                 signer: DydxSigner | None = None, clock: Callable[[], float] = time.time, live_ok: bool = False,
                 ws_connect=None, id_state: Path | None = None):
        if mode not in ("testnet", "live"):
            raise ValueError("DydxExchange is only for testnet/live runs")
        if env.real_money and not (mode == "live" and live_ok is True):
            raise ValueError(f"{env.name} is a real-money exchange: refused outside the gated live path")
        if mode == "live" and not env.real_money:
            raise ValueError(f"mode live on test exchange {env.name}")
        if mode == "testnet" and env.real_money:
            raise ValueError(f"mode testnet on real-money exchange {env.name}")
        if mode == "live":
            dy = cfg.get("dydx") or {}
            if dy.get("eligibility_confirmed") is not True or not ref_ok(dy.get("eligibility_reference")):
                raise ValueError("dYdX live trading needs dydx.eligibility_confirmed + dydx.eligibility_reference")
        if creds.env != env.name:
            raise ValueError(f"credentials are for {creds.env!r}, not {env.name!r}")
        if signer is None:
            from .dydx_signer import RealDydxSigner                               # noqa: PLC0415
            signer = RealDydxSigner(env, creds.address, creds.subaccount, creds.private_key(), creds.authenticator_id)
        self.env, self.creds, self.specs, self.feed, self.cfg, self.mode = env, creds, specs, feed, cfg, mode
        self.rest, self.signer, self.clock = rest, signer, clock
        self._own_rest = rest is None
        self._ws_connect = ws_connect or (lambda url: websockets.connect(url, max_size=None, ping_interval=20,
                                                                          proxy=None))
        self.taker_fee_bps, self.maker_fee_bps = env.taker_fee_bps, env.maker_fee_bps
        self.params: dict[str, MarketParams] = {}
        self.by_ticker = {ticker(s): s for s in specs}
        self.orders: dict[int, LiveOrder] = {}
        self._sent: dict[int, SentOrder] = {}
        self._by_client: dict[int, int] = {}
        self._by_oid: dict[str, int] = {}
        self._recent: deque = deque(maxlen=200)
        self.foreign_orders: list[dict] = []            # long-term/conditional orders on our markets: not ours to cancel
        self.positions: dict[str, float] = {s: 0.0 for s in specs}
        self.rest_equity: float | None = None
        self.free_collateral: float | None = None
        self._rest_pos: dict[str, float] = {}
        self._rest_mark: dict[str, float] = {}
        self._fills_since_poll: list[tuple[str, float, float]] = []
        self._oracle: dict[str, float] = {}
        self._rest_at = 0.0                             # last good subaccount read
        self._orders_read_at = 0.0
        self._seen_fills: dict[str, None] = {}      # insertion order: pruning drops the OLDEST ids
        self._last_fill_at: dict[str, float] = {}
        self._mismatch_since: dict[str, float] = {}
        self._mismatch_first: dict[str, float] = {}
        self._unsettled: dict[str, bool] = {}
        self.fatal: str | None = None
        self.approver: Callable | None = None
        self.halt_check: Callable[[], tuple | None] | None = None
        self.max_approval_age_s = 2.0
        self.send_timeout_s = 6.0
        self.gtb_blocks = int(cfg.get("dydx", {}).get("gtb_blocks", 15)) if isinstance(cfg.get("dydx"), dict) else 15
        self.block_s = max(0.2, env.block_ms / 1000.0)
        self.expiry_margin_s = 8.0                      # indexer lag allowance after GTB
        self.reconcile_s = float((cfg.get("limits") or {}).get("reconcile_s_dydx", 5.0))
        self.stale_s = max(20.0, 4 * self.reconcile_s)
        dyc = cfg.get("dydx") if isinstance(cfg.get("dydx"), dict) else {}
        self.max_indexer_lag_blocks = int(dyc.get("max_indexer_lag_blocks", 20))
        self.expiry_margin_blocks = 2
        self.indexer_lag_blocks: int | None = None
        self._lag_at = 0.0
        self.rest_lim = SlidingWindow(90, window=10.0)  # indexer: 100 requests / 10 s / IP; we keep under
        self.send_lim = SlidingWindow(4, window=1.0)    # a few signed txs per second: far below chain per-block limits
        self.ids = ClientIds(clock, id_state)
        self._lock = asyncio.Lock()
        self._acct_no = 0
        self._seq = 0
        self.seq_mismatches = 0
        self._h = 0
        self._h_at = 0.0
        self._ws_connected = False
        self._ws_subscribed = asyncio.Event()
        self._ws_task: asyncio.Task | None = None
        self._poll_task: asyncio.Task | None = None
        self._reconcile_soon = False
        self._stop = False
        self._started = False
        self.errors = 0
        self._allow_resting = False                     # ONLY dydx_selftest sets this (a resting short-term GTT probe)
        self.agent_address: str | None = None           # the trader's address (dn_app's key check reads this)

    # ------------------------------------------------------------------ lifecycle
    async def start(self, background: bool = True) -> None:
        """Read market params, connect the signer, check the key is not the owner's, read the account, cancel our open
        orders, then (background=True) start the account WebSocket and the reconcile loop."""
        if self.rest is None:
            from .dydx import DydxRest                                           # noqa: PLC0415
            self.rest = DydxRest(self.env)
            await self.rest.__aenter__()
        SecretFilter.register(self.creds.private_key())
        mk = await self._get("/perpetualMarkets")
        for s in self.specs:
            m = (mk.get("markets") or {}).get(ticker(s))
            if m is None or m.get("status") != "ACTIVE":
                raise EnvError(f"dYdX {self.env.name}: market {ticker(s)} missing or not ACTIVE")
            self.params[s] = MarketParams.from_indexer(s, m)
            self._oracle[s] = _f(m.get("oraclePrice"))
        await self.signer.connect()
        self.agent_address = self.signer.trader_address()
        if str(self.agent_address).lower() == self.creds.address.lower():
            raise EnvError("DYDX_TRADER_PRIVATE_KEY is the owner's own key (it can withdraw): register a separate "
                           "trader key and an authenticator (docs/dydx-adapter.md)")
        self._acct_no, self._seq = await self.signer.account()
        await self._refresh_height()
        st = await self._get(f"/addresses/{self.creds.address}/subaccountNumber/{self.creds.subaccount}")
        if not (st or {}).get("subaccount"):
            raise EnvError("the dYdX subaccount does not exist yet: deposit USDC into it first")
        self._ingest_subaccount(st["subaccount"], first=True)
        await self._mark_history_seen()
        await self._check_lag()
        await self._clear_orphans()
        self._started = True
        log.info("dydx account %s...%s/%d on %s ok (trader %s...), equity %s, sequence %d", self.creds.address[:9],
                 self.creds.address[-4:], self.creds.subaccount, self.env.name, str(self.agent_address)[:9],
                 self.rest_equity, self._seq)
        if not background:
            self._ws_connected = True
            self._ws_subscribed.set()
            return
        self._ws_task = asyncio.create_task(self._ws_loop(), name="dydx-account-ws")
        self._poll_task = asyncio.create_task(self._poll_loop(), name="dydx-account-poll")
        try:
            await asyncio.wait_for(self._ws_subscribed.wait(), 20.0)
        except asyncio.TimeoutError:
            raise EnvError("dYdX v4_subaccounts WebSocket did not subscribe within 20 s") from None

    async def stop(self) -> None:
        self._stop = True
        for t in (self._ws_task, self._poll_task):
            if t:
                t.cancel()
        await asyncio.gather(*(t for t in (self._ws_task, self._poll_task) if t), return_exceptions=True)
        if self._started and self.approver is not None and self.orders:
            try:
                await asyncio.wait_for(self.sweep(), 15.0)
            except Exception as e:  # noqa: BLE001 - best effort: short-term orders expire by themselves in seconds
                log.warning("dydx final sweep failed (%r): short-term orders expire on their own", e)
        try:
            await self.signer.close()
        except Exception:  # noqa: BLE001
            pass
        if self._own_rest and self.rest is not None:
            await self.rest.__aexit__(None, None, None)

    async def sweep(self) -> int:
        """Cancel everything of ours still tracked; returns how many are left (short-term orders expire in ~15 blocks)."""
        ops = [self._approve(Cancel(o.symbol, c)) for c, o in self.orders.items() if o.status != "cancelling"]
        if ops:
            await self.submit(ops)
        return len(self.orders)

    async def resync(self) -> None:
        """After a stall (laptop sleep): chain sequence, block height and a full indexer read, now."""
        self._acct_no, self._seq = await self.signer.account()
        await self._refresh_height()
        await self.reconcile()

    # ------------------------------------------------------------------ Exchange port
    def live_orders(self, sym: str | None = None) -> list[LiveOrder]:
        return [o for o in self.orders.values() if sym is None or o.symbol == sym]

    def order(self, cid: int) -> LiveOrder | None:
        return self.orders.get(cid)

    def pos_units(self, sym: str) -> float:
        return self.positions.get(sym, 0.0)

    def _mid(self, sym):
        b = getattr(self.feed, "books", {}).get(sym)
        return getattr(b, "mid", None) if b is not None else None

    def equity(self) -> float | None:
        if self.rest_equity is None:
            return None
        adj = 0.0
        for s, p0 in self._rest_pos.items():
            m0, m1 = self._rest_mark.get(s), self._mid(s)
            if m0 and m1 and p0:
                adj += p0 * (m1 - m0)
        for s, q, px in self._fills_since_poll:
            m1 = self._mid(s)
            if m1:
                adj += q * (m1 - px)
        return self.rest_equity + adj

    def liq_distance_pct(self, sym: str) -> float | None:
        """Distance (% of the oracle price) to liquidation for a single cross-margin position:
        equity(p) = E0 + s (p - p0) falls to mmf |s| p. Short: p = (E0 + |s| p0) / (|s| (1 + mmf)); long:
        p = (|s| p0 - E0) / (|s| (1 - mmf)). Other positions in the subaccount are ignored (the pair has one)."""
        s = self.pos_units(sym)
        p0 = self._oracle.get(sym) or self._mid(sym)
        eq, pr = self.rest_equity, self.params.get(sym)
        if not s or abs(s) < 1e-12 or not p0 or eq is None or pr is None:
            return None
        a = abs(s)
        if s < 0:
            liq = (eq + a * p0) / (a * (1 + pr.mmf))
        else:
            liq = (a * p0 - eq) / (a * (1 - pr.mmf))
        if liq <= 0:
            return 0.0 if s > 0 else None
        return abs(liq - p0) / p0 * 100.0

    def healthy(self) -> bool:
        """False (orders pulled) when the account stream is down, the indexer read is stale, or the chain refused us."""
        lag_ok = (self.indexer_lag_blocks is not None and self.clock() - self._lag_at < self.stale_s
                  and self.indexer_lag_blocks <= self.max_indexer_lag_blocks)      # never measured / stale = unhealthy
        return (self._ws_connected and self.clock() - self._rest_at < self.stale_s and self.fatal is None
                and not self._stop and lag_ok)

    def unsettled(self, sym: str) -> bool:
        return bool(self._unsettled.get(sym)) or any(self._sent[c].unknown for c, o in self.orders.items()
                                                     if o.symbol == sym and c in self._sent)

    # ------------------------------------------------------------------ indexer
    async def _get(self, path: str, params: dict | None = None):
        if not await self.rest_lim.acquire(1, max_wait=10.0):
            raise RuntimeError("no indexer budget")
        return await asyncio.wait_for(self.rest.get(path, params), 15.0)

    async def _refresh_height(self) -> int:
        self._h = await asyncio.wait_for(self.signer.block_height(), 8.0)
        self._h_at = self.clock()
        return self._h

    async def _height(self) -> int:
        if self.clock() - self._h_at > 0.4:
            return await self._refresh_height()
        return self._h

    # ------------------------------------------------------------------ submit
    def _approve(self, op):
        if self.approver is None:
            raise RuntimeError("DydxExchange.approver (risk.approve) is not wired")
        return self.approver(op)

    def _precheck(self, a: Approved) -> str | None:
        op = a.op
        if not isinstance(op, Place):
            return None
        if a.t is not None and self.clock() - a.t > self.max_approval_age_s:
            return "stale-approval"
        h = self.halt_check() if self.halt_check else None
        if h is not None and not (op.reduce_only and h[1]):
            return "halted-before-send"
        return None

    async def submit(self, ops: list[Approved]) -> SubmitReport:
        self.require_approved(ops)
        rep = SubmitReport(requests_used=0)
        out: list[OpResult] = []
        async with self._lock:
            for i, a in enumerate(ops):
                if rep.rate_limited or self.fatal:
                    out.append(OpResult(False, "skipped-after-error"))
                    continue
                op = a.op
                if isinstance(op, Place):
                    out.append(await self._place(a, op, rep))
                elif isinstance(op, Modify):
                    out.append(OpResult(False, "dydx-taker-only: modify refused (no resting orders on dYdX)"))
                elif isinstance(op, Cancel):
                    out.append(await self._cancel_cids([op.cid], rep))
                elif isinstance(op, CancelAll):
                    cids = [c for c, o in self.orders.items() if op.symbol is None or o.symbol == op.symbol]
                    out.append(await self._cancel_cids(cids, rep) if cids else OpResult(True, "nothing-to-cancel"))
                else:
                    raise TypeError(f"unexpected op {op!r}")
        rep.results = out
        return rep

    async def _place(self, a: Approved, op: Place, rep: SubmitReport) -> OpResult:
        if op.tif != "ioc" and not (op.tif == "gtt" and self._allow_resting):
            return OpResult(False, "dydx-taker-only: post-only/resting orders are refused (IOC only)")
        pr = self.params.get(op.symbol)
        if pr is None:
            return OpResult(False, "unknown-market")
        why = self._precheck(a)
        if why:
            return OpResult(False, why)
        if not (math.isfinite(op.price) and op.price > 0 and math.isfinite(op.size) and op.size > 0):
            return OpResult(False, "bad-price-or-size")
        q = pr.quantums(op.size)
        if q <= 0:
            return OpResult(False, "below-step")
        st = pr.subticks(op.price, up=op.is_ask)
        rec = self._sent.get(op.cid)
        existing = rec is not None
        if rec is not None:                                    # the same cid again: identical order, identical id
            if (rec.sym, rec.is_sell, rec.quantums, rec.subticks, rec.reduce_only) != (
                    op.symbol, op.is_ask, q, st, op.reduce_only):
                return OpResult(False, "cid-reused-with-different-order")
            if self.clock() >= rec.expire_at:
                return OpResult(False, "cid-expired")
        else:
            if not self.send_lim.try_acquire(1):
                rep.rate_limited, rep.retry_after = True, 1.0
                return OpResult(False, "rate-limited")
            try:
                h = await self._height()
            except (asyncio.TimeoutError, SignerError, OSError) as e:
                return OpResult(False, f"no-block-height:{type(e).__name__}")
            gtb = h + self.gtb_blocks
            now = self.clock()
            rec = SentOrder(op.cid, self.ids.next(), op.symbol, op.is_ask, q, st, op.reduce_only, gtb, h, now,
                            now + (gtb - h) * self.block_s + self.expiry_margin_s)
            # write-ahead: recorded and logged BEFORE anything is sent
            self._sent[op.cid] = rec
            self._by_client[rec.client_id] = op.cid
            self.orders[op.cid] = LiveOrder(cid=op.cid, symbol=op.symbol, is_ask=op.is_ask, price=op.price,
                                            size=pr.units(q), orig_size=pr.units(q), created=now, modified=now,
                                            status="pending", reduce_only=op.reduce_only, tag=op.tag, tif=op.tif)
            log.info("dydx place cid=%d client_id=%d gtb=%d (h=%d) %s %s q=%d st=%d reduce=%s", op.cid, rec.client_id,
                     gtb, h, "SELL" if op.is_ask else "BUY", op.symbol, q, st, op.reduce_only)
        order = ShortTermOrder(pr.raw, self.creds.address, self.creds.subaccount, rec.client_id, op.is_ask, q, st,
                               pr.size_for_client(q), pr.price_for_client(st), op.reduce_only, rec.gtb, op.tif)
        rep.requests_used += 1
        kind, r = await self._broadcast(lambda n, s: self.signer.place(order, account_number=n, sequence=s))
        was_unknown = kind == "unknown"
        if kind == "unknown":
            # a timeout or transport error: re-send the IDENTICAL OrderId + GTB (it cannot create a second order)
            try:
                await self._resync_seq()
                if await self._height() < rec.gtb:
                    rep.requests_used += 1
                    kind, r = await self._broadcast(lambda n, s: self.signer.place(order, account_number=n,
                                                                                   sequence=s))
            except (asyncio.TimeoutError, SignerError, OSError):
                pass
        if kind == "ok" or (kind == "rejected" and _duplicate(r)):
            rec.unknown = False
            return OpResult(True, "accepted")
        if kind == "rejected" and (was_unknown or rec.unknown):
            # the FIRST send's outcome is unknown, so the order may be live or already filled: whatever wording the
            # chain used for refusing the identical re-send, never forget it. The indexer (orders/fills) or the chain
            # height past GTB + margin settles it; the market stays unsettled meanwhile
            kind = "unknown"
        if kind == "unknown":
            rec.unknown = True
            self._unsettled[op.symbol] = True
            self.errors += 1
            log.warning("dydx place cid=%d outcome unknown: the indexer settles it (expire_at in %.0f s)", op.cid,
                        rec.expire_at - self.clock())
            return OpResult(True, "unknown-outcome")
        if not existing:
            self._forget(op.cid)        # a first send the chain refused outright: nothing is live
        # an EXISTING cid keeps its record (client id, GTB) on ANY rejection until its expiry is confirmed: the order
        # may be live or filled, and a later submit of that cid must reuse the same id, never mint a new one
        self.errors += 1
        if "not authorized" in str(r).lower() or "authenticator" in str(r).lower():
            self.fatal = f"dYdX refused the trader key: {str(r)[:100]}"
            log.error("FATAL: %s", self.fatal)
        return OpResult(False, f"rejected:{getattr(r, 'code', '')}:{getattr(r, 'log', r)}"[:160],
                        getattr(r, "code", None))

    async def _cancel_cids(self, cids: list[int], rep: SubmitReport) -> OpResult:
        worst = OpResult(True, "accepted")
        for cid in cids:
            rec, lo = self._sent.get(cid), self.orders.get(cid)
            if rec is None or lo is None:
                worst = OpResult(False, "unknown-order") if worst.ok and len(cids) == 1 else worst
                continue
            try:
                h = await self._height()
            except (asyncio.TimeoutError, SignerError, OSError):
                h = self._h
            c = ShortTermCancel(self.params[rec.sym].raw, self.creds.address, self.creds.subaccount, rec.client_id,
                                max(rec.gtb, h + 5))
            lo.status, lo.cancel_at = "cancelling", self.clock()
            rep.requests_used += 1
            kind, r = await self._broadcast(lambda n, s, c=c: self.signer.cancel(c, account_number=n, sequence=s))
            if kind == "rejected" and worst.ok:
                worst = OpResult(False, f"rejected:{getattr(r, 'code', '')}:{getattr(r, 'log', r)}"[:160])
            elif kind == "unknown" and worst.ok:
                worst = OpResult(True, "unknown-outcome")
        return worst

    def stuck_cancels(self, now: float, after_s: float = 4.0) -> list[Approved]:
        out = []
        for c, o in self.orders.items():
            rec = self._sent.get(c)
            if o.status == "cancelling" and o.cancel_at is not None and now - o.cancel_at > after_s \
                    and rec is not None and now < rec.expire_at:
                out.append(self._approve(Cancel(o.symbol, c)))
        return out

    # ------------------------------------------------------------------ signing / sequence
    async def _resync_seq(self, expected: int | None = None) -> None:
        if expected is not None:
            self._seq = expected
            return
        self._acct_no, self._seq = await asyncio.wait_for(self.signer.account(), 8.0)

    async def _broadcast(self, call) -> tuple[str, object]:
        """One signed tx. Returns (ok | rejected | unknown, TxResult or detail). A sequence mismatch refreshes the
        sequence from the chain and re-sends the identical tx once."""
        for attempt in range(2):
            try:
                r: TxResult = await asyncio.wait_for(call(self._acct_no, self._seq), self.send_timeout_s)
            except SequenceMismatch as e:
                self.seq_mismatches += 1
                log.warning("dydx sequence mismatch (%s): refreshing from the chain", str(e)[:100])
                if attempt:
                    return "rejected", f"sequence mismatch twice: {e}"
                try:
                    await self._resync_seq(e.expected)
                except (asyncio.TimeoutError, SignerError, OSError):
                    return "unknown", "sequence refresh failed"
                continue
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, SignerError, OSError, ConnectionError) as e:
                return "unknown", f"{type(e).__name__}"
            if r.ok:
                self._seq += 1
                return "ok", r
            return "rejected", r
        return "rejected", "sequence"

    # ------------------------------------------------------------------ state from the indexer
    def _forget(self, cid: int) -> None:
        self.orders.pop(cid, None)
        rec = self._sent.pop(cid, None)
        if rec is not None:
            self._by_client.pop(rec.client_id, None)
            if rec.oid:
                self._by_oid.pop(rec.oid, None)

    def _drop(self, cid: int) -> None:
        """The order is over (indexer says so). Its record (cid -> client id) stays until expiry so that a late retry of
        the same cid re-sends the identical order instead of minting a new id; reconcile() forgets it afterwards."""
        lo = self.orders.pop(cid, None)
        rec = self._sent.get(cid)
        if lo is not None:
            self._recent.append((self.clock(), lo, rec.oid if rec else None))

    def _sym_of_market(self, v) -> str | None:
        return self.by_ticker.get(str(v)) if v else None

    def _ingest_subaccount(self, sub: dict, first: bool = False) -> None:
        eq = _f(sub.get("equity"), None) if sub.get("equity") not in (None, "") else None
        if eq is not None:
            self.rest_equity = eq
            self.free_collateral = _f(sub.get("freeCollateral"), self.free_collateral or 0.0)
            self._rest_at = self.clock()
            self._rest_pos, self._rest_mark, self._fills_since_poll = {}, {}, []
        open_pos = sub.get("openPerpetualPositions") or {}
        for s in self.specs:
            p = open_pos.get(ticker(s))
            units = self._pos_units(p) if p else 0.0
            if eq is not None:
                self._rest_pos[s] = units
                m = self._mid(s)
                if m:
                    self._rest_mark[s] = m
            self._adopt_position(s, units, first)

    @staticmethod
    def _pos_units(p: dict) -> float:
        size = abs(_f(p.get("size")))
        if str(p.get("status", "OPEN")).upper() == "CLOSED":
            return 0.0
        return -size if str(p.get("side", "")).upper() == "SHORT" or _f(p.get("size")) < 0 else size

    def _adopt_position(self, sym: str, units: float, first: bool) -> None:
        """Our fills apply as they stream in, so a read can predate or postdate one. The indexer wins once a
        disagreement has lasted 3 s with no fill in between, and in any case after 60 s."""
        now = self.clock()
        step = self.params[sym].step if sym in self.params else 0.01
        if abs(self.positions.get(sym, 0.0) - units) <= step * 0.5:
            self._mismatch_since.pop(sym, None)
            self._mismatch_first.pop(sym, None)
            return
        if first:
            self.positions[sym] = units
            return
        first_seen = self._mismatch_first.setdefault(sym, now)
        since = self._mismatch_since.get(sym)
        if (since is None or self._last_fill_at.get(sym, -1.0) >= since) and now - first_seen < 60.0:
            self._mismatch_since[sym] = now
            return
        if now - (since if since is not None else now) >= 3.0 or now - first_seen >= 60.0:
            log.warning("position mismatch %s for %.1f s: ours %.6f, indexer %.6f: adopting the indexer's", sym,
                        now - first_seen, self.positions.get(sym, 0.0), units)
            self.positions[sym] = units
            self._mismatch_since.pop(sym, None)
            self._mismatch_first.pop(sym, None)

    def _ingest_order_row(self, row: dict) -> int | None:
        """An indexer order row. Ours (by client id) update the LiveOrder; returns its cid."""
        try:
            client_id = int(row.get("clientId"))
        except (TypeError, ValueError):
            return None
        cid = self._by_client.get(client_id)
        rec = self._sent.get(cid) if cid is not None else None
        if rec is None:
            return None
        oid = row.get("id")
        if oid:
            rec.oid = str(oid)
            self._by_oid[rec.oid] = cid
        rec.seen = True
        rec.unknown = False
        st = str(row.get("status", "")).upper()
        lo = self.orders.get(cid)
        if st in DEAD_STATUS:
            self._drop(cid)
        elif lo is not None and lo.status != "cancelling":
            lo.status = "open" if st in OPEN_STATUS else "pending"
            tf = _f(row.get("totalFilled"), 0.0)
            lo.size = max(0.0, lo.orig_size - tf)
        return cid

    def _cid_for_fill(self, sym: str, sold: bool, price: float, oid) -> int:
        if oid and str(oid) in self._by_oid:
            return self._by_oid[str(oid)]
        now = self.clock()
        cands = [(lo.created, lo) for lo in self.orders.values()] + [
            (lo.created, lo) for t, lo, o in self._recent if now - t <= 60.0 and (not oid or o == str(oid))]
        best = None
        for created, lo in sorted(cands, key=lambda x: -x[0]):
            if lo.symbol != sym or lo.is_ask != sold or lo.cid <= 0:
                continue
            if (sold and price >= lo.price - 1e-9) or (not sold and price <= lo.price + 1e-9):
                best = lo.cid
                break
        return best or 0

    def _ingest_fill(self, r: dict) -> int:
        fid = str(r.get("id") or "")
        if not fid or fid in self._seen_fills:
            return 0
        sym = self._sym_of_market(r.get("market") or r.get("ticker"))
        if sym is None:
            return 0
        self._seen_fills[fid] = None
        if len(self._seen_fills) > 20000:
            for old in list(self._seen_fills)[:10000]:
                del self._seen_fills[old]
        price, size = _f(r.get("price")), _f(r.get("size"))
        if price <= 0 or size <= 0:
            return 0
        sold = str(r.get("side", "")).upper() == "SELL"
        maker = str(r.get("liquidity", "TAKER")).upper() == "MAKER"
        fee = _f(r.get("fee"), None) if r.get("fee") not in (None, "") else None
        if fee is None:
            fee = price * size * (self.maker_fee_bps if maker else self.taker_fee_bps) / 1e4
        f = Fill(sym, sold, price, size, self.clock(), self._cid_for_fill(sym, sold, price, r.get("orderId")),
                 fee_usd=fee, maker=maker, mid=self._mid(sym))
        self.positions[sym] = self.positions.get(sym, 0.0) + (-size if sold else size)
        self._last_fill_at[sym] = self.clock()
        self._fills_since_poll.append((sym, -size if sold else size, price))
        if self.on_fill:
            self.on_fill(f)
        return 1

    async def _mark_history_seen(self) -> None:
        for s in self.specs:
            d = await self._get("/fills", {"address": self.creds.address, "subaccountNumber": self.creds.subaccount,
                                           "market": ticker(s), "marketType": "PERPETUAL", "limit": 100})
            for r in (d or {}).get("fills") or []:
                self._seen_fills[str(r.get("id"))] = None

    async def _read_orders(self) -> list[dict]:
        rows: list[dict] = []
        for s in self.specs:
            d = await self._get("/orders", {"address": self.creds.address, "subaccountNumber": self.creds.subaccount,
                                            "ticker": ticker(s), "limit": 100})
            rows += [r for r in (d if isinstance(d, list) else (d or {}).get("orders") or []) if isinstance(r, dict)]
        return rows

    async def _clear_orphans(self) -> None:
        """Start clean: cancel any open short-term order of the account on our markets (a previous run's)."""
        rows = [r for r in await self._read_orders() if str(r.get("status", "")).upper() in OPEN_STATUS]
        if not rows:
            return
        h = await self._height()
        ops = []
        for r in rows:
            sym = self._sym_of_market(r.get("ticker"))
            flags = int(_f(r.get("orderFlags"), 0))
            if sym is None:
                continue
            if flags != 0:
                self.foreign_orders.append(r)
                log.error("dYdX order %s on %s is long-term/conditional (flags %d): not ours, cancel it by hand",
                          r.get("id"), sym, flags)
                continue
            try:
                client_id = int(r["clientId"])
                gtb = int(r.get("goodTilBlock") or h)
            except (KeyError, TypeError, ValueError):
                continue
            cid = -client_id                                    # an order of a previous run: negative, never quoted on
            now = self.clock()
            sz = _f(r.get("size"))
            self._sent[cid] = SentOrder(cid, client_id, sym, str(r.get("side")).upper() == "SELL", 0, 0,
                                        bool(r.get("reduceOnly")), gtb, h, now, now + max(0, gtb - h) * self.block_s
                                        + self.expiry_margin_s, seen=True, oid=r.get("id"))
            self._by_client[client_id] = cid
            self.orders[cid] = LiveOrder(cid, sym, str(r.get("side")).upper() == "SELL", _f(r.get("price")), sz, sz,
                                         now, now, "open", reduce_only=bool(r.get("reduceOnly")), tag="orphan",
                                         tif="ioc")
            ops.append(self._approve(Cancel(sym, cid)))
        if ops:
            log.warning("cancelling %d open dYdX order(s) left by a previous run", len(ops))
            await self.submit(ops)

    # ------------------------------------------------------------------ reconcile
    async def _check_lag(self) -> None:
        """The indexer's own height against the node's: a lagging indexer is old truth. FAILS CLOSED: a reading that
        cannot be made leaves the last one to age out (healthy() needs a lag reading younger than stale_s)."""
        try:
            node_h = await self._refresh_height()
            ih = int(float(((await self._get("/height")) or {}).get("height")))
            self.indexer_lag_blocks, self._lag_at = max(0, node_h - ih), self.clock()
            if self.indexer_lag_blocks > self.max_indexer_lag_blocks:
                log.warning("dydx indexer is %d blocks behind the node: unhealthy until it catches up",
                            self.indexer_lag_blocks)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("dydx indexer height check failed (%r): unhealthy once the last reading is stale", e)

    async def reconcile(self) -> None:
        """REST cross-check: equity and positions, order states, fills missed by the stream, expired orders."""
        await self._check_lag()
        st = await self._get(f"/addresses/{self.creds.address}/subaccountNumber/{self.creds.subaccount}")
        sub = (st or {}).get("subaccount")
        if sub:
            self._ingest_subaccount(sub)
        for s in self.specs:
            try:
                m = (await self._get("/perpetualMarkets", {"ticker": ticker(s)})).get("markets", {}).get(ticker(s))
                if m and _f(m.get("oraclePrice")) > 0:
                    self._oracle[s] = _f(m["oraclePrice"])
            except Exception as e:  # noqa: BLE001 - the oracle only feeds liq_distance_pct
                log.debug("dydx oracle read failed: %r", e)
        t_read = self.clock()
        for r in await self._read_orders():
            self._ingest_order_row(r)
        for s in self.specs:
            d = await self._get("/fills", {"address": self.creds.address, "subaccountNumber": self.creds.subaccount,
                                           "market": ticker(s), "marketType": "PERPETUAL", "limit": 100})
            for r in sorted((d or {}).get("fills") or [], key=lambda r: str(r.get("createdAt"))):
                self._ingest_fill(r)
        self._orders_read_at = t_read
        now = self.clock()
        for cid, rec in list(self._sent.items()):
            if now >= rec.expire_at and t_read >= rec.expire_at and self._h >= rec.gtb + self.expiry_margin_blocks:
                # GTB + margin passed and an indexer read AFTER that moment: gone (filled/cancelled/expired)
                if cid in self.orders:
                    log.info("dydx order cid=%d expired (GTB %d), not on the indexer: dropped", cid, rec.gtb)
                self.orders.pop(cid, None)
                self._forget(cid)
        for s in list(self._unsettled):
            if not any(self._sent[c].unknown for c, o in self.orders.items() if o.symbol == s and c in self._sent):
                self._unsettled.pop(s, None)

    async def _poll_loop(self) -> None:
        last = self.clock()
        while not self._stop:
            await asyncio.sleep(0.5)
            now = self.clock()
            busy = any(o.status in ("pending", "cancelling") for o in self.orders.values())
            if not (now - last >= self.reconcile_s or self._reconcile_soon or (busy and now - last >= 2.0)):
                continue
            last, self._reconcile_soon = now, False
            try:
                await self.reconcile()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("dydx reconcile failed: %r", e)

    # ------------------------------------------------------------------ websocket v4_subaccounts
    def handle_ws(self, msg: dict) -> None:
        t, c = msg.get("type"), msg.get("contents") or {}
        try:
            if t == "subscribed":
                sub = c.get("subaccount")
                if sub:
                    self._ingest_subaccount(sub)
                for r in c.get("orders") or []:
                    self._ingest_order_row(r)
                self._ws_subscribed.set()
            elif t == "channel_data":
                self._ingest_ws_contents(c)
            elif t == "channel_batch_data":
                for part in c if isinstance(c, list) else [c]:
                    self._ingest_ws_contents(part)
            elif t == "error":
                raise ConnectionError(f"dYdX indexer error: {str(msg.get('message'))[:160]}")
        except ConnectionError:
            raise
        except Exception:  # noqa: BLE001 - one malformed push must not kill the stream
            log.exception("dydx account message could not be applied")

    def _ingest_ws_contents(self, c: dict) -> None:
        for r in c.get("orders") or []:
            self._ingest_order_row(r)
        for r in c.get("fills") or []:
            self._ingest_fill(r)
        for p in c.get("perpetualPositions") or []:
            sym = self._sym_of_market(p.get("market"))
            if sym is not None:
                self._adopt_position(sym, self._pos_units(p), False)

    async def _ws_loop(self) -> None:
        backoff = 1.0
        sid = f"{self.creds.address}/{self.creds.subaccount}"
        while not self._stop:
            t_conn = time.monotonic()
            try:
                async with self._ws_connect(self.env.ws) as ws:
                    await ws.send(json.dumps({"type": "subscribe", "channel": "v4_subaccounts", "id": sid}))
                    self._ws_connected = True
                    if self._rest_at:
                        self._reconcile_soon = True               # a (re)connect: read the indexer now
                    while not self._stop:
                        raw = await ws.recv()
                        try:
                            msg = json.loads(raw)
                        except ValueError:
                            continue
                        if isinstance(msg, dict):
                            self.handle_ws(msg)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("dydx account ws down (%r); reconnect in %.0fs", e, backoff)
            finally:
                self._ws_connected = False
            if self._stop:
                break
            if time.monotonic() - t_conn > 30.0:
                backoff = 1.0
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)


def _duplicate(r) -> bool:
    low = str(getattr(r, "log", r)).lower()
    return "already exists" in low or "duplicate" in low or "already in mempool" in low or "tx already in cache" in low
