"""dYdX v4: public market data (indexer REST + WebSocket) for the pair bot's PAPER mode.

Nothing in THIS module signs or sends an order: the order adapter is lbot/dydx_exchange.py (signing isolated in
lbot/dydx_signer.py); this module is the public feed and the paper venue's data. Endpoints (all public, no account):
  REST  {indexer}/perpetualMarkets?ticker=X     specs, oracle price, IMF/MMF, nextFundingRate (fraction per HOUR)
        {indexer}/historicalFunding/X           settled hourly funding (fraction per hour, + = longs pay)
  WS    {ws}  channels v4_orderbook (snapshot: [{price,size}], deltas: [[price,size]], size 0 removes) and
        v4_trades (side = the TAKER's side)

dYdX's indexer book is a mirror of the chain's matching engine and can briefly show crossed or stale levels; the
feed holds a crossed book briefly, then drops the crossing levels updated least recently, and resubscribes the book
every `resync_s` for a fresh snapshot (see DydxFeed). Funding on dYdX has no interest floor and is set by the
premium of its own (often thin) book.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable

import aiohttp
import websockets

from .envs import EnvError
from .marketdata import Trade
from .markets import Book, MarketSpec

log = logging.getLogger("lbot.dydx")
HEADERS = {"User-Agent": "lbot-dn/1"}


@dataclass(frozen=True)
class DydxEnv:
    name: str
    indexer: str
    ws: str
    real_money: bool
    maker_fee_bps: float = 1.0          # tier 1 (on chain `feetiers`: 100 / 500 ppm)
    taker_fee_bps: float = 5.0
    block_ms: int = 1000                # an order reaches the book in about one block
    node_grpc: str = ""                 # validator gRPC endpoint host:port (TLS); orders are signed for it
    chain_id: str = ""
    fee_denom: str = ""                 # USDC denom the client's fee coin uses (an IBC denom)
    chain_denom: str = ""               # the chain's own token (gas)


USDC_IBC = "ibc/8E27BA2D5493AF5636760E354E46004562C46AB7EC0CC4C1CA14E9E20E2545B5"   # same on both chains

DYDX_ENVS: dict[str, DydxEnv] = {
    "dydx": DydxEnv("dydx", "https://indexer.dydx.trade/v4", "wss://indexer.dydx.trade/v4/ws", True,
                    node_grpc="oegs.dydx.trade:443", chain_id="dydx-mainnet-1", fee_denom=USDC_IBC,
                    chain_denom="adydx"),
    "dydx_testnet": DydxEnv("dydx_testnet", "https://indexer.v4testnet.dydx.exchange/v4",
                            "wss://indexer.v4testnet.dydx.exchange/v4/ws", False,
                            node_grpc="oegs-testnet.dydx.exchange:443", chain_id="dydx-testnet-4",
                            fee_denom=USDC_IBC, chain_denom="adv4tnt"),
}


def get_dydx_env(name: str) -> DydxEnv:
    try:
        return DYDX_ENVS[name]
    except KeyError:
        raise EnvError(f"unknown dYdX env {name!r}; choose one of {sorted(DYDX_ENVS)}") from None


def ticker(sym: str) -> str:
    return f"{sym}-USD"


def _iso_s(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _dec(s: str) -> int:
    """Decimal places of a step string ('0.01' -> 2, '1' -> 0)."""
    d = Decimal(str(s)).normalize()
    return max(0, -d.as_tuple().exponent)


class DydxRest:
    def __init__(self, env: DydxEnv):
        self.env = env
        self._s: aiohttp.ClientSession | None = None

    async def __aenter__(self):
        self._s = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), headers=HEADERS)
        return self

    async def __aexit__(self, *a):
        if self._s is not None:
            await self._s.close()
            self._s = None

    async def get(self, path: str, params: dict | None = None) -> dict:
        assert self._s is not None, "DydxRest not entered"
        async with self._s.get(self.env.indexer + path, params=params) as r:
            r.raise_for_status()
            return await r.json(content_type=None)

    async def markets(self, sym: str | None = None) -> dict:
        return (await self.get("/perpetualMarkets", {"ticker": ticker(sym)} if sym else None)).get("markets", {})

    async def funding_history(self, sym: str, since: float) -> dict[int, float]:
        """Settled hourly funding since `since` (unix s): {hour (unix s): PERCENT per hour, + = longs pay}.
        The indexer returns 100 rows a page, newest first; paged back with effectiveBeforeOrAt."""
        out: dict[int, float] = {}
        before = None
        for _ in range(60):
            p: dict = {"limit": 100}
            if before:
                p["effectiveBeforeOrAt"] = before
            rows = (await self.get(f"/historicalFunding/{ticker(sym)}", p)).get("historicalFunding") or []
            if not rows:
                break
            ts = [_iso_s(x["effectiveAt"]) for x in rows]
            for t, x in zip(ts, rows):
                out[int(round(t / 3600.0)) * 3600] = float(x["rate"]) * 100.0
            if min(ts) <= since or len(rows) < 100:
                break
            before = datetime.fromtimestamp(min(ts) - 0.001, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        return {t: v for t, v in sorted(out.items()) if t >= since}


async def load_specs_dydx(rest: DydxRest, symbols: list[str]) -> tuple[dict[str, MarketSpec], dict[str, dict]]:
    """(specs, meta) from the indexer. meta[sym]: imf, mmf, max_leverage, oracle, next_funding (fraction/h)."""
    mk = await rest.markets()
    specs, meta = {}, {}
    for s in symbols:
        m = mk.get(ticker(s))
        if m is None:
            raise EnvError(f"dYdX {rest.env.name}: market {ticker(s)} is not listed")
        if m.get("status") != "ACTIVE":
            raise EnvError(f"dYdX {rest.env.name}: {ticker(s)} status {m.get('status')!r}, not ACTIVE")
        step = m["stepSize"]
        specs[s] = MarketSpec(s, int(m["clobPairId"]), _dec(m["tickSize"]), _dec(step), float(step), 0.0, "active")
        imf, mmf = float(m["initialMarginFraction"]), float(m["maintenanceMarginFraction"])
        meta[s] = {"imf": imf, "mmf": mmf, "max_leverage": 1.0 / imf if imf > 0 else 1.0,
                   "oracle": float(m.get("oraclePrice") or 0), "next_funding": float(m.get("nextFundingRate") or 0)}
    return specs, meta


class DydxFeed:
    """Same surface as LighterFeed: books, specs, stats, connected, last_msg, on_trades, on_book, ready(), run().

    The mirror is the WebSocket's alone (audit 8, M2: a REST re-read every 2 min replaced it with an older,
    truncated snapshot and dropped the deltas received meanwhile; ghost levels stayed up to 28 s). Every
    `resync_s` the feed unsubscribes and resubscribes v4_orderbook: the new snapshot arrives on the same socket,
    in order, so it replaces the mirror atomically (catches deltas the indexer itself dropped). A crossed mirror
    is held `cross_hold_s` (the next message usually clears it; the gate refuses a taker order meanwhile), then
    the crossing levels updated LEAST recently are dropped (audit 8, L1: dropping the side not just updated
    deleted good levels when the update was the transient one). `oracle` holds the last polled oracle price
    (dYdX margins on it, not on the book)."""

    def __init__(self, env: DydxEnv, specs: dict[str, MarketSpec], clock: Callable[[], float] = time.time,
                 resync_s: float = 300.0, idle_s: float = 300.0, cross_hold_s: float = 2.0):
        self.env = env
        self.specs = specs
        self.clock = clock
        self.resync_s = resync_s
        self.idle_s = idle_s            # no message for this long on an open socket: reconnect (>= feed_silent_s)
        self.cross_hold_s = cross_hold_s
        self.books = {s: Book(sp) for s, sp in specs.items()}
        self.stats: dict[str, dict] = {}
        self.oracle: dict[str, tuple[float, float]] = {}      # sym -> (oracle price, polled at)
        self.connected = False
        self.last_msg = 0.0
        self.reconnects = 0
        self.uncrossed = 0
        self.resubscribes = 0
        self.on_trades: list[Callable[[str, list[Trade]], None]] = []
        self.on_book: list[Callable[[str], None]] = []
        self._seen: dict[str, set[str]] = {s: set() for s in specs}
        self._lt: dict[str, dict[tuple[str, int], int]] = {s: {} for s in specs}   # level -> seq of last update
        self._seq = 0
        self._crossed_since: dict[str, float] = {}
        self._tid = 0
        self._stop = False
        self.by_ticker = {ticker(s): s for s in specs}

    # ------------------------------------------------------------------ message handling
    def _levels(self, rows) -> list[dict]:
        out = []
        for r in rows or []:
            if isinstance(r, dict):
                out.append({"price": r["price"], "size": r["size"]})
            else:
                out.append({"price": r[0], "size": r[1]})
        return out

    def _uncross(self, sym: str, now: float) -> None:
        """Crossed for cross_hold_s: drop the crossing level updated least recently (a tie drops the ask)."""
        bk, lt = self.books[sym], self._lt[sym]
        bk._refresh()
        if not (bk.bids and bk.asks and max(bk.bids) >= min(bk.asks)):
            self._crossed_since.pop(sym, None)
            return
        if now - self._crossed_since.setdefault(sym, now) < self.cross_hold_s:
            return
        while bk.bids and bk.asks and max(bk.bids) >= min(bk.asks):
            self.uncrossed += 1
            bb, ba = max(bk.bids), min(bk.asks)
            tb, ta = lt.get(("bids", bb), 0), lt.get(("asks", ba), 0)
            if tb == ta:                                 # a crossed snapshot: drop the side with fewer crossing levels
                tb = sum(1 for p in bk.bids if p >= ba)
                ta = sum(1 for p in bk.asks if p <= bb)
            if tb < ta:
                bk.bids.pop(bb)
                lt.pop(("bids", bb), None)
            else:
                bk.asks.pop(ba)
                lt.pop(("asks", ba), None)
            bk._dirty = True
        self._crossed_since.pop(sym, None)

    def handle(self, msg: dict) -> None:
        now = self.clock()
        self.last_msg = now
        if msg.get("type") == "error":                   # e.g. a refused (re)subscribe: start over (audit 9, N2)
            raise ConnectionError(f"dYdX indexer error: {str(msg.get('message'))[:200]}")
        sym = self.by_ticker.get(msg.get("id", ""))
        if sym is None:
            return
        ch, t, c = msg.get("channel"), msg.get("type"), msg.get("contents") or {}
        if ch == "v4_orderbook":
            bk, lt = self.books[sym], self._lt[sym]
            if t == "subscribed":
                bk.snapshot({"bids": self._levels(c.get("bids")), "asks": self._levels(c.get("asks")), "nonce": 1}, now)
                self._seq += 1
                lt.clear()
                lt.update({("bids", p): self._seq for p in bk.bids})
                lt.update({("asks", p): self._seq for p in bk.asks})
            elif t == "channel_data" and bk.nonce is not None:
                self._seq += 1
                for side in ("bids", "asks"):
                    rows = self._levels(c.get(side))
                    if rows:
                        bk._merge(getattr(bk, side), rows)
                        for r in rows:
                            k = (side, bk.spec.px_i(r["price"]))
                            if bk.spec.sz_i(r["size"]) > 0:
                                lt[k] = self._seq
                            else:
                                lt.pop(k, None)
                bk.updated = now
            # "unsubscribed" (a resync): the mirror stays until the new snapshot replaces it
            self._uncross(sym, now)
            for cb in self.on_book:
                cb(sym)
        elif ch == "v4_trades":
            rows = c.get("trades") or []
            fresh = []
            seen = self._seen[sym]
            for r in rows:
                tid = str(r.get("id"))
                if tid in seen:
                    continue
                seen.add(tid)
                self._tid += 1
                fresh.append(Trade(sym, self._tid, float(r["price"]), float(r["size"]), 0,
                                   str(r.get("side", "")).upper() == "BUY", -1, -1))
            if len(seen) > 5000:
                for old in list(seen)[:2500]:
                    seen.discard(old)
            self._uncross(sym, now)
            if t == "channel_data" and fresh:            # the subscribe snapshot is history
                for cb in self.on_trades:
                    cb(sym, fresh)

    def ready(self) -> bool:
        return all(b.ready for b in self.books.values())

    async def wait_ready(self, timeout: float = 30.0) -> bool:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if self.ready():
                return True
            await asyncio.sleep(0.1)
        return False

    # ------------------------------------------------------------------ loops
    async def _resubscribe(self, ws) -> None:
        """Every resync_s: unsubscribe + subscribe v4_orderbook; the snapshot that follows replaces the mirror."""
        while not self._stop:
            await asyncio.sleep(self.resync_s)
            try:
                for s in self.specs:
                    for typ in ("unsubscribe", "subscribe"):
                        await ws.send(json.dumps({"type": typ, "channel": "v4_orderbook", "id": ticker(s)}))
            except Exception as e:  # noqa: BLE001 - a failed send: close, so the run loop reconnects (audit 9, N2)
                log.warning("dYdX resubscribe failed (%r); reconnecting", e)
                try:
                    await ws.close()
                except Exception:  # noqa: BLE001 - already closed: the run loop sees it on its next recv
                    pass
                return
            self.resubscribes += 1

    async def run(self) -> None:
        backoff = 1.0
        while not self._stop:
            t_conn = time.monotonic()
            rs = None
            try:
                async with websockets.connect(self.env.ws, max_size=None, ping_interval=20, proxy=None) as ws:
                    self.connected = True
                    for b in self.books.values():
                        b.reset()
                    for s in self.specs:
                        for chan in ("v4_orderbook", "v4_trades"):
                            await ws.send(json.dumps({"type": "subscribe", "channel": chan, "id": ticker(s)}))
                    rs = asyncio.create_task(self._resubscribe(ws))
                    while not self._stop:
                        raw = await asyncio.wait_for(ws.recv(), timeout=self.idle_s)
                        self.handle(json.loads(raw))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - any failure means reconnect
                log.warning("dYdX ws down (%r); reconnect in %.0fs", e, backoff)
            finally:
                if rs is not None:
                    rs.cancel()
                self.connected = False
                for b in self.books.values():
                    b.reset()
                for lt in self._lt.values():
                    lt.clear()
                self._crossed_since.clear()                  # a new connection starts uncrossed (audit 9, N5)
            if self._stop:
                break
            self.reconnects += 1
            if time.monotonic() - t_conn > 60.0:        # only a connection that lived resets the back-off (L4)
                backoff = 1.0
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    def stop(self) -> None:
        self._stop = True
