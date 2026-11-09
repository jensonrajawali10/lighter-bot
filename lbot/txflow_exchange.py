"""TxFlowExchange: the real TxFlow order venue (testnet and live use this same class).

Same port and the same safety properties as LighterExchange (tests/test_txflow_exchange.py):
  * submit() takes only Approved ops, so every order has been through RiskManager.approve(); internal
    cancels (orphans at startup, in reconcile and in the final sweep, stuck cancels) go through the same approver;
  * a real-money env is refused unless mode is live AND live_ok (set only on the gated live path) AND
    `txflow.bot_permission_confirmed` with a `permission_reference` (TxFlow Terms 3.1(l): bots need written
    permission). That is the third check; config.check_live_gate is the first;
  * a create/modify whose approval is older than 2 s, or that meets a halt that started after it was
    approved, is dropped right before signing (cancels always go);
  * the agent key never leaves txflow_signer.AgentSigner and is registered with the log filter.

TxFlow facts this relies on (docs.txflow.com, read 25 Oct 2026):
  * one /exchange status per action, and "success" means accepted by CONSENSUS, not executed: whether an
    order rested, filled, or was rejected (a post-only that would cross) comes only from orderUpdates or
    frontendOpenOrders. So a place stays `pending` until orderUpdates names its oid, and a modify keeps the
    old price counted (LiveOrder.alt) until an update shows the new one;
  * nonces are millisecond timestamps, unique per signer: we send strictly increasing ones;
  * there is no native cancel-all and no order expiry on perps (no dead-man switch): CancelAll is one cancel
    action listing every order (split per order if the venue refuses the batch), the venue is re-read every
    5 s while halted, and stop() sweeps whatever is still resting. A bot that dies leaves its quotes up until
    the supervisor restarts it (startup cancels orphans) or a human cancels them;
  * modify2 needs the venue's oid, keeps queue priority, and takes the new TOTAL size; whether it re-checks
    post-only is not documented, so a modify that would land at the touch is sent as a cancel instead;
  * /exchange allows 10 requests/s per IP (we keep to 8/s); a 429 did not execute and carries Retry-After;
    a timeout or 5xx is an unknown outcome, resolved by reading, never by guessing;
  * fills come from the account's own trades (users = [taker, maker], tid), gaps are refilled from userFills
    by tid; positions and equity from clearinghouseState (WS push + REST every reconcile_s).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import deque
from typing import Callable

import websockets

from .config import SecretFilter, TxFlowCreds
from .envs import Env
from .exchange import Exchange, OpResult, SubmitReport
from .markets import MarketSpec
from .orders import Approved, Cancel, CancelAll, Fill, LiveOrder, Modify, Place
from .positions import PositionBook
from .ratelimit import SlidingWindow
from .txflow_marketdata import TxRest
from .txflow_signer import (AgentSigner, SignError, cancel_action, cancel_by_cloid_action, fmt_decimal,
                            modify_action, order_action, order_body, update_leverage_action)

log = logging.getLogger("lbot.txflow")

DEAD = {"Filled", "Canceled", "PartialCanceled", "Rejected"}
OPEN = {"Open", "PartialFilled"}
# rejections that no retry can fix: halt quoting (reduce-only exits stay possible) and tell the human
FATAL_TEXT = ("is not authorized by any account", "not in whitelist", "please deposit first",
              "no trading account", "blacklisted", "exchange is not allowed", "not authorized for this channel")
CLOID_PREFIX = "lb"
NEAR_TOUCH_BPS = 0.5          # a modify this close to the opposite best goes out as a cancel (post-only safety)


def _f(x, default=0.0) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def cloid_of(cid: int) -> str:
    return f"{CLOID_PREFIX}{cid}"


def cid_of(cloid) -> int | None:
    """Our cloids only, in canonical form ('lb007' is not ours: it would map onto 'lb7')."""
    if isinstance(cloid, str) and cloid.startswith(CLOID_PREFIX):
        s = cloid[len(CLOID_PREFIX):]
        if s.isdigit() and str(int(s)) == s and int(s) > 0:
            return int(s)
    return None


class TxFlowExchange(Exchange):
    name = "txflow"

    def __init__(self, *, env: Env, creds: TxFlowCreds, specs: dict[str, MarketSpec], feed, cfg: dict, mode: str,
                 rest: TxRest | None = None, signer: AgentSigner | None = None,
                 clock: Callable[[], float] = time.time, live_ok: bool = False):
        if env.venue != "txflow":
            raise ValueError(f"{env.name} is not a TxFlow env")
        if mode not in ("testnet", "live"):
            raise ValueError("TxFlowExchange is only for testnet/live runs")
        if env.real_money and not (mode == "live" and live_ok is True):
            raise ValueError(f"{env.name} is a real-money exchange: refused outside the gated live path")
        if mode == "live" and not env.real_money:
            raise ValueError(f"mode live on test exchange {env.name}")
        if mode == "live":
            tx = cfg.get("txflow") or {}
            if tx.get("bot_permission_confirmed") is not True or not str(tx.get("permission_reference", "")).strip():
                raise ValueError("TxFlow live trading needs TxFlow's written bot permission "
                                 "(txflow.bot_permission_confirmed + txflow.permission_reference)")
        if creds.env != env.name:
            raise ValueError(f"credentials are for {creds.env!r}, not {env.name!r}")
        self.env, self.creds, self.specs, self.feed, self.cfg, self.mode = env, creds, specs, feed, cfg, mode
        self.rest, self.signer, self.clock = rest, signer, clock
        self._own_rest = rest is None
        self.by_id = {sp.market_id: s for s, sp in specs.items()}
        self.maker_fee_bps, self.taker_fee_bps = env.maker_fee_bps, env.taker_fee_bps
        self.orders: dict[int, LiveOrder] = {}
        self.by_oid: dict[int, int] = {}              # venue oid -> our cid
        self.book = PositionBook()                    # our own fill accounting (cross-check only)
        self.positions: dict[str, float] = {s: 0.0 for s in specs}
        self.liq_price: dict[str, float] = {}
        self.leverage: dict[str, int] = {}
        self.rest_equity: float | None = None
        self._rest_mark: dict[str, float] = {}
        self._rest_pos: dict[str, float] = {}
        self._rest_at = 0.0                           # when the last USABLE accountValue arrived
        self._mismatch_since: dict[str, float] = {}
        self._last_fill_at: dict[str, float] = {}
        self._miss: dict[int, int] = {}               # consecutive reconciles an order was not listed
        self._fills_since_poll: list[tuple[str, float, float]] = []
        self.fatal: str | None = None
        self.approver: Callable | None = None         # risk.approve: internal cancels go through it too
        self.halt_check: Callable[[], tuple | None] | None = None
        self.max_approval_age_s = 2.0
        self.send_timeout_s = 4.0
        self.confirm_timeout_s = 12.0                 # confirm=executed waits for execution (startup only)
        self.info_lim = SlidingWindow(600)             # /info allows 50/s per IP; we stay far below
        self.ex_lim = SlidingWindow(8, window=1.0)     # /exchange allows 10/s per IP, shared with other clients
        self._retry_after = 1.0
        self._lock = asyncio.Lock()
        self._last_nonce = 0
        self._seen_tids: set[int] = set()
        self._t0_ms = int(clock() * 1000)              # trades before this run are history (venue time at start)
        self._gap_since: float | None = None           # account WS was down from here: refill fills
        self._gap_refills = 0
        self._reconnected_at = 0.0
        self._last_rx_wall = 0.0
        self._warned: set = set()
        self._clock_offset = 0.0                       # local clock minus venue clock, measured at start
        self._reconcile_soon = False                   # a "not found" answer: let a reconcile confirm it now
        self._gap_first_done = False
        self._mismatch_first: dict[str, float] = {}
        self._recent: deque = deque(maxlen=200)       # orders closed lately, so late fills still find their cid
        self._unsettled: dict[str, bool] = {}          # sym -> a send's outcome is unknown until reconcile
        self._place_unknown: dict[str, bool] = {}      # sym -> a PLACE's outcome is unknown: no new opening order
        self._ws_connected = False
        self._ws_up = asyncio.Event()
        self._ws_task: asyncio.Task | None = None
        self._poll_task: asyncio.Task | None = None
        self._stop = False
        self._started = False
        self.errors = 0
        self.agent_address: str | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self, background: bool = True) -> None:
        """Check the agent, the account and the clock, read state, cancel orphans, set leverage, then
        (background=True) start the account WebSocket and the reconcile loop."""
        if self.rest is None:
            self.rest = TxRest(self.env.rest)
            await self.rest.__aenter__()
        SecretFilter.register(self.creds.private_key())
        if self.signer is None:
            self.signer = AgentSigner(self.creds.private_key(), self.env.eip712_name, self.env.chain_id)
        self.agent_address = self.signer.address
        own = await self._info({"type": "agentOwner", "agent": self.signer.address})
        owner = str((own or {}).get("user") or "").lower()
        if not owner:
            raise SignError(f"agent {self.signer.address} is not approved on {self.env.name}: approve it from "
                            "your wallet first (docs/txflow-setup.md)")
        if owner != self.creds.account:
            raise SignError(f"agent {self.signer.address} trades for {owner[:6]}...{owner[-4:]}, not for "
                            "TXFLOW_ACCOUNT_ADDRESS: wrong agent key or wrong account in .env")
        await self._check_eligible()
        st = await self._info({"type": "clearinghouseState", "user": self.creds.account, "accountType": "perp"})
        st = st or {}
        vt = st.get("time")
        if vt:
            skew = abs(self.clock() - float(vt) / 1000.0)
            if skew > 20:
                raise SignError(f"this computer's clock is {skew:.0f} s off TxFlow's: fix the Windows clock first")
            self._t0_ms = int(vt)                     # fills are judged against the venue's clock, not ours
            self._clock_offset = self.clock() - float(vt) / 1000.0   # local minus venue, for gap refills
        if any(str(ap.get("type") or "").lower() == "hedge" for ap in st.get("assetPositions") or []):
            raise SignError("the TxFlow account is in hedge position mode: the bot needs one-way mode")
        self._ingest_state(st, first=True)
        log.info("txflow account %s...%s on %s ok (agent %s...%s), equity %s", self.creds.account[:6],
                 self.creds.account[-4:], self.env.name, self.signer.address[:6], self.signer.address[-4:],
                 self.rest_equity)
        await self._clear_orphans()
        left = await self.sweep(8.0)                  # TxFlow orders never expire: start only on a verified clean book
        if left:
            raise SignError(f"{left} resting order(s) on {self.env.name} could not be cancelled at start: cancel "
                            "them in the TxFlow app, then start the bot")
        await self._ensure_leverage()
        self._started = True
        if not background:
            self._ws_connected = True
            self._ws_up.set()
            return
        self._ws_task = asyncio.create_task(self._ws_loop(), name="txflow-account-ws")
        self._poll_task = asyncio.create_task(self._poll_loop(), name="txflow-account-poll")
        try:
            await asyncio.wait_for(self._ws_up.wait(), 20.0)
        except asyncio.TimeoutError:
            raise SignError("TxFlow account WebSocket did not connect within 20 s") from None

    async def stop(self) -> None:
        self._stop = True
        for t in (self._ws_task, self._poll_task):
            if t:
                t.cancel()
        await asyncio.gather(*(t for t in (self._ws_task, self._poll_task) if t), return_exceptions=True)
        if self._started and self.rest is not None:
            if self.approver is None:
                log.error("txflow final sweep skipped (no risk gate wired): check the TxFlow app for resting orders")
            else:
                try:
                    await asyncio.wait_for(self.sweep(), 20.0)
                except Exception as e:  # noqa: BLE001 - best effort; the next start cancels orphans too
                    log.error("txflow final sweep failed (%r): check the TxFlow app for resting orders", e)
        if self._own_rest and self.rest is not None:
            await self.rest.close()

    async def sweep(self, deadline_s: float = 12.0) -> int:
        """Read the venue and cancel everything still resting on our markets (TxFlow orders never expire),
        re-reading until the venue lists none or the deadline passes. Returns how many are left (0 = clean);
        anything left is logged as an error, because nothing else will remove it."""
        t_end = time.monotonic() + deadline_s
        left = 0
        while True:
            rows = await self._open_orders()
            cids = []
            for r in rows:
                c = self._cid_for_row(r)
                if c is None:
                    c = self._register_venue_order(r)
                if c is not None and c in self.orders:
                    cids.append(c)
            left = len(cids)
            if not cids or time.monotonic() >= t_end:
                break
            log.warning("sweep: cancelling %d order(s) still on TxFlow", len(cids))
            ops = [self._approve(Cancel(self.orders[c].symbol, c)) for c in cids]
            await self._send_group("cancel", ops, SubmitReport(), confirm=True)
            await asyncio.sleep(1.0)
        if left:
            log.error("sweep: %d order(s) still resting on TxFlow after %.0f s: cancel them in the TxFlow app",
                      left, deadline_s)
        return left

    async def _check_eligible(self) -> None:
        """accountStatus is a pre-check, not the authority (/exchange is): a refusal stops us with a
        clear reason (mainnet whitelist, access code, no deposit); an unreachable check only warns."""
        try:
            d = await asyncio.wait_for(self.rest.post("/account-status", {"type": "accountStatus",
                                                                          "user": self.creds.account}), 15.0)
        except Exception as e:  # noqa: BLE001
            log.warning("txflow accountStatus pre-check unavailable (%r); /exchange will decide", e)
            return
        data = (d or {}).get("data") or {}
        if (d or {}).get("success") and data.get("eligible") is False:
            raise SignError(f"TxFlow says this account cannot trade on {self.env.name}: "
                            f"{data.get('reason') or 'not eligible'}")

    # ------------------------------------------------------------------ Exchange port
    def live_orders(self, sym: str | None = None) -> list[LiveOrder]:
        return [o for o in self.orders.values() if sym is None or o.symbol == sym]

    def order(self, cid: int) -> LiveOrder | None:
        return self.orders.get(cid)

    def pos_units(self, sym: str) -> float:
        return self.positions.get(sym, 0.0)

    def equity(self) -> float | None:
        if self.rest_equity is None:
            return None
        adj = 0.0
        for s, p0 in self._rest_pos.items():
            m0, m1 = self._rest_mark.get(s), self.feed.books[s].mid if s in self.feed.books else None
            if m0 and m1 and p0:
                adj += p0 * (m1 - m0)
        for s, q, px in self._fills_since_poll:          # a fill since the read: cash moved at px, mark at mid
            m1 = self.feed.books[s].mid if s in self.feed.books else None
            if m1:
                adj += q * (m1 - px)
        return self.rest_equity + adj

    def liq_distance_pct(self, sym: str) -> float | None:
        lp, m = self.liq_price.get(sym), self.feed.books[sym].mid
        if not lp or lp <= 0 or not m or abs(self.pos_units(sym)) < 1e-12:
            return None
        return abs(m - lp) / m * 100.0

    def healthy(self) -> bool:
        """False (quotes pulled) when the account stream is down, equity is older than 2 minutes, or the
        venue refused the agent/account."""
        resynced = self._gap_since is None or self._gap_first_done      # after a stream drop: REST read first
        return self._ws_connected and self.clock() - self._rest_at < 120 and self.fatal is None and resynced

    async def after_stall(self, gap_s: float) -> None:
        """The whole process was frozen for gap_s (sleep, RAM stall): our resting orders were unwatched and TxFlow
        orders never expire. Cancel EVERY order the venue lists for us now, then re-read positions, equity and open
        orders over REST and refill the fills missed in the gap. Called by the pair bot's stall handler; the market
        maker can call it from its own."""
        now = self.clock()
        since = now - gap_s
        self._gap_since = since if self._gap_since is None else min(self._gap_since, since)
        self._gap_first_done, self._gap_refills = False, 0
        left = await self.sweep(10.0)
        if left:
            log.error("after a %.0f s stall %d order(s) are still resting on TxFlow", gap_s, left)
        await self.reconcile()
        try:
            await self._refill_fills(since)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the periodic reconcile refills again while the gap is open
            log.warning("txflow fill refill after a stall failed: %r", e)

    def unsettled(self, sym: str) -> bool:
        """True while the venue's state for `sym` is not known: a send with an unknown outcome that no
        reconcile has settled yet, or a modify the venue has not confirmed (both prices still counted)."""
        return bool(self._unsettled.get(sym)) or any(o.alt is not None for o in self.orders.values()
                                                     if o.symbol == sym)

    # ------------------------------------------------------------------ requests
    def _next_nonce(self) -> int:
        n = max(int(self.clock() * 1000), self._last_nonce + 1)
        self._last_nonce = n
        return n

    async def _info(self, body: dict):
        if not await self.info_lim.acquire(1, max_wait=10.0):
            raise TxRest.Error("no /info budget")
        return await asyncio.wait_for(self.rest.info(body), 15.0)

    async def _post_action(self, action: dict, *, confirm: bool = False) -> tuple[str, str, int | None]:
        """Sign and send one action. Returns (kind, detail, code); kind is ok | rejected | rate | nonce |
        unknown. Only `ok` and `unknown` may have executed."""
        if not await self.ex_lim.acquire(1, max_wait=3.0):
            self._retry_after = 1.0
            return "rate", "local /exchange budget busy", None
        body = self.signer.envelope(action, self._next_nonce())
        body["signatureChainId"] = None
        if confirm:
            body["confirm"] = "executed"
        try:
            status, d = await asyncio.wait_for(self.rest.post("/exchange", body, raw=True),
                                               self.confirm_timeout_s if confirm else self.send_timeout_s)
        except TxRest.RateLimited as e:
            self._retry_after = float(getattr(e, "retry_after", 1.0) or 1.0)
            return "rate", "429", 429
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - timeout, reset, bad body: the action may have gone through
            return "unknown", f"{type(e).__name__}", None
        if not isinstance(d, dict) or status >= 500 or status == 202 or d.get("status") == "pending":
            return "unknown", f"http {status}", None
        if d.get("status") == "ok":
            sts = ((d.get("data") or {}).get("data") or {}).get("statuses") or ["success"]
            s0 = sts[0]
            if isinstance(s0, dict) and "error" in s0:            # only with confirm=executed
                return "rejected", str(s0["error"])[:160], d.get("code")
            return "ok", "accepted", 0
        msg = str(d.get("message") or d.get("response") or "")
        code = d.get("code")
        low = msg.lower()
        if "rate limit" in low:
            self._retry_after = 1.0
            return "rate", msg[:120], code
        if "nonce" in low:
            return "nonce", msg[:120], code
        if any(t in low for t in FATAL_TEXT):
            self.fatal = f"TxFlow refused the agent/account: {msg[:100]}"
            log.error("FATAL: %s", self.fatal)
        return "rejected", msg[:160], code

    # ------------------------------------------------------------------ submit
    def stuck_cancels(self, now: float, after_s: float = 4.0) -> list[Approved]:
        """Per-order cancels for orders still alive after a cancel; 4 s, then doubling up to 60 s per order.
        Pure: the timer and the try count only move when a cancel is actually sent (_mark_pending), so a
        tick that cannot send (budget, back-off) does not use up the back-off."""
        out: list[Approved] = []
        for o in self.orders.values():
            if o.status != "cancelling" or o.cancel_at is None:
                continue
            tries = getattr(o, "_cancel_tries", 0)
            wait = after_s if o.cancel_at == 0.0 else min(60.0, after_s * (2 ** tries))
            if now - o.cancel_at > wait:
                out.append(self._approve(Cancel(o.symbol, o.cid)))
        return out

    def _approve(self, op):
        if self.approver is None:
            raise RuntimeError("TxFlowExchange.approver (risk.approve) is not wired")
        return self.approver(op)

    def _near_touch(self, lo: LiveOrder, price: float) -> bool:
        bk = self.feed.books.get(lo.symbol)
        if bk is None:
            return True
        m = NEAR_TOUCH_BPS / 1e4
        if lo.is_ask:
            bb = bk.best_bid
            return bb is None or price <= bb * (1 + m)
        ba = bk.best_ask
        return ba is None or price >= ba * (1 - m)

    async def submit(self, ops: list[Approved]) -> SubmitReport:
        """Consecutive ops of one kind share one action (orders: one `order`, cancels: one cancel action);
        every modify is its own modify2. Actions go out in the order given."""
        self.require_approved(ops)
        rep = SubmitReport(requests_used=0)
        results: dict[int, OpResult] = {}
        groups: list[tuple[str, list[tuple[int, Approved]]]] = []
        for i, a in enumerate(ops):
            op = a.op
            if isinstance(op, CancelAll):
                if not any(op.symbol is None or o.symbol == op.symbol for o in self.orders.values()):
                    results[i] = OpResult(True, "nothing-to-cancel")
                    continue
                kind = "cancel"
            elif isinstance(op, (Modify, Cancel)) and op.cid not in self.orders:
                results[i] = OpResult(False, "unknown-order")           # already gone: harmless
                continue
            elif isinstance(op, Modify):
                lo = self.orders[op.cid]
                if lo.exch_id is None:
                    results[i] = OpResult(False, "no-order-id-yet")      # orderUpdates has not named it
                    continue
                if self._near_touch(lo, op.price) or lo.alt is not None:
                    # modify2 may not re-check post-only: never amend into the touch, take the quote down.
                    # Likewise while an earlier modify is unconfirmed: a chain would leave a version the gate
                    # no longer counts, and a cancel removes every version
                    a, kind = self._approve(Cancel(op.symbol, op.cid)), "cancel"
                else:
                    kind = "modify"
            elif isinstance(op, Cancel):
                kind = "cancel"
            elif isinstance(op, Place):
                if op.cid in self.orders:
                    # the same client id again (a retry after a timeout or a 5xx): never a second request. The first
                    # one may be resting; the reconcile that settles it either confirms it or drops it
                    results[i] = OpResult(False, "duplicate-cid")
                    continue
                if self._place_unknown.get(op.symbol) and not op.reduce_only:
                    # an earlier PLACE on this market has an unknown outcome and may be resting: a NEW order now could
                    # double the exposure. Reduce-only orders (unwinds, flattens) still go
                    results[i] = OpResult(False, "unsettled")
                    continue
                kind = "place"
            else:
                raise TypeError(f"unexpected op {op!r}")
            if kind != "modify" and groups and groups[-1][0] == kind and len(groups[-1][1]) < 50:
                groups[-1][1].append((i, a))
            else:
                groups.append((kind, [(i, a)]))
        for g, (kind, items) in enumerate(groups):
            res = await self._send_group(kind, [a for _, a in items], rep)
            for (i, _), r in zip(items, res):
                results[i] = r
            if rep.rate_limited or self.fatal:
                for _, later in groups[g + 1:]:
                    for i, _ in later:
                        results[i] = OpResult(False, "skipped-after-error")
                break
        rep.results = [results[i] for i in range(len(ops))]
        return rep

    def _precheck(self, a: Approved) -> str | None:
        op = a.op
        if not isinstance(op, (Place, Modify)):
            return None
        if a.t is not None and self.clock() - a.t > self.max_approval_age_s:
            return "stale-approval"
        h = self.halt_check() if self.halt_check else None
        if h is not None and not (isinstance(op, Place) and op.reduce_only and h[1]):
            return "halted-before-send"
        return None

    async def _send_group(self, kind: str, chunk: list[Approved], rep: SubmitReport, *,
                          confirm: bool = False) -> list[OpResult]:
        async with self._lock:
            results: list[OpResult | None] = [None] * len(chunk)
            for i, a in enumerate(chunk):
                why = self._precheck(a)
                if why:
                    results[i] = OpResult(False, why)
            send = [a for a, r in zip(chunk, results) if r is None]
            if not send:
                return results                                         # type: ignore[return-value]
            res = await self._send_locked(kind, send, rep, confirm)
            it = iter(res)
            return [r if r is not None else next(it) for r in results]

    def _cancel_targets(self, chunk: list[Approved]) -> tuple[dict, dict]:
        """({(asset, oid): op idx}, {(asset, cloid): op idx}): cancel by the venue's oid when we know it,
        by our cloid while the order is still unconfirmed."""
        by_oid: dict[tuple[int, int], set[int]] = {}
        by_cloid: dict[tuple[int, str], set[int]] = {}
        for i, a in enumerate(chunk):
            op = a.op
            targets = ([o for o in self.orders.values() if op.symbol is None or o.symbol == op.symbol]
                       if isinstance(op, CancelAll) else [self.orders[op.cid]] if op.cid in self.orders else [])
            for o in targets:
                asset = self.specs[o.symbol].market_id
                if o.exch_id is not None:
                    by_oid.setdefault((asset, o.exch_id), set()).add(i)
                elif o.cid > 0:
                    by_cloid.setdefault((asset, cloid_of(o.cid)), set()).add(i)
        return by_oid, by_cloid

    def _build(self, kind: str, chunk: list[Approved]) -> list[tuple[dict, list[int]]]:
        """[(action, indices of the ops it carries)]."""
        if kind == "place":
            bodies = []
            for a in chunk:
                op = a.op
                sp = self.specs[op.symbol]
                bodies.append(order_body(sp.market_id, not op.is_ask, fmt_decimal(op.price, sp.price_dec),
                                         fmt_decimal(op.size, sp.size_dec), op.reduce_only,
                                         "Alo" if op.tif == "post_only" else "Ioc", cloid_of(op.cid)))
            return [(order_action(bodies), list(range(len(chunk))))]
        if kind == "modify":
            # modify2 takes the new TOTAL size and keeps what already filled; Modify.size is the size we
            # want resting, so total = filled so far + wanted remainder. `filled` comes from our own record
            # of the total we last sent (orig_size) minus the venue's remainder, corrected by the venue's
            # filledAmount on every reconcile: it does not depend on what origSz means after a modify2
            op = chunk[0].op
            lo = self.orders[op.cid]
            sp = self.specs[lo.symbol]
            filled = max(0.0, lo.orig_size - lo.size)
            return [(modify_action(lo.exch_id, fmt_decimal(op.price, sp.price_dec),
                                   fmt_decimal(filled + op.size, sp.size_dec)), [0])]
        by_oid, by_cloid = self._cancel_targets(chunk)
        out = []
        if by_oid:
            out.append((cancel_action(list(by_oid)), sorted(set().union(*by_oid.values()))))
        if by_cloid:
            out.append((cancel_by_cloid_action(list(by_cloid)), sorted(set().union(*by_cloid.values()))))
        return out

    async def _post_with_retries(self, action: dict, kind: str, confirm: bool) -> tuple[str, str, int | None]:
        """One action: a nonce rejection is re-signed once; a cancel that meets a 429 waits Retry-After
        (at most 2 s) and tries again, up to 3 times, because a kill must not wait for the engine's back-off."""
        nonce_retry, rate_retry = True, 3 if kind == "cancel" else 0
        while True:
            try:
                res, detail, code = await self._post_action(action, confirm=confirm)
            except SignError as e:
                return "rejected", f"sign-error:{e}"[:120], None
            if res == "nonce" and nonce_retry:
                nonce_retry = False
                log.warning("txflow nonce rejected (%s): re-signing once with a fresh nonce", detail)
                continue
            if res == "rate" and rate_retry > 0:
                rate_retry -= 1
                await asyncio.sleep(min(2.0, max(0.2, self._retry_after)))
                continue
            return res, detail, code

    async def _send_locked(self, kind: str, chunk: list[Approved], rep: SubmitReport,
                           confirm: bool) -> list[OpResult]:
        try:
            actions = self._build(kind, chunk)
        except Exception as e:  # noqa: BLE001 - a bad price/size or missing oid: nothing was sent
            self.errors += 1
            return [OpResult(False, f"build-error:{type(e).__name__}") for _ in chunk]
        if not actions:
            return [OpResult(True, "nothing-to-cancel") for _ in chunk]
        self._mark_pending(chunk)
        out: list[OpResult | None] = [None] * len(chunk)
        for action, idx in actions:
            rep.requests_used += 1
            res, detail, code = await self._post_with_retries(action, kind, confirm)
            entries = action.get("cancels") or []
            if kind == "cancel" and res == "rejected" and len(entries) > 1:
                # the venue may refuse a whole batch for one bad entry (an order that is already gone):
                # fall back to one cancel per order so the others still go
                res, detail, code = await self._cancel_one_by_one(action, rep, confirm)
            part = [chunk[i] for i in idx]
            if res == "ok":
                r = OpResult(True, "accepted")     # a modify's old price stays counted (alt) until confirmed
            elif res == "unknown":
                for a in part:
                    syms = list(self.specs) if isinstance(a.op, CancelAll) and a.op.symbol is None else [a.op.symbol]
                    self._unsettled.update({s: True for s in syms})
                self.errors += 1
                self._reconcile_soon = True               # settle it now, not at the next 60 s reconcile
                if kind == "place":
                    self._place_unknown.update({a.op.symbol: True for a in part})
                log.warning("txflow %s outcome unknown (%s): reconcile will settle it", kind, detail)
                r = OpResult(True, "unknown-outcome")
            elif res == "rate":
                rep.rate_limited = True
                rep.retry_after = self._retry_after
                self._unmark(part, rate=True)
                r = OpResult(False, "rate-limited", code)
            else:
                self._unmark(part)
                self.errors += 1
                if "not found" in detail.lower():
                    # the venue says the order is gone (a lost Filled/Canceled update): count a miss now and
                    # let a reconcile confirm it soon, rather than keep re-sending to a ghost
                    for a in part:
                        for cid in ([a.op.cid] if isinstance(a.op, (Modify, Cancel)) else []):
                            self._miss[cid] = self._miss.get(cid, 0) + 1
                    self._reconcile_soon = True
                r = OpResult(False, f"rejected:{code}:{detail}"[:160], code)
            for i in idx:
                if out[i] is None or out[i].ok:                 # a failure in any action wins
                    out[i] = r
            if rep.rate_limited:
                break
        return [r if r is not None else OpResult(False, "skipped-after-error") for r in out]

    async def _cancel_one_by_one(self, action: dict, rep: SubmitReport, confirm: bool) -> tuple[str, str, int | None]:
        worst = ("ok", "accepted", 0)
        for e in action["cancels"]:
            single = {"type": action["type"], "cancels": [e]}
            rep.requests_used += 1
            res, detail, code = await self._post_with_retries(single, "cancel", confirm)
            if res != "ok" and worst[0] in ("ok", "unknown"):
                worst = (res, detail, code)
        return worst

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
                    filled = max(0.0, o.orig_size - o.size)
                    o._prev = (o.price, o.size)                       # type: ignore[attr-defined]
                    o._prev_orig = o.orig_size                        # type: ignore[attr-defined]
                    # set BEFORE the send: until an orderUpdate shows the new price (which may arrive before
                    # our HTTP answer) the venue holds the old or the new version; the gate counts both
                    o.alt = (o.price, o.size)
                    o.price, o.size, o.modified = op.price, op.size, now
                    o.orig_size = filled + op.size
            elif isinstance(op, (Cancel, CancelAll)):
                for o in self.orders.values():
                    if (isinstance(op, Cancel) and o.cid == op.cid) or \
                            (isinstance(op, CancelAll) and (op.symbol is None or o.symbol == op.symbol)):
                        o._prev_tries = getattr(o, "_cancel_tries", 0)   # type: ignore[attr-defined]
                        if o.status != "cancelling":
                            o._prev_status = o.status                 # type: ignore[attr-defined]
                            o.status = "cancelling"
                            o._cancel_tries = 0                       # type: ignore[attr-defined]
                        else:
                            o._cancel_tries = getattr(o, "_cancel_tries", 0) + 1   # type: ignore[attr-defined]
                        o.cancel_at = now

    def _unmark(self, chunk: list[Approved], rate: bool = False) -> None:
        """The venue refused the action: nothing executed, restore local state. A rate-limited cancel does
        not count as a try (the back-off is for a venue that ignores cancels, not for a busy one)."""
        for a in chunk:
            op = a.op
            if isinstance(op, Place):
                self.orders.pop(op.cid, None)
            elif isinstance(op, Modify):
                o = self.orders.get(op.cid)
                if o and hasattr(o, "_prev"):
                    o.price, o.size = o._prev                          # type: ignore[attr-defined]
                    o.orig_size = getattr(o, "_prev_orig", o.orig_size)
                    o.alt = None
            elif isinstance(op, Cancel):
                # never back to `open`: stuck_cancels() re-sends in 4 s, or reconcile drops a gone order
                o = self.orders.get(op.cid)
                if o and o.status == "cancelling":
                    o.cancel_at = self.clock()
                    if rate:
                        o._cancel_tries = getattr(o, "_prev_tries", 0)   # type: ignore[attr-defined]
            elif isinstance(op, CancelAll):
                for o in self.orders.values():                        # per-order cancels on the next tick
                    if o.status == "cancelling" and (op.symbol is None or o.symbol == op.symbol):
                        o.cancel_at = 0.0
                        if rate:
                            o._cancel_tries = getattr(o, "_prev_tries", 0)   # type: ignore[attr-defined]

    # ------------------------------------------------------------------ account state
    def _sym_of(self, *vals) -> str | None:
        """Instrument id (int or numeric string) first, then a display name ('BTC-USDC', 'BTC')."""
        for v in vals:
            if v is None or v == "":
                continue
            try:
                return self.by_id.get(int(v))
            except (TypeError, ValueError):
                pass
            base = str(v).upper().split("-")[0].split("/")[0]
            if base in self.specs:
                return base
        return None

    def _warn_once(self, key, msg: str, *args) -> None:
        if key not in self._warned:
            self._warned.add(key)
            log.warning(msg, *args)

    def _ingest_state(self, st: dict, first: bool = False) -> None:
        """clearinghouseState (REST or WS push): equity, positions, liquidation prices, leverage. Equity and
        its mark baseline only move on a usable accountValue; healthy() goes False when it gets old."""
        raw = (st.get("marginSummary") or {}).get("accountValue")
        eq = _f(raw, None) if raw not in (None, "") else None
        fresh = eq is not None
        if fresh:
            self.rest_equity = eq
            self._rest_at = self.clock()
            self._rest_pos, self._rest_mark = {}, {}
            self._fills_since_poll = []
        else:
            self._warn_once(("noeq", str(raw)[:20]), "txflow clearinghouseState without a usable accountValue "
                            "(%r): equity not refreshed", raw)
        seen = set()
        for ap in st.get("assetPositions") or []:
            p = ap.get("position") or {}
            sym = self._sym_of(p.get("asset"), p.get("coin"))
            if sym is None:
                continue
            seen.add(sym)
            units = _f(p.get("szi"))
            if fresh:
                self._rest_pos[sym] = units
                m = self.feed.books[sym].mid
                if m:
                    self._rest_mark[sym] = m
            lp = _f(p.get("liquidationPx"))
            if lp > 0:
                self.liq_price[sym] = lp
            else:
                self.liq_price.pop(sym, None)
            lev = (p.get("leverage") or {}).get("value")
            if lev:
                self.leverage[sym] = int(_f(lev))
            self._adopt_position(sym, units, first)
        for s in self.specs:
            if s not in seen:
                self.liq_price.pop(s, None)
                self._adopt_position(s, 0.0, first)          # closed positions are not listed

    def _adopt_position(self, sym: str, units: float, first: bool) -> None:
        """Our fills are applied as they stream in, so a read can predate or postdate a fill we have. The
        venue wins once a disagreement has lasted 3 s with no fill of that market in between, and in any case
        once every read for 60 s has disagreed (steady fills must not keep a wrong position forever)."""
        now = self.clock()
        if abs(self.positions.get(sym, 0.0) - units) <= self.specs[sym].step * 0.5:
            self._mismatch_since.pop(sym, None)
            self._mismatch_first.pop(sym, None)
            return
        if first:
            self.positions[sym] = units
            self._mismatch_since.pop(sym, None)
            self._mismatch_first.pop(sym, None)
            return
        first_seen = self._mismatch_first.setdefault(sym, now)
        since = self._mismatch_since.get(sym)
        if (since is None or self._last_fill_at.get(sym, -1.0) >= since) and now - first_seen < 60.0:
            self._mismatch_since[sym] = now
            return
        if now - (since if since is not None else now) >= 3.0 or now - first_seen >= 60.0:
            log.warning("position mismatch %s for %.1f s: ours %.6f, venue %.6f: adopting the venue's", sym,
                        now - first_seen, self.positions.get(sym, 0.0), units)
            self.positions[sym] = units
            self._mismatch_since.pop(sym, None)
            self._mismatch_first.pop(sym, None)

    async def _open_orders(self) -> list[dict]:
        rows: list[dict] = []
        for page in range(5):
            d = await self._info({"type": "frontendOpenOrders", "user": self.creds.account, "limit": 200,
                                  "offset": page * 200})
            if not isinstance(d, list):
                raise TxRest.Error(f"frontendOpenOrders answered {type(d).__name__}, not a list")
            rows += [o for o in d if isinstance(o, dict)]
            if len(d) < 200:
                break
        return rows

    def _cid_for_row(self, row: dict) -> int | None:
        try:
            oid = int(row.get("oid", 0) or 0)
        except (TypeError, ValueError):
            return None
        c = self.by_oid.get(oid)
        if c is None:
            c = cid_of(row.get("cloid"))
        return c if c is not None and c in self.orders else None

    def _register_venue_order(self, row: dict) -> int | None:
        """Track an order we did not place in this run (a previous run's, or one placed by hand) so it can be
        cancelled through the gate: our own cloid keeps its cid, anything else gets cid = -oid."""
        sym = self._sym_of(row.get("asset"), row.get("coin"))
        try:
            oid = int(row.get("oid", 0) or 0)
        except (TypeError, ValueError):
            return None
        if sym is None or not oid:
            return None                      # other markets are not ours to touch
        if row.get("isTrigger") or row.get("isPositionTpsl"):
            self._warn_once(("trig", oid), "TxFlow trigger/TP-SL order %s on %s is not managed by the bot: "
                            "cancel it in the TxFlow app", oid, sym)
            return None
        cid = cid_of(row.get("cloid")) or -oid
        now = self.clock()
        sz = _f(row.get("sz"))
        filled = _f(row.get("filledAmount"), None)
        self.orders[cid] = LiveOrder(cid=cid, symbol=sym, is_ask=(row.get("side") == "A"),
                                     price=_f(row.get("limitPx")), size=sz,
                                     orig_size=(filled + sz) if filled is not None else _f(row.get("origSz"), sz),
                                     created=now, modified=now, status="open", exch_id=oid,
                                     reduce_only=bool(row.get("reduceOnly")), tag="orphan")   # never quoted on
        self.by_oid[oid] = cid
        return cid

    async def _clear_orphans(self) -> None:
        """Start with a clean slate: cancel anything resting on our markets from a previous run (or by
        hand), and wait for execution so the leverage update that follows is not refused."""
        rows = await self._open_orders()
        cids = [c for c in (self._register_venue_order(r) for r in rows) if c is not None]
        if not cids:
            return
        log.warning("cancelling %d orphan order(s) on %s left by a previous run or placed by hand",
                    len(cids), sorted({self.orders[c].symbol for c in cids}))
        ops = [self._approve(Cancel(self.orders[c].symbol, c)) for c in cids]
        res = await self._send_group("cancel", ops, SubmitReport(), confirm=True)
        for c, r in zip(cids, res):
            if r.ok and r.detail == "accepted":       # confirm=executed: the cancel has run, not just queued
                self._drop(c)

    async def _ensure_leverage(self) -> None:
        """Venue leverage = floor(risk.leverage_cap), cross margin: the exchange enforces the same ceiling
        as our gate. A refusal (open orders, a position above the tier) is logged, not fatal."""
        want = max(1, int(math.floor(float(self.cfg["risk"]["leverage_cap"]))))
        if self.halt_check and self.halt_check():
            log.warning("leverage not set: the bot is halted (%s)", self.halt_check()[0])
            return
        for sym, sp in self.specs.items():
            if self.leverage.get(sym) == want:
                continue
            async with self._lock:
                res, detail, _ = await self._post_action(update_leverage_action(sp.market_id, want, "cross"),
                                                         confirm=True)
            if res == "ok":
                self.leverage[sym] = want
                log.info("txflow leverage %s set to %dx cross", sym, want)
            else:
                log.warning("txflow leverage %s not set (%s: %s)", sym, res, detail)

    async def _poll_loop(self) -> None:
        """Reconcile every reconcile_s; every 5 s while halted (TxFlow orders never expire, so a halt
        re-reads the venue); within 10 s when an order stays unconfirmed; and after an account-stream gap."""
        every = float(self.cfg["limits"]["reconcile_s"])
        last = self.clock()
        while not self._stop:
            await asyncio.sleep(1.0)
            now = self.clock()
            gap = self._gap_since is not None and self._ws_connected
            due = (now - last >= every
                   or self._reconcile_soon
                   or (self.halt_check is not None and bool(self.halt_check()) and now - last >= 5.0)
                   or (gap and (not self._gap_first_done or now - last >= 15.0))
                   or (now - last >= 10.0 and any(o.status == "pending" and now - o.created > 8.0
                                                  for o in self.orders.values())))
            if not due:
                continue
            last = now
            self._reconcile_soon = False
            try:
                await self.reconcile()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("txflow reconcile failed: %r", e)

    async def reconcile(self) -> None:
        """REST cross-check: equity and positions, ghost/orphan orders, and fills missed while the account
        WebSocket was down."""
        settling = {s for s, v in self._unsettled.items() if v}       # unknown before these reads started
        settling_place = set(self._place_unknown)
        st = await self._info({"type": "clearinghouseState", "user": self.creds.account, "accountType": "perp"})
        if st:
            self._ingest_state(st)
        rows = await self._open_orders()
        now = self.clock()
        seen: set[int] = set()
        orphans: list[int] = []
        for row in rows:
            if row.get("isTrigger") or row.get("isPositionTpsl"):
                self._register_venue_order(row)               # warns once; never managed
                continue
            cid = self._cid_for_row(row)
            if cid is None:
                c = self._register_venue_order(row)
                if c is not None:
                    orphans.append(c)
                continue
            lo = self.orders[cid]
            seen.add(cid)
            oid = int(row.get("oid", 0) or 0)
            lo.exch_id = oid
            self.by_oid[oid] = cid
            if lo.status in ("open", "pending") and now - lo.modified > 5:
                lo.price = _f(row.get("limitPx"), lo.price)
                lo.size = _f(row.get("sz"), lo.size)
                filled = _f(row.get("filledAmount"), None)
                if filled is not None:
                    lo.orig_size = filled + lo.size
                lo.alt = None
                lo.status = "open"
        for cid, lo in list(self.orders.items()):
            if cid in seen or cid in orphans:
                self._miss.pop(cid, None)
                continue
            self._miss[cid] = self._miss.get(cid, 0) + 1
            if self._miss[cid] < 2:
                continue                                      # one empty or short answer is not proof
            if lo.status != "pending" and now - lo.modified > 15:
                log.warning("order %s (%s) not on TxFlow any more: dropping it locally", cid, lo.symbol)
                self._drop(cid)
            elif lo.status == "pending" and now - lo.created > 30:
                self._drop(cid)
        for s in settling:
            self._unsettled.pop(s, None)                  # the venue's books and positions were read after it
        for s in settling_place:
            self._place_unknown.pop(s, None)
        if orphans:
            log.warning("orphan order(s) %s on TxFlow: cancelling", orphans)
            ops = [self._approve(Cancel(self.orders[c].symbol, c)) for c in orphans]
            await self._send_group("cancel", ops, SubmitReport())
        if self._gap_since is not None and self._ws_connected:
            since = self._gap_since
            self._gap_first_done = True
            await self._refill_fills(since)
            if self.clock() - self._reconnected_at >= 15.0:
                self._gap_refills += 1                        # userFills can lag: two late refills close it
            if self._gap_refills >= 2 and self._gap_since == since:
                self._gap_since = None

    async def _refill_fills(self, since: float) -> None:
        start = max(self._t0_ms, int((since - self._clock_offset - 10.0) * 1000))   # in venue time
        rows: list[dict] = []
        for page in range(10):
            d = await self._info({"type": "userFills", "user": self.creds.account, "accountType": ["perp"],
                                  "startTimeMs": start, "limit": 2000, "offset": page * 2000})
            part = (d or {}).get("data") if isinstance(d, dict) else d
            rows += [r for r in (part or []) if isinstance(r, dict)]
            if not (isinstance(d, dict) and d.get("hasMore")):
                break
        n = 0
        for r in sorted(rows, key=lambda r: int(r.get("time", 0) or 0)):
            n += self._ingest_fill_row(r)
        if n:
            log.warning("recovered %d fill(s) missed while the account WebSocket was down", n)

    def _drop(self, cid: int) -> None:
        lo = self.orders.pop(cid, None)
        self._miss.pop(cid, None)
        if lo is not None:
            self._recent.append((self.clock(), lo))
            if lo.exch_id is not None:
                self.by_oid.pop(lo.exch_id, None)

    def _cid_for_fill(self, sym: str, sold: bool, price: float, maker: bool, oid=None) -> int:
        """Our client order id for a fill. TxFlow's trade stream names no order, so: by oid when the venue
        gives one (userFills), else the one order of ours on that side that the trade price fits: a resting
        quote at that price (either version while a modify is unconfirmed) or an IOC whose limit it is inside.
        Orders closed in the last 60 s count too (the Filled update can beat the trade). 0 = no match."""
        try:
            oid = int(oid) if oid not in (None, "") else None
        except (TypeError, ValueError):
            oid = None
        now = self.clock()
        cands = list(self.orders.values()) + [lo for t, lo in reversed(self._recent) if now - t <= 60.0]
        if oid:
            for lo in cands:
                if lo.exch_id == oid:
                    return lo.cid if lo.cid > 0 else 0
        half = self.specs[sym].tick / 2
        for lo in cands:
            if lo.symbol != sym or lo.is_ask != sold or lo.cid <= 0:
                continue
            if lo.tif == "ioc":
                if not maker and ((sold and price >= lo.price - half) or (not sold and price <= lo.price + half)):
                    return lo.cid
            elif maker and (abs(lo.price - price) <= half or (lo.alt and abs(lo.alt[0] - price) <= half)):
                return lo.cid
        return 0

    # ------------------------------------------------------------------ account websocket
    def handle_account_msg(self, msg: dict) -> None:
        ch, data = msg.get("channel"), msg.get("data")
        try:
            if ch == "orderUpdates":
                for u in data if isinstance(data, list) else [data]:
                    if isinstance(u, dict):
                        self._ingest_order_update(u)
            elif ch == "clearinghouseState" and isinstance(data, dict):
                if str(data.get("user") or self.creds.account).lower() == self.creds.account:
                    self._ingest_state(data)
            elif ch == "trades":
                for t in data if isinstance(data, list) else [data]:
                    if isinstance(t, dict):
                        self._ingest_ws_trade(t)
        except Exception:  # noqa: BLE001 - one malformed push must not kill the account stream
            log.exception("txflow account message %s could not be applied", ch)

    def _ingest_order_update(self, u: dict) -> None:
        o = u.get("order") or {}
        st = u.get("status", "")
        try:
            oid = int(o.get("oid", 0) or 0)
        except (TypeError, ValueError):
            return
        cid = self.by_oid.get(oid) if oid else None
        if cid is None:
            cid = cid_of(o.get("cloid"))
        lo = self.orders.get(cid) if cid is not None else None
        if lo is None:
            return                              # not ours, or already gone: reconcile handles orphans
        if st in DEAD:
            if st == "Rejected":
                log.info("txflow order %s (%s) rejected by the matcher", cid, lo.symbol)
            self._drop(cid)
            return
        if oid:
            lo.exch_id = oid
            self.by_oid[oid] = cid
        if lo.status != "cancelling":
            lo.status = "open" if st in OPEN else "pending"
        px = _f(o.get("limitPx"), None)
        if lo.alt is not None and px is not None and abs(px - lo.price) > self.specs[lo.symbol].tick / 2:
            return                              # an update from before our modify ran: keep counting both
        lo.size = _f(o.get("sz"), lo.size)      # remainder; origSz is not used (its meaning after modify2
        if px is not None:                      # is undocumented), see _build
            lo.price = px
        lo.alt = None                           # the venue shows the price we asked for

    def _ingest_ws_trade(self, t: dict) -> None:
        users = [str(x).lower() for x in (t.get("users") or [])] + ["", ""]
        taker, maker = users[0], users[1]
        me = self.creds.account
        if me not in (taker, maker):
            return
        if taker == maker:
            log.error("self-trade reported on TxFlow (tid %s): the venue's STP should prevent this", t.get("tid"))
        is_maker = maker == me
        taker_buy = t.get("side") == "B"
        sold = taker_buy if is_maker else not taker_buy
        fee = t.get("makerFee" if is_maker else "takerFee")
        self._fill(t.get("tid"), self._sym_of(t.get("instrumentId"), t.get("coin")), sold, t.get("px"),
                   t.get("sz"), t.get("time"), fee, is_maker)

    def _ingest_fill_row(self, r: dict) -> int:
        maker = r.get("tradeSide") == "Maker" if r.get("tradeSide") else None
        return self._fill(r.get("tid"), self._sym_of(r.get("instrumentId"), r.get("coin")), r.get("side") == "A",
                          r.get("px"), r.get("sz"), r.get("time"), r.get("fee"), maker, oid=r.get("oid"))

    def _fill(self, tid, sym: str | None, sold: bool, px, sz, ts_ms, fee, maker: bool | None, oid=None) -> int:
        try:
            tid = int(tid)
        except (TypeError, ValueError):
            return 0
        if sym is None:
            self._warn_once(("nosym", tid), "txflow fill %s for an unknown market ignored", tid)
            return 0
        if tid in self._seen_tids:
            return 0
        self._seen_tids.add(tid)
        if len(self._seen_tids) > 20000:
            self._seen_tids = set(sorted(self._seen_tids)[10000:])
        if int(_f(ts_ms, 0)) < self._t0_ms:
            return 0                                      # history from before this run
        price, size = _f(px), _f(sz)
        if price <= 0 or size <= 0:
            return 0
        if maker is None:
            maker = True
        fee_usd = _f(fee, None) if fee not in (None, "") else None
        if fee_usd is None:
            fee_usd = price * size * (self.maker_fee_bps if maker else self.taker_fee_bps) / 1e4
        f = Fill(sym, sold, price, size, self.clock(), self._cid_for_fill(sym, sold, price, maker, oid),
                 fee_usd=fee_usd, maker=maker, mid=self.feed.books[sym].mid)
        self.book.apply(f)
        self.positions[sym] = self.positions.get(sym, 0.0) + (-size if sold else size)
        self._last_fill_at[sym] = self.clock()
        self._fills_since_poll.append((sym, -size if sold else size, price))
        if self.on_fill:
            self.on_fill(f)
        return 1

    def subscriptions(self) -> list[dict]:
        a = self.creds.account
        subs = [{"type": "orderUpdates", "user": a}, {"type": "clearinghouseState", "user": a}]
        subs += [{"type": "trades", "coin": str(sp.market_id), "user": a} for sp in self.specs.values()]
        return subs

    async def _ws_loop(self) -> None:
        backoff = 1.0
        while not self._stop:
            try:
                async with websockets.connect(self.env.ws, max_size=None, ping_interval=None,
                                              proxy=None) as ws:   # never via a proxy (TxFlow Terms 1.4)
                    for sub in self.subscriptions():
                        await ws.send(json.dumps({"method": "subscribe", "type": sub["type"], "subscription": sub}))
                    self._ws_connected = True
                    self._ws_up.set()
                    if self._gap_since is not None:
                        self._reconnected_at, self._gap_refills, self._gap_first_done = self.clock(), 0, False
                    t_conn = time.monotonic()
                    last_ping = last_rx = time.monotonic()
                    self._last_rx_wall = self.clock()
                    while not self._stop:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except asyncio.TimeoutError:
                            raw = None
                        if time.monotonic() - last_ping >= 9.0:          # silent clients are closed at ~16 s
                            await ws.send(json.dumps({"method": "ping"}))
                            last_ping = time.monotonic()
                        if raw is None:
                            if time.monotonic() - last_rx > 20.0:        # two pings unanswered: socket is dead
                                raise ConnectionError("account ws silent for 20 s, pong included")
                            continue
                        last_rx = time.monotonic()
                        self._last_rx_wall = self.clock()
                        if time.monotonic() - t_conn > 30.0:
                            backoff = 1.0                        # only a connection that held resets the back-off
                        try:
                            msg = json.loads(raw)
                        except ValueError:
                            self._warn_once(("badframe", str(raw)[:40]), "txflow account ws: unparseable frame %r",
                                            str(raw)[:120])
                            continue
                        if not isinstance(msg, dict):
                            continue
                        if msg.get("method") == "PONG" or msg.get("channel") == "pong":
                            continue
                        if msg.get("type") == "error":
                            # a dropped frame may be one of our subscriptions: start over rather than run blind
                            raise ConnectionError(f"txflow account ws error frame: {str(msg)[:160]}")
                        self.handle_account_msg(msg)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("txflow account ws down (%r); reconnect in %.0fs", e, backoff)
            finally:
                if self._ws_connected:
                    gap_from = min(self.clock(), self._last_rx_wall or self.clock())
                    self._gap_since = gap_from if self._gap_since is None else min(self._gap_since, gap_from)
                self._ws_connected = False
            if self._stop:
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)
