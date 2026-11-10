"""LighterExchange: the real order venue (testnet and live use this same class).

Safety properties (each is tested, see tests/test_lighter_exchange.py):
  * submit() takes only Approved ops, so every order has been through RiskManager.approve();
  * nothing is sent unless __init__ was handed a SignerPort and the env/creds/gate checks passed
    upstream (config.check_live_gate, app.build): a paper run never constructs this class;
  * every transaction of a batch uses ONE API key and consecutive nonces (the Lighter rule), the nonce
    is only advanced after the API accepted the batch, and a nonce error re-reads nextNonce and
    re-signs once; an unknown outcome (timeout) marks the nonce dirty and is resolved by reading
    nextNonce before the next send, never by guessing;
  * a rate-limit answer (HTTP 429/405, code 23000) is reported to the engine, which backs off and
    counts it toward the rate halt;
  * error 52002 (Standard trading limit reached) sets `fatal`, which halts quoting (reduce-only exits
    stay possible);
  * the account WebSocket is the source of truth for fills and order state, a REST poll every
    `reconcile_s` cross-checks it (positions, equity, orphan orders). After every WebSocket (re)connect,
    and after a stall (resync()), orders, positions and equity are re-read over REST and the adapter reports
    itself unhealthy (the engine pulls its quotes) until that read has landed;
  * the bot cancels only orders it can identify as its own (client index in orders.is_own_cid range). The one
    exception is the startup sweep (_clear_orphans), which clears every order resting on the bot's own
    markets, including hand-placed ones (client index 0, cancelled by order index).

Idempotent submits (an order whose send timed out or errored AFTER leaving cannot become a duplicate):
  * the order is recorded locally as `pending` under its unique cid BEFORE the send and stays there when
    the outcome is unknown, so the engine never places a second order for that side while it is unresolved;
  * the nonce is marked dirty and re-read before anything else is signed, so a late-landing tx and its
    successor can never both execute (the sequencer takes each nonce once);
  * if the tx did land, the WebSocket/reconcile promotes the pending order to open (same cid); if it did not,
    reconcile drops the pending record after 30 s and the engine places a NEW cid; if it lands even later,
    reconcile finds an own-range order it does not know and cancels it as an orphan.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Callable

import websockets

from .config import Creds
from .envs import Env
from .exchange import Exchange, OpResult, SubmitReport
from .marketdata import LighterFeed, Rest
from .markets import MarketSpec
from .orders import (Approved, Cancel, CancelAll, Fill, LiveOrder, Modify, Place, is_own_cid)
from .positions import PositionBook
from .ratelimit import SlidingWindow
from .signer_port import SendError, SignError, Signed, SignerPort

log = logging.getLogger("lbot.lighter")

RATE_CODES = {23000, 30009, 30010}
NONCE_CODES = {21104, 21105}
STANDARD_LIMIT = 52002
DEAD_STATUSES = {"filled", "canceled", "canceled-post-only", "canceled-reduce-only",
                 "canceled-position-not-allowed", "canceled-margin-not-allowed", "canceled-too-much-slippage",
                 "canceled-not-enough-liquidity", "canceled-self-trade", "canceled-expired", "canceled-oco",
                 "canceled-child", "canceled-liquidation", "canceled-invalid-balance"}


def _f(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


class LighterExchange(Exchange):
    name = "lighter"

    def __init__(self, *, env: Env, creds: Creds, specs: dict[str, MarketSpec], feed: LighterFeed,
                 rest: Rest, limiter: SlidingWindow, cfg: dict, mode: str,
                 signer: SignerPort | None = None, clock: Callable[[], float] = time.time,
                 live_ok: bool = False):
        if mode not in ("testnet", "live"):
            raise ValueError("LighterExchange is only for testnet/live runs")
        if env.real_money and not (mode == "live" and live_ok is True):
            # second line of defence behind config.check_live_gate: only the live path, after the gate,
            # passes live_ok=True
            raise ValueError(f"{env.name} is a real-money exchange: refused outside the gated live path")
        if mode == "live" and not env.real_money:
            raise ValueError(f"mode live on test exchange {env.name}")
        if creds.env != env.name:
            raise ValueError(f"credentials are for {creds.env!r}, not {env.name!r}")
        self.env, self.creds, self.specs, self.feed = env, creds, specs, feed
        self.rest, self.limiter, self.cfg, self.mode, self.clock = rest, limiter, cfg, mode, clock
        self.by_id = {sp.market_id: s for s, sp in specs.items()}
        self.signer = signer
        self.orders: dict[int, LiveOrder] = {}
        self.book = PositionBook()                    # our own fill accounting (cross-check only)
        self.positions: dict[str, float] = {s: 0.0 for s in specs}
        self.liq_price: dict[str, float] = {}
        self.rest_equity: float | None = None
        self.mark_max_age_s = 300.0                   # a last-trusted mid older than this no longer counts
        self.mark_override: dict[str, float] = {}     # engine: REST marks for markets whose book feed is blind
        self._mark_cache: dict[str, tuple[float, float]] = {}      # sym -> (last trusted mid, when)
        self._resync_pending = True                   # unhealthy until orders/positions/equity were re-read
        self._resync_task: asyncio.Task | None = None
        self._unknown_seen: set[int] = set()          # foreign orders already logged
        self._rest_mark: dict[str, float] = {}
        self._rest_pos: dict[str, float] = {}
        self._rest_at = 0.0
        self.fatal: str | None = None
        self.approver: Callable | None = None         # risk.approve: internal cancels go through it too
        self._nonce: int | None = None
        self._nonce_dirty = True
        self._lock = asyncio.Lock()
        self._seen_trades: set[int] = set()
        self._mismatch: dict[str, int] = {}
        self._ws_task: asyncio.Task | None = None
        self._poll_task: asyncio.Task | None = None
        self._ws_connected = False
        self._first_snapshot = asyncio.Event()
        self._stop = False
        self.errors = 0
        self.last_quota: int | None = None
        self.l1_hint = ""
        self.expiry_s = float(cfg["quote"]["order_expiry_s"])
        self.halt_check: Callable[[], tuple | None] | None = None   # risk.halted, re-checked right before sending
        self.max_approval_age_s = 2.0
        self.send_timeout_s = 10.0
        self._fills_since_poll: list[tuple[str, float, float]] = []   # (sym, signed qty, price)
        self._last_fill_ms = int(clock() * 1000)       # fills older than our start are history

    # ------------------------------------------------------------------ lifecycle
    async def start(self, background: bool = True) -> None:
        """Check the key, read the account, clear orphans, set leverage, then (background=True) start the
        account WebSocket and the REST reconcile loop. background=False is for tests with a fake venue."""
        if self.signer is None:
            from .signer_port import SdkSigner
            self.signer = SdkSigner(self.env, self.creds)
        st = await self.rest.get("/")
        skew = abs(self.clock() - float(st.get("timestamp", self.clock())))
        if skew > 20:
            raise SignError(f"this computer's clock is {skew:.0f} s off the exchange's: order expiries and "
                            "transaction deadlines would be rejected. Fix the Windows clock first.")
        err = self.signer.check_client()
        if err:
            raise SignError(f"API key check failed on {self.env.name}: {err} "
                            "(wrong environment, key index, or the key was never registered)")
        acct = await self._get_account()
        if acct is None:
            raise SignError(f"account {self.creds.account_index} not found on {self.env.name}")
        self._ingest_account(acct)
        self.l1_hint = (acct.get("l1_address") or "")[:6] + "..." + (acct.get("l1_address") or "")[-4:]
        log.info("account %s on %s ok (l1 %s), equity %s", self.creds.account_index, self.env.name,
                 self.l1_hint, self.rest_equity)
        await self._clear_orphans()
        await self._ensure_leverage(acct)
        self._resync_pending = False                     # start() just read the account and the orders over REST
        if not background:
            self._ws_connected = True
            self._first_snapshot.set()
            return
        self._ws_task = asyncio.create_task(self._ws_loop(), name="account-ws")
        self._poll_task = asyncio.create_task(self._poll_loop(), name="account-poll")
        try:
            await asyncio.wait_for(self._first_snapshot.wait(), 20.0)
        except asyncio.TimeoutError:
            raise SignError("account WebSocket gave no snapshot within 20 s") from None

    async def stop(self) -> None:
        self._stop = True
        for t in (self._ws_task, self._poll_task, self._resync_task):
            if t:
                t.cancel()
        await asyncio.gather(*(t for t in (self._ws_task, self._poll_task, self._resync_task) if t),
                             return_exceptions=True)
        if self.signer is not None:
            await self.signer.close()

    # ------------------------------------------------------------------ Exchange port
    def live_orders(self, sym: str | None = None) -> list[LiveOrder]:
        return [o for o in self.orders.values() if sym is None or o.symbol == sym]

    def order(self, cid: int) -> LiveOrder | None:
        return self.orders.get(cid)

    def pos_units(self, sym: str) -> float:
        return self.positions.get(sym, 0.0)

    def _mark(self, sym: str) -> float | None:
        """Live mid, else the last trusted mid if it is at most mark_max_age_s old, else None."""
        if sym in self.mark_override:
            return self.mark_override[sym]
        bk = self.feed.books.get(sym)
        m = bk.mid if bk is not None else None
        now = self.clock()
        if m:
            self._mark_cache[sym] = (m, now)
            return m
        c = self._mark_cache.get(sym)
        return c[0] if c is not None and now - c[1] <= self.mark_max_age_s else None

    async def fetch_rest_mark(self, sym: str) -> float | None:
        """Mid of the top of the REST order book: the mark to use while the book WebSocket is dead. One request of
        budget. None when the book is empty or crossed."""
        await self._budget()
        d = await self.rest.get("/api/v1/orderBookOrders", {"market_id": self.specs[sym].market_id, "limit": 1})
        bids, asks = d.get("bids") or [], d.get("asks") or []
        if not bids or not asks:
            return None
        b, a = _f(bids[0].get("price")), _f(asks[0].get("price"))
        return (a + b) / 2 if 0 < b < a else None

    def marks_missing(self) -> list[str]:
        """Markets with a position whose price move since the last REST poll cannot be adjusted for (no live or
        recent mark, or no mark at poll time): equity() is then not a number a loss halt may act on."""
        out = []
        for s, p0 in self._rest_pos.items():
            if p0 and (s not in self._rest_mark or self._mark(s) is None):
                out.append(s)
        for s, q, px in self._fills_since_poll:
            if q and self._mark(s) is None and s not in out:
                out.append(s)
        return out

    def equity(self) -> float | None:
        if self.rest_equity is None:
            return None
        adj = 0.0
        for s, p0 in self._rest_pos.items():
            m0, m1 = self._rest_mark.get(s), self._mark(s)
            if m0 and m1 and p0:
                adj += p0 * (m1 - m0)
        for s, q, px in self._fills_since_poll:          # a fill since the poll: cash moved at px, mark at mid
            m1 = self._mark(s)
            if m1:
                adj += q * (m1 - px)
        return self.rest_equity + adj

    def liq_distance_pct(self, sym: str) -> float | None:
        lp, m = self.liq_price.get(sym), self.feed.books[sym].mid
        if not lp or lp <= 0 or not m or abs(self.pos_units(sym)) < 1e-12:
            return None
        return abs(m - lp) / m * 100.0

    def healthy(self) -> bool:
        return (self._ws_connected and not self._resync_pending and self.clock() - self._rest_at < 120
                and self.fatal is None)

    # ------------------------------------------------------------------ nonce
    async def _fetch_nonce(self) -> int:
        """Read nextNonce, waiting at most 2 s for budget: this runs under the send lock, so it must never
        stall the kill path (a cancel that cannot be signed now is retried on the next tick)."""
        if getattr(self.rest, "limiter", None) is self.limiter:
            d = await self.rest.get("/api/v1/nextNonce", {"account_index": self.creds.account_index,
                                                          "api_key_index": self.creds.api_key_index}, max_wait=2.0)
        else:
            if not await self.limiter.acquire(1, max_wait=2.0):
                raise Rest.NoBudget("no request budget for nextNonce")
            d = await self.rest.get("/api/v1/nextNonce", {"account_index": self.creds.account_index,
                                                          "api_key_index": self.creds.api_key_index})
        return int(d["nonce"])

    async def _ensure_nonce(self) -> None:
        if self._nonce is None or self._nonce_dirty:
            self._nonce = await self._fetch_nonce()
            self._nonce_dirty = False

    # ------------------------------------------------------------------ submit
    def _sign_ops(self, ops: list[Approved], first_nonce: int) -> tuple[list[Signed], list[Approved]]:
        """Sign each op with consecutive nonces. Returns (signed, ops_in_same_order)."""
        sg = self.signer
        out: list[Signed] = []
        n = first_nonce
        exp_ms = int((self.clock() + self.expiry_s) * 1000)
        for a in ops:
            op = a.op
            if isinstance(op, Place):
                sp = self.specs[op.symbol]
                out.append(sg.create_order(market_index=sp.market_id, cid=op.cid, base_amount=sp.sz_i(op.size),
                                           price=sp.px_i(op.price), is_ask=op.is_ask,
                                           post_only=(op.tif == "post_only"), reduce_only=op.reduce_only,
                                           expiry_ms=exp_ms, nonce=n))
            elif isinstance(op, Modify):
                cur = self.orders[op.cid]
                sp = self.specs[cur.symbol]
                out.append(sg.modify_order(market_index=sp.market_id, cid=op.cid, base_amount=sp.sz_i(op.size),
                                           price=sp.px_i(op.price), nonce=n))
            elif isinstance(op, Cancel):
                sp = self.specs[op.symbol]
                out.append(sg.cancel_order(market_index=sp.market_id, cid=op.cid, nonce=n))
            elif isinstance(op, CancelAll):
                mi = None if op.symbol is None else self.specs[op.symbol].market_id
                out.append(sg.cancel_all(market_index=mi, nonce=n))
            else:
                raise TypeError(f"unexpected op {op!r}")
            n += 1
        return out, ops

    # CancelAll is ONE native immediate cancel-all transaction. Orders that are still alive 4 s later
    # (the transaction failed, or the WebSocket never confirmed) get individual cancels from
    # stuck_cancels(): the kill path does not depend on a single mechanism working.

    def stuck_cancels(self, now: float, after_s: float = 4.0) -> list[Approved]:
        """Per-order cancels for orders still alive after a cancel; 4 s, then doubling up to 60 s per order
        so a venue that ignores cancels cannot make us burn the request budget."""
        out: list[Approved] = []
        for o in self.orders.values():
            if o.status != "cancelling" or o.cancel_at is None:
                continue
            tries = getattr(o, "_cancel_tries", 0)
            wait = after_s if o.cancel_at == 0.0 else min(60.0, after_s * (2 ** tries))
            if now - o.cancel_at > wait:
                o.cancel_at = now
                o._cancel_tries = tries + 1                     # type: ignore[attr-defined]
                out.append(self._approve(Cancel(o.symbol, o.cid)))
        return out

    def _approve(self, op):
        if self.approver is None:
            raise RuntimeError("LighterExchange.approver (risk.approve) is not wired")
        return self.approver(op)

    async def submit(self, ops: list[Approved]) -> SubmitReport:
        self.require_approved(ops)
        rep = SubmitReport(requests_used=1)
        results: dict[int, OpResult] = {}
        flat: list[tuple[int, Approved]] = []
        for i, a in enumerate(ops):
            op = a.op
            if isinstance(op, CancelAll):
                if any(op.symbol is None or o.symbol == op.symbol for o in self.orders.values()):
                    flat.append((i, a))
                else:
                    results[i] = OpResult(True, "nothing-to-cancel")
            elif isinstance(op, (Modify, Cancel)) and op.cid not in self.orders:
                results[i] = OpResult(False, "unknown-order")           # already gone: harmless
            else:
                flat.append((i, a))
        for k in range(0, len(flat), 12):
            chunk = flat[k:k + 12]
            res = await self._send_chunk([a for _, a in chunk], rep)
            for (i, _), r in zip(chunk, res):
                results[i] = r
            if rep.rate_limited or self.fatal:
                for i, _ in flat[k + 12:]:
                    results[i] = OpResult(False, "skipped-after-error")
                break
        rep.results = [results[i] for i in range(len(ops))]
        return rep

    def _precheck(self, a: Approved) -> str | None:
        """Last look before signing: an approval that is stale, or a halt that started after it was
        approved, stops a create/modify here (cancels always go)."""
        op = a.op
        if not isinstance(op, (Place, Modify)):
            return None
        if a.t is not None and self.clock() - a.t > self.max_approval_age_s:
            return "stale-approval"
        h = self.halt_check() if self.halt_check else None
        if h is not None and not (isinstance(op, Place) and op.reduce_only and h[1]):
            return "halted-before-send"
        return None

    async def _send_chunk(self, chunk: list[Approved], rep: SubmitReport) -> list[OpResult]:
        async with self._lock:
            results: list[OpResult | None] = [None] * len(chunk)
            for i, a in enumerate(chunk):
                why = self._precheck(a)
                if why:
                    results[i] = OpResult(False, why)
            send = [a for a, r in zip(chunk, results) if r is None]
            if not send:
                return results                                         # type: ignore[return-value]
            res = await self._send_locked(send, rep)
            it = iter(res)
            return [r if r is not None else next(it) for r in results]

    async def _send_locked(self, chunk: list[Approved], rep: SubmitReport) -> list[OpResult]:
        for attempt in (1, 2):
            try:
                await self._ensure_nonce()
                signed, _ = self._sign_ops(chunk, self._nonce)
            except SignError as e:
                log.error("signing failed: %s", e)
                self.errors += 1
                return [OpResult(False, f"sign-error:{e}"[:120]) for _ in chunk]
            except Exception as e:   # nonce fetch failed (rate limit, network)
                if isinstance(e, Rest.RateLimited):
                    rep.rate_limited = True
                self.errors += 1
                return [OpResult(False, f"nonce-error:{e!r}"[:120]) for _ in chunk]
            self._mark_pending(chunk)
            try:
                resp = await asyncio.wait_for(self.signer.send(signed), self.send_timeout_s)
            except SendError as e:
                if e.status in (429, 405) or e.code in RATE_CODES:
                    rep.rate_limited = True
                    self._unmark(chunk)
                    return [OpResult(False, f"rate-limited:{e.code}", e.code) for _ in chunk]
                if e.status == 0 or e.status >= 500:
                    # a gateway error says nothing about whether the sequencer took it: unknown outcome
                    self._keep_alt(chunk)
                    self._nonce_dirty = True
                    self.errors += 1
                    log.warning("send got HTTP %s: outcome unknown, nonce marked dirty", e.status)
                    return [OpResult(True, "unknown-outcome") for _ in chunk]
                nonce_err = e.code in NONCE_CODES or "nonce" in (e.message or "").lower()
                if nonce_err and attempt == 1:
                    log.warning("nonce rejected (%s): re-reading nextNonce and re-signing once", e.code)
                    self._unmark(chunk)
                    self._nonce_dirty = True
                    continue
                if e.code == STANDARD_LIMIT:
                    self.fatal = f"Standard trading limit reached ({e.message[:80]})"
                    log.error("FATAL: %s", self.fatal)
                self._unmark(chunk)
                self._nonce_dirty = True          # cheap insurance: re-read nextNonce after any rejection
                self.errors += 1
                return [OpResult(False, f"rejected:{e.code}:{e.message}"[:160], e.code) for _ in chunk]
            except Exception as e:  # noqa: BLE001 - timeouts, resets, aiohttp ClientErrors, bad bodies
                # outcome unknown: do NOT guess. Keep the orders pending (reconcile resolves them) and
                # re-read the nonce before anything else is signed.
                self._keep_alt(chunk)
                self._nonce_dirty = True
                self.errors += 1
                log.warning("send outcome unknown (%r); nonce marked dirty", e)
                return [OpResult(True, "unknown-outcome") for _ in chunk]
            if resp.get("code") != 200:
                code = resp.get("code")
                self._unmark(chunk)
                self._nonce_dirty = True
                if code == STANDARD_LIMIT:
                    self.fatal = "Standard trading limit reached"
                self.errors += 1
                return [OpResult(False, f"code:{code}:{resp.get('message')}"[:160], code) for _ in chunk]
            self._nonce += len(chunk)
            self.last_quota = resp.get("volume_quota_remaining")
            return [OpResult(True, "accepted") for _ in chunk]
        return [OpResult(False, "nonce-retry-exhausted") for _ in chunk]

    def _keep_alt(self, chunk: list[Approved]) -> None:
        """After an unconfirmed modify the venue holds either the old or the new price: the risk gate
        counts both (orders.LiveOrder.alt) until the WebSocket or reconcile settles it."""
        for a in chunk:
            if isinstance(a.op, Modify):
                o = self.orders.get(a.op.cid)
                if o is not None and hasattr(o, "_prev"):
                    o.alt = o._prev                                   # type: ignore[attr-defined]

    # local order bookkeeping ------------------------------------------------------------------
    def _mark_pending(self, chunk: list[Approved]) -> None:
        now = self.clock()
        for a in chunk:
            op = a.op
            if isinstance(op, Place):
                self.orders[op.cid] = LiveOrder(
                    cid=op.cid, symbol=op.symbol, is_ask=op.is_ask, price=op.price, size=op.size,
                    orig_size=op.size, created=now, modified=now, status="pending",
                    reduce_only=op.reduce_only, tag=op.tag, tif=op.tif)
            elif isinstance(op, Modify):
                o = self.orders.get(op.cid)
                if o:
                    o._prev = (o.price, o.size)                       # type: ignore[attr-defined]
                    o.price, o.size, o.modified = op.price, op.size, now
            elif isinstance(op, Cancel):
                o = self.orders.get(op.cid)
                if o and o.status != "cancelling":
                    o._prev_status = o.status                         # type: ignore[attr-defined]
                    o.status = "cancelling"
                if o:
                    o.cancel_at = now
            elif isinstance(op, CancelAll):
                for o in self.orders.values():
                    if op.symbol is None or o.symbol == op.symbol:
                        if o.status != "cancelling":
                            o._prev_status = o.status                 # type: ignore[attr-defined]
                            o.status = "cancelling"
                        o.cancel_at = now

    def _unmark(self, chunk: list[Approved]) -> None:
        """The API server rejected the batch: nothing executed, restore local state."""
        for a in chunk:
            op = a.op
            if isinstance(op, Place):
                self.orders.pop(op.cid, None)
            elif isinstance(op, Modify):
                o = self.orders.get(op.cid)
                if o and hasattr(o, "_prev"):
                    o.price, o.size = o._prev                          # type: ignore[attr-defined]
            elif isinstance(op, Cancel):
                # never back to `open`: the order stays `cancelling` and stuck_cancels() re-sends the
                # cancel in 4 s (or reconcile drops it if the venue says it is gone)
                o = self.orders.get(op.cid)
                if o and o.status == "cancelling":
                    o.cancel_at = self.clock()
            elif isinstance(op, CancelAll):
                # the native cancel-all failed: fall back to per-order cancels on the very next tick
                for o in self.orders.values():
                    if o.status == "cancelling" and (op.symbol is None or o.symbol == op.symbol):
                        o.cancel_at = 0.0

    # ------------------------------------------------------------------ account data
    async def _budget(self) -> None:
        """One request of budget for a housekeeping read, unless the Rest client already counts its own
        calls against the same limiter (the production wiring): never count a call twice."""
        if getattr(self.rest, "limiter", None) is not self.limiter:
            await self.limiter.acquire(1, max_wait=65.0)

    async def _get_account(self) -> dict | None:
        await self._budget()
        d = await self.rest.get("/api/v1/account", {"by": "index", "value": str(self.creds.account_index)})
        accts = d.get("accounts") or []
        return accts[0] if accts else None

    def _ingest_account(self, acct: dict, force: bool = False) -> None:
        """Take the REST account as the venue's truth. force=True (after a reconnect or a stall) makes REST win
        the position at once instead of after a second disagreeing poll."""
        eq = acct.get("total_asset_value")
        if eq is None:
            eq = acct.get("collateral")
        self.rest_equity = _f(eq, None) if eq is not None else None
        self._rest_at = self.clock()
        self._rest_pos, self._rest_mark = {}, {}
        self._fills_since_poll = []
        for p in acct.get("positions", []) or []:
            sym = self.by_id.get(int(p.get("market_id", -1)))
            if sym is None:
                continue
            sign = int(p.get("sign", 1) or 1)
            units = _f(p.get("position")) * (1 if sign >= 0 else -1)
            self._rest_pos[sym] = units
            m = self._mark(sym)
            if m:
                self._rest_mark[sym] = m
            lp = _f(p.get("liquidation_price"))
            if lp > 0:
                self.liq_price[sym] = lp
            else:
                self.liq_price.pop(sym, None)
            self._adopt_rest_position(sym, units, force)
        for s in self.specs:
            if s not in self._rest_pos:
                self._adopt_rest_position(s, 0.0, force)    # REST lists every market with a position

    def _adopt_rest_position(self, sym: str, units: float, force: bool = False) -> None:
        """The WebSocket is faster than REST, so one disagreement can just be REST lagging a fill; a
        second one in a row (a poll later) means our view is wrong and REST wins."""
        if abs(self.positions.get(sym, 0.0) - units) > self.specs[sym].step * 1.5:
            self._mismatch[sym] = self._mismatch.get(sym, 0) + 1
            log.warning("position mismatch %s: ws %.6f vs rest %.6f (%d)", sym, self.positions.get(sym, 0.0),
                        units, self._mismatch[sym])
            if force or self._mismatch[sym] >= 2 or not self._first_snapshot.is_set():
                self.positions[sym] = units
                self._mismatch[sym] = 0
        else:
            self._mismatch[sym] = 0

    async def _active_orders_rest(self) -> list[dict]:
        tok = self.signer.auth_token(600)
        await self._budget()
        d = await self.rest.get("/api/v1/accountActiveOrders", {"account_index": self.creds.account_index},
                                headers={"Authorization": tok})
        out = []
        for o in d.get("orders") or []:
            out.append(o)
        return out

    async def _clear_orphans(self) -> None:
        """STARTUP SWEEP, the one place that may cancel an order that is not provably ours: start with a clean
        slate on the bot's own markets, cancelling everything resting (by client index, or by order index for a
        hand-placed order). Only called once, before the bot quotes. reconcile() never does this."""
        act = await self._active_orders_rest()
        if not act:
            return
        log.warning("cancelling %d orphan order(s) left by a previous run", len(act))
        ops = []
        for o in act:
            sym = self.by_id.get(int(o.get("market_index", -1)))
            # cancel takes either index; an order placed by hand has no client index
            cid = int(o.get("client_order_index", 0) or 0) or int(o.get("order_index", 0) or 0)
            if sym is None or not cid:
                continue
            lo = LiveOrder(cid=cid, symbol=sym, is_ask=bool(o.get("is_ask")), price=_f(o.get("price")),
                           size=_f(o.get("remaining_base_amount")), orig_size=_f(o.get("initial_base_amount")),
                           created=self.clock(), modified=self.clock(), status="open")
            self.orders[cid] = lo
            ops.append(self._approve(Cancel(sym, cid)))
        for k in range(0, len(ops), 12):
            if not await limiter_free(self.limiter, len(ops[k:k + 12])):
                log.error("no request budget to cancel orphans; the reconcile loop will retry")
                return
            await self._send_chunk(ops[k:k + 12], SubmitReport())

    async def _ensure_leverage(self, acct: dict) -> None:
        """Set per-market leverage to risk.leverage_cap in one batch (a refusal is logged, not fatal:
        an existing position can block a margin change)."""
        want = float(self.cfg["risk"]["leverage_cap"])
        if self.halt_check and self.halt_check():
            log.warning("leverage not set: the bot is halted (%s)", self.halt_check()[0])
            return
        async with self._lock:
            await self._ensure_nonce()
            sigs = []
            for k, (s, sp) in enumerate(self.specs.items()):
                sigs.append(self.signer.update_leverage(market_index=sp.market_id, leverage=want,
                                                        nonce=self._nonce + k))
            if not await limiter_free(self.limiter, len(sigs)):
                log.warning("leverage not set: no request budget")
                return
            try:
                await asyncio.wait_for(self.signer.send(sigs), self.send_timeout_s)
                self._nonce += len(sigs)
                log.info("leverage set to %.1fx on %s", want, list(self.specs))
            except Exception as e:  # noqa: BLE001 - not fatal; re-read the nonce
                self._nonce_dirty = True
                log.warning("leverage update refused or unknown: %s", e)

    async def _poll_loop(self) -> None:
        every = float(self.cfg["limits"]["reconcile_s"])
        while not self._stop:
            await asyncio.sleep(every)
            try:
                await self.reconcile()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("reconcile failed: %r", e)

    async def resync(self) -> None:
        """Re-read account (positions, equity), and active orders over REST, with the venue winning. Used after a
        stall; the WebSocket reconnect path does the same through _resync_until_ok()."""
        self._resync_pending = True
        await self.reconcile(force=True)

    async def reconcile(self, force: bool = False) -> None:
        """REST cross-check: equity, positions, liquidation prices, and orphan / ghost orders. Only orders whose
        client index is in our own range (orders.is_own_cid) are ever cancelled here: an order with client index
        0 (hand-placed) or from someone else's range is none of this bot's business after the startup sweep."""
        acct = await self._get_account()
        if acct:
            self._ingest_account(acct, force=force)
        act = await self._active_orders_rest()
        read_ok = bool(acct)
        on_ex = {int(o.get("client_order_index", 0) or 0) or int(o.get("order_index", 0) or 0): o for o in act}
        now = self.clock()
        for cid, o in on_ex.items():                     # the venue's price/size wins for settled orders
            lo = self.orders.get(cid)
            if lo is not None and lo.status in ("open", "pending") and now - lo.modified > 5:
                lo.price = _f(o.get("price"), lo.price)
                lo.size = _f(o.get("remaining_base_amount"), lo.size)
                lo.alt = None
                lo.status = "open"                       # listed as active: a send whose reply was lost did land
        for cid, lo in list(self.orders.items()):
            if cid not in on_ex and now - lo.modified > 15 and lo.status != "pending":
                log.warning("order %s (%s) not on the exchange any more: dropping it locally", cid, lo.symbol)
                self.orders.pop(cid, None)
            elif cid not in on_ex and lo.status == "pending" and now - lo.created > 30:
                self.orders.pop(cid, None)
        for key, o in on_ex.items():
            if key in self.orders:
                continue
            sym = self.by_id.get(int(o.get("market_index", -1)))
            cid = int(o.get("client_order_index", 0) or 0)
            if sym is None:
                continue
            if not is_own_cid(cid):
                if key not in self._unknown_seen:
                    self._unknown_seen.add(key)
                    log.warning("order %s on %s was not placed by this bot (client index %s): leaving it alone",
                                key, sym, cid)
                continue
            log.warning("orphan order %s on %s: cancelling", cid, sym)
            self.orders[cid] = LiveOrder(cid, sym, bool(o.get("is_ask")), _f(o.get("price")),
                                         _f(o.get("remaining_base_amount")), _f(o.get("initial_base_amount")),
                                         now, now, "open")
            if await limiter_free(self.limiter):
                await self._send_chunk([self._approve(Cancel(sym, cid))], SubmitReport())
        if force and read_ok:                  # only the forced resync path, and only after a real account read
            self._resync_pending = False

    async def _resync_until_ok(self) -> None:
        """After a WebSocket (re)connect: REST re-read (orders, positions, equity) until it lands. The adapter
        stays unhealthy meanwhile, so the engine does not quote on a view the outage may have made wrong."""
        delay = 1.0
        while not self._stop and self._resync_pending:
            try:
                await self.reconcile(force=True)
                if not self._resync_pending:
                    return
                log.warning("resync after reconnect: the venue returned no account; retry in %.0fs", delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15.0)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("resync after reconnect failed (%r); retry in %.0fs", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15.0)

    def on_ws_connected(self) -> None:
        """Called when the account socket (re)connects: mark the view stale and start the REST re-read."""
        self._ws_connected = True
        self._resync_pending = True
        if self._resync_task is None or self._resync_task.done():
            self._resync_task = asyncio.get_running_loop().create_task(self._resync_until_ok(), name="account-resync")

    # ------------------------------------------------------------------ account websocket
    def handle_account_msg(self, msg: dict) -> None:
        t = msg.get("type", "")
        if t in ("subscribed/account_all", "update/account_all"):
            pos = msg.get("positions") or {}
            for mid, p in pos.items():
                sym = self.by_id.get(int(p.get("market_id", mid)))
                if sym is None:
                    continue
                sign = int(p.get("sign", 1) or 1)
                self.positions[sym] = _f(p.get("position")) * (1 if sign >= 0 else -1)
                lp = _f(p.get("liquidation_price"))
                if lp > 0:
                    self.liq_price[sym] = lp
            first = t == "subscribed/account_all"
            for mkt, tr in (msg.get("trades") or {}).items():
                items = tr if isinstance(tr, list) else [tr]
                for t_ in items:
                    # a (re)subscribe snapshot is history, EXCEPT trades newer than the last fill we
                    # processed: those happened while the socket was down and must still count
                    ts = int(t_.get("timestamp", 0) or 0)
                    self._ingest_trade(t_, history=first and ts <= self._last_fill_ms)
            if first:
                self._first_snapshot.set()
        elif t in ("subscribed/account_all_orders", "update/account_all_orders"):
            self._ingest_orders(msg.get("orders") or {}, snapshot=t.startswith("subscribed"))

    def _ingest_trade(self, t: dict, history: bool) -> None:
        tid = int(t.get("trade_id", 0))
        if tid in self._seen_trades:
            return
        self._seen_trades.add(tid)
        if len(self._seen_trades) > 20000:
            self._seen_trades = set(sorted(self._seen_trades)[10000:])
        if history:
            return
        me = self.creds.account_index
        ask, bid = int(t.get("ask_account_id", -1)), int(t.get("bid_account_id", -1))
        if me not in (ask, bid):
            return
        sym = self.by_id.get(int(t.get("market_id", -1)))
        if sym is None:
            return
        sold = (ask == me)
        maker_ask = bool(t.get("is_maker_ask"))
        maker = (sold and maker_ask) or ((not sold) and not maker_ask)
        price, size = _f(t.get("price")), _f(t.get("size"))
        rate = _f(t.get("maker_fee" if maker else "taker_fee")) / 1e6
        cid = int(t.get("ask_client_id" if sold else "bid_client_id", 0) or 0)
        f = Fill(sym, sold, price, size, self.clock(), cid, fee_usd=price * size * rate, maker=maker,
                 mid=self.feed.books[sym].mid)
        self.book.apply(f)
        self._last_fill_ms = max(self._last_fill_ms, int(t.get("timestamp", 0) or 0))
        self._fills_since_poll.append((sym, -size if sold else size, price))
        if self.on_fill:
            self.on_fill(f)

    def _ingest_orders(self, orders: dict, snapshot: bool) -> None:
        if snapshot:
            listed = {int(o.get("client_order_index", 0) or 0)
                      for lst in orders.values() for o in (lst if isinstance(lst, list) else [lst])}
            now = self.clock()
            for cid, lo in list(self.orders.items()):          # the snapshot is the venue's whole truth
                if cid not in listed and lo.status != "pending" and now - lo.modified > 15:
                    self.orders.pop(cid, None)
        for mkt, lst in orders.items():
            for o in lst if isinstance(lst, list) else [lst]:
                sym = self.by_id.get(int(o.get("market_index", mkt)))
                cid = int(o.get("client_order_index", 0) or 0)
                if sym is None or not cid:
                    continue
                st = o.get("status", "")
                if st in DEAD_STATUSES:
                    self.orders.pop(cid, None)
                    continue
                lo = self.orders.get(cid)
                if lo is None:
                    continue
                lo.exch_id = int(o.get("order_index", 0) or 0) or lo.exch_id
                rem = _f(o.get("remaining_base_amount"), lo.size)
                if lo.status != "cancelling":
                    lo.status = "open" if st == "open" else "pending"
                lo.size = rem
                lo.price = _f(o.get("price"), lo.price)
                lo.alt = None                                  # the venue told us where the order is

    async def _ws_loop(self) -> None:
        backoff = 1.0
        while not self._stop:
            try:
                async with websockets.connect(self.env.ws, max_size=None, ping_interval=None, proxy=None) as ws:
                    self.on_ws_connected()
                    backoff = 1.0
                    tok = self.signer.auth_token(7 * 3600)
                    a = self.creds.account_index
                    await ws.send(json.dumps({"type": "subscribe", "channel": f"account_all/{a}"}))
                    await ws.send(json.dumps({"type": "subscribe", "channel": f"account_all_orders/{a}",
                                              "auth": tok}))
                    t_conn, last_ping = time.monotonic(), time.monotonic()
                    last_rx = time.monotonic()
                    while not self._stop:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=20.0)
                        except asyncio.TimeoutError:
                            # an account with no activity is silent: ping, and only give up when even
                            # the pong does not come back
                            if time.monotonic() - last_rx > 60.0:
                                raise ConnectionError("account ws silent for 60 s, pong included")
                            await ws.send(json.dumps({"type": "ping"}))
                            last_ping = time.monotonic()
                            continue
                        last_rx = time.monotonic()
                        msg = json.loads(raw)
                        if msg.get("type") == "ping":
                            await ws.send(json.dumps({"type": "pong"}))
                            continue
                        self.handle_account_msg(msg)
                        if time.monotonic() - last_ping > 30:
                            await ws.send(json.dumps({"type": "ping"}))
                            last_ping = time.monotonic()
                        if time.monotonic() - t_conn > 6.5 * 3600:        # auth token is good for 7 h
                            raise ConnectionError("refreshing auth token")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("account ws down (%r); reconnect in %.0fs", e, backoff)
            finally:
                self._ws_connected = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)


async def limiter_free(limiter: SlidingWindow, n: int = 1) -> bool:
    """Wait (at most ~65 s) for `n` requests of budget for internal housekeeping; False = do not send."""
    return await limiter.acquire(n, max_wait=65.0)
