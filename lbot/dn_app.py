"""Wiring for the delta-neutral pair: feeds, specs, order venues and gates for both legs, the funding poller,
the controller, the console channel, and a clean shutdown.

paper    public data from BOTH venues, simulated fills (maker orders filled only by real trades on that venue;
         IOCs walk the real book after the venue's taker delay). Nothing is sent anywhere.
testnet  TxFlow testnet + the hedge venue's testnet (rh_testnet | hl_testnet) with test keys from .env
live     real money on both venues; refused unless every key of check_pair_gate is present

The hedge venue is Lighter on Robinhood Chain (dn.hedge_env rh) by default; Hyperliquid (hl) is a fallback.

Keys: the bot holds TRADING keys only, and never moves funds (it has no code that signs a withdrawal or a
transfer; tests/test_dn_lighter.py checks the source). TxFlow: an approveAgent agent key, which cannot withdraw
(TxFlow docs); the adapter refuses an agent that does not trade for the configured account. Lighter: an API key
(index 4..254, not 157 on RH). Lighter has no trade-only key scope: an API key can sign a SECURE withdrawal, which
only ever pays out to the account's own L1 wallet. So the bot refuses to start unless that wallet is the one in
dn.hedge_l1_address, and refuses any .env that carries a wallet (L1) key or seed phrase at all.

One pair bot per mode per machine. A testnet/live pair bot also refuses to start while the market maker
(lbot run) holds its own testnet/live mutex: two bots on one account could trade with each other.
"""
from __future__ import annotations

import asyncio
import logging
import re
import signal
import time
from pathlib import Path

from dotenv import dotenv_values

from . import alerts, awake, singleton
from . import config as core
from .console import Console
from .envs import EnvError, get_env
from .hyperliquid import HlFeed, HlRest, get_hl_env, load_specs_hl
from .journal import Journal
from .marketdata import LighterFeed, Rest, load_specs
from .orders import Fill, LiveOrder
from .paper import PaperExchange
from .ratelimit import SlidingWindow
from .risk import DayStore
from .strategies import dn_config as dncfg
from .strategies.delta_neutral import HEDGE, TX, FundingBook, Leg, PairController
from .strategies.dn_risk import LegRisk, PairRisk

log = logging.getLogger("lbot.dn.app")

DN_BOT = {m: f"Global\\lbot-dn-{m}-bot" for m in core.MODES}
DN_SUPERVISOR = {m: f"Global\\lbot-dn-{m}-supervisor" for m in core.MODES}
# .env names that would mean a WALLET key (one that can move funds anywhere) sits next to the bot
WALLET_KEY = re.compile(r"^(PRIVATE_?KEY|PK)$|(ETH|EVM|L1|WALLET|MASTER|OWNER|ACCOUNT)_?(PRIVATE_?KEY|PK|SECRET|KEY)"
                        r"|MNEMONIC|SEED_?PHRASE|^SEED$", re.I)


class DnPaperExchange(PaperExchange):
    """PaperExchange with a maintenance margin per market (Lighter-RH: 1.2% BTC/ETH, 2.4% SOL), so the paper
    liquidation distance matches the venue's cross-margin rule: (equity - sum mmr_i x notional_i) / notional.

    eat_s > 0: an IOC's fills leave the mirrored levels they took short by that size for eat_s seconds, so the
    next slice cannot take the same quotes again (the real book would show them gone; the mirror never shows our
    own fills; audit 8, L5a). 0 keeps the core paper fill (the TxFlow pair runs)."""

    def __init__(self, *a, mmr_by_sym: dict[str, float], eat_s: float = 0.0, **kw):
        super().__init__(*a, mmr=max(mmr_by_sym.values()), **kw)
        self.mmr_by_sym = mmr_by_sym
        self.eat_s = eat_s
        self._eaten: dict[str, dict[tuple[bool, int], tuple[float, float]]] = {}   # sym -> (ask side, px) -> (u, at)

    def _liq_marks(self) -> dict[str, float]:
        return self.marks()

    def liq_distance_pct(self, sym: str) -> float | None:
        marks = self._liq_marks()
        mark, pos = marks.get(sym), self.book.size(sym)
        eq = self.capital + self.book.net_pnl(marks)
        if not pos or not mark:
            return None
        mm = sum(abs(p.size) * marks.get(s, 0.0) * self.mmr_by_sym.get(s, self.mmr) for s, p in self.book.pos.items())
        return max(0.0, min(100.0, (eq - mm) / (abs(pos) * mark) * 100.0))

    def _activate_ioc(self, o: LiveOrder, now: float) -> None:
        if not self.eat_s:
            return super()._activate_ioc(o, now)
        sp, bk = self.specs[o.symbol], self.feed.books[o.symbol]
        eaten = self._eaten.setdefault(o.symbol, {})
        for k in [k for k, (_, at) in eaten.items() if now - at > self.eat_s]:
            del eaten[k]
        left, got, cost = o.size, 0.0, 0.0
        if bk.ready:
            levels = sorted(bk.bids.items(), reverse=True) if o.is_ask else sorted(bk.asks.items())
            for p, sz in levels:
                px = sp.px_f(p)
                if left <= sp.step / 2 or (px < o.price - 1e-12 if o.is_ask else px > o.price + 1e-12):
                    break
                k = (not o.is_ask, p)                            # the side taken: asks for a buy
                done = eaten.get(k, (0.0, now))[0]
                take = min(left, sp.sz_f(sz) - done)
                if take <= 0:
                    continue
                eaten[k] = (done + take, now)
                got += take
                cost += take * px
                left -= take
        del self.orders[o.cid]
        if got > 0:
            f = Fill(o.symbol, o.is_ask, cost / got, sp.floor_sz(got) or got, now, o.cid,
                     fee_usd=cost * self.taker_fee_bps / 1e4, maker=False, mid=bk.mid)
            self.book.apply(f)
            self.fills.append(f)
            if self.on_fill:
                self.on_fill(f)
        if self.on_order_event:
            self.on_order_event("ioc-done", o, f"filled {got:.6f} of {o.size:.6f}")


class DydxPaperExchange(DnPaperExchange):
    """dYdX margins on its oracle price, not on its book (which carries the premium): the paper liquidation
    distance takes, per position, the worse of the book mid and the last polled oracle (a short: the higher;
    audit 8, L5b). Equity and P&L are marked at the ORACLE while it is fresh (polled within 300 s), as the live venue's
    own unrealised P&L is (the indexer is oracle-based), and at the book mid when it is not. On a wide XMR book the mid
    sat 107 bps under the oracle: a short read +$10 within 30 s of entry that no exit could realise (soak recon)."""

    ORACLE_MAX_AGE_S = 300.0

    def marks(self) -> dict[str, float]:
        out = super().marks()
        for s, o in getattr(self.feed, "oracle", {}).items():
            if s in out and o and o[0] > 0 and self.clock() - o[1] < self.ORACLE_MAX_AGE_S:
                out[s] = o[0]
        return out

    def _liq_marks(self) -> dict[str, float]:
        marks = DnPaperExchange.marks(self)             # the book mids: the worse of mid and oracle is taken below
        for s, ps in self.book.pos.items():
            o = getattr(self.feed, "oracle", {}).get(s)
            if o and s in marks and ps.size and self.clock() - o[1] < 300:
                marks[s] = max(marks[s], o[0]) if ps.size < 0 else min(marks[s], o[0])
        return marks


PAPER_EAT_S = 30.0          # dYdX pair paper: how long a taken quote stays taken in the mirror (DnPaperExchange)
TRADING_KEYS = {"LIGHTER_API_PRIVATE_KEY", "TXFLOW_AGENT_PRIVATE_KEY", "HL_AGENT_PRIVATE_KEY",
                "DYDX_TRADER_PRIVATE_KEY"}
RAW_KEY = re.compile(r"^(0x)?[0-9a-f]{64}$", re.I)
PHRASE = re.compile(r"^([a-z]+\s+){11,}[a-z]+$")


def check_no_wallet_key(root: Path) -> None:
    """The bot must never sit next to a key that can move funds: refuse a .env with a wallet key or seed, by
    name, or by value (a raw 32-byte key or a 12+ word phrase under any name the bot does not use; audit 5, L4)."""
    vals = dotenv_values(root / ".env")
    names = [k for k, v in vals.items() if WALLET_KEY.search(k or "") or (
        k not in TRADING_KEYS and (RAW_KEY.match((v or "").strip())
                                   or PHRASE.match(re.sub(r"[,;\s]+", " ", (v or "")).strip().lower())))]
    if names:
        raise EnvError(f".env carries {', '.join(sorted(names))}: the bot takes trading keys only (TxFlow agent "
                       "key, Lighter API key). Remove wallet keys and seed phrases from this machine's bot folder")


class DnApp:
    def __init__(self, cfg: dict, mode: str, live_flag: bool):
        self.cfg = cfg
        self.mode = mode
        self.live_flag = live_flag
        self.root = Path(cfg["_root"])
        self.channel = dncfg.channel(mode, cfg)
        self.journal = Journal(self.root / "logs" / self.channel, prefix="dn")
        self.tasks: list[asyncio.Task] = []
        self.stop_event = asyncio.Event()
        self.extra_stoppers: list = []
        self.ctl: PairController | None = None
        self.fb: FundingBook | None = None
        self.exit_code = 0
        self.engines: dict = {}                 # core Console compatibility (unused)
        self._stats_seen: dict[str, tuple[int, float]] = {}

    # ------------------------------------------------------------------ build
    async def build(self) -> None:
        cfg, mode = self.cfg, self.mode
        dncfg.check_pair_gate(cfg, mode, self.live_flag)
        for warn in (*dncfg.check_hard_ceilings(cfg, mode), dncfg.check_cost_floor(cfg, mode)):   # testnet/live: raise
            if warn:
                log.warning("config (paper, not refused): %s", warn)
        self.venue = dncfg.hedge_venue(cfg)
        tx_env = get_env(cfg["env"])
        tx_creds = h_creds = None
        dy_creds = None
        if mode != "paper":
            check_no_wallet_key(self.root)
            if dncfg.primary_venue(cfg) == "dydx":      # dYdX primary: a trade-only trader key, no TxFlow account
                from .dydx_creds import load_dydx_creds
                dy_creds = load_dydx_creds(self.root)
                if dy_creds.env != cfg["dn"]["primary_env"]:
                    raise EnvError(f".env DYDX_ENV={dy_creds.env!r} but dn.primary_env is {cfg['dn']['primary_env']!r}")
            else:
                tx_creds = core.load_txflow_creds(self.root)
                if tx_creds.env != cfg["env"]:
                    raise EnvError(f".env TXFLOW_ENV={tx_creds.env!r} but config env is {cfg['env']!r}")
            h_creds = self._hedge_creds()
        tx_account = None if mode == "paper" else (dy_creds.address if dy_creds else tx_creds.account)
        core.install_secret_filter(tx_creds)            # registers the TxFlow agent key too (paper: none)
        if h_creds is not None and self.venue == "lighter":
            core.install_secret_filter(h_creds)         # the Lighter API key
        elif h_creds is not None:
            h_creds.register_secret()                   # the Hyperliquid agent key
        mutex = DN_BOT[mode] + (self.channel[len("dn-paper"):] if mode == "paper" else "")
        if not singleton.acquire(mutex, fail_closed=(mode != "paper")):
            raise EnvError(f"another {self.channel} pair bot is already running on this machine (named mutex held)")
        # take our own mutex FIRST, then look for the market maker's (it does the same with ours): whatever order
        # the two bots start in, at least one of them sees the other
        if mode != "paper" and singleton.held_elsewhere(singleton.BOT[mode]):
            raise EnvError(f"the market maker's {mode} bot is running: one bot per account (self-matching risk)")

        self.primary = dncfg.primary_venue(cfg)
        tx_mmr = {s: float(cfg["dn"]["mmr"].get("primary", cfg["dn"]["mmr"]["txflow"])) for s in cfg["markets"]}
        if self.primary == "dydx":                      # dYdX v4 primary leg: public data, paper fills (no adapter)
            from .dydx import DydxFeed, DydxRest, get_dydx_env, load_specs_dydx
            self.denv = get_dydx_env(cfg["dn"]["primary_env"])
            async with DydxRest(self.denv) as rest:
                tx_specs, dmeta = await load_specs_dydx(rest, cfg["markets"])
            tx_max = {s: m["max_leverage"] for s, m in dmeta.items()}
            tx_mmr = {s: m["mmf"] for s, m in dmeta.items()}
        else:
            from .txflow_marketdata import TxFlowFeed, TxRest, load_specs_txflow
            async with TxRest(tx_env.rest) as rest:
                tx_specs = await load_specs_txflow(rest, tx_env, cfg["markets"])
                meta = await rest.info({"type": "perpMeta", "includeDelisted": False})
            tx_max = {u.get("baseCurrency"): float(u.get("maxLeverage") or 0) for u in meta.get("universe", [])
                      if str(u.get("name", "")).endswith("-USDC")}
        dncfg.check_venue_leverage(cfg, TX, tx_max)
        h_specs, h_max, h_mmr = await self._hedge_specs()
        dncfg.check_venue_leverage(cfg, HEDGE, h_max)
        dl = cfg["dn"]["deleverage"]
        for leg, mm in ((HEDGE, h_mmr), (TX, tx_mmr)):  # each venue's own maintenance per market (audit 5, L8)
            for s, m in mm.items():
                room = (1.0 / dncfg.leverage(cfg, leg) - m) * 100.0
                if room < dl["min_pct"] * dl["entry_headroom"]:
                    raise EnvError(f"dn.leverage.{leg} leaves {room:.1f}% to liquidation on {s} at full size "
                                   f"(maintenance {m * 100:.1f}%), under the entry floor "
                                   f"{dl['min_pct'] * dl['entry_headroom']:.1f}%")
        idle = max(60.0, 2.0 * float(cfg["dn"]["outage"]["feed_silent_s"]))    # never before the outage rule (L4)
        self.tx_feed = (DydxFeed(self.denv, tx_specs, idle_s=idle) if self.primary == "dydx"
                        else TxFlowFeed(tx_env, tx_specs))
        self.hl_feed = self._hedge_feed(h_specs)
        cap = cfg["capital_usd"]                        # TxFlow collateral
        hl_cap = cfg["dn"]["hedge_capital_usd"]         # hedge-venue collateral
        self.hl_limiter = (SlidingWindow(int(cfg["dn"]["hedge_limits"]["requests_per_min"]))
                           if self.venue == "lighter" else None)
        if mode == "paper" and self.primary == "dydx":
            lat = (self.denv.block_ms + 200) / 1000          # an order reaches dYdX's book in about one block
            tx_ex = DydxPaperExchange(self.tx_feed, tx_specs, cap, lat, lat, self.denv.maker_fee_bps,
                                      latency_taker_s=lat, taker_fee_bps=self.denv.taker_fee_bps, mmr_by_sym=tx_mmr,
                                      eat_s=PAPER_EAT_S)
        if mode == "paper":
            if self.primary != "dydx":
                tx_ex = PaperExchange(self.tx_feed, tx_specs, cap, (tx_env.maker_delay_ms + 100) / 1000,
                                      (tx_env.cancel_delay_ms + 100) / 1000, tx_env.maker_fee_bps,
                                      latency_taker_s=(tx_env.taker_delay_ms + 100) / 1000,
                                      taker_fee_bps=tx_env.taker_fee_bps, modify_keeps_queue=True,
                                      mmr=float(cfg["dn"]["mmr"]["txflow"]))
            hl_ex = self._hedge_paper(h_specs, hl_cap, h_mmr)
            self.tx_feed.on_trades.append(tx_ex.on_trades)
            self.tx_feed.on_book.append(tx_ex.on_book)
            self.hl_feed.on_trades.append(hl_ex.on_trades)        # maker hedges fill on the venue's real trades
            self.hl_feed.on_book.append(hl_ex.on_book)
        else:
            tx_ex = (await self._dydx_exchange(dy_creds, tx_specs, tx_max) if dy_creds
                     else await self._txflow_exchange(tx_env, tx_creds, tx_specs, tx_max))
            hl_ex = await self._hedge_exchange(h_creds, h_specs, h_max)
        acct = "paper" if mode == "paper" else tx_account[-8:]
        tx_risk = LegRisk(dncfg.leg_risk_params(cfg, TX), cap, tx_specs, self.root, leg=TX, dn=cfg["dn"])
        hl_risk = LegRisk(dncfg.leg_risk_params(cfg, HEDGE), hl_cap, h_specs, self.root, leg=HEDGE, dn=cfg["dn"])
        pair = PairRisk(dncfg.leg_risk_params(cfg), cap + hl_cap, tx_specs, self.root,
                           day_store=DayStore(None if mode == "paper" else
                                              self.root / "state" / f"{self.channel}-day-{cfg['env']}-{acct}.json"))
        for ex, r in ((tx_ex, tx_risk), (hl_ex, hl_risk)):
            if mode != "paper" and not (hasattr(ex, "approver") and hasattr(ex, "halt_check")):
                raise EnvError(f"{type(ex).__name__} has no approver/halt_check hooks: refusing to trade through it")
            if hasattr(ex, "approver"):
                ex.approver = r.approve            # wired BEFORE start(): startup orphan cancels pass the gate too
                # the hedge adapter re-checks halts before sending and passes only reduce-only orders: there, only
                # STOP may stop a hedge (the gate vetoes everything else under a halt; audit 5, M1)
                ex.halt_check = r.stop_halt if r is hl_risk else r.halted
        if mode != "paper":
            for ex in (tx_ex, hl_ex):
                self.extra_stoppers.append(ex.stop)
                await ex.start()
            await self._check_keys(tx_ex, tx_creds if not dy_creds else None, hl_ex, h_creds)
        self.fb = FundingBook(cfg["dn"]["carry"]["tau_h"], time.time, cfg["dn"]["carry"].get("exit_tau_h"))
        tx_leg = Leg(TX, tx_ex, self.tx_feed, tx_specs, tx_risk, paper=(mode == "paper"), mmr=tx_mmr,
                     venue=self.primary)
        hl_leg = Leg(HEDGE, hl_ex, self.hl_feed, h_specs, hl_risk, paper=(mode == "paper"), mmr=h_mmr,
                     venue=self.venue, limiter=self.hl_limiter)
        # paper positions start flat every run, so a paper run keeps no plan or tuning state between runs
        state = None if mode == "paper" else self.root / "state" / f"{self.channel}-{cfg['env']}-{acct}.json"
        tuning = None if mode == "paper" else self.root / "state" / f"{self.channel}-tuning-{acct}.json"
        h_acct = None if h_creds is None else (str(h_creds.account_index) if self.venue == "lighter"
                                               else h_creds.account)
        self.ctl = PairController(cfg, mode, tx_leg, hl_leg, self.journal, pair, self.fb, state_path=state,
                                  tuning_path=tuning, account=tx_account,
                                  hedge_account=h_acct, volguard=self._volguard())
        if mode != "paper":
            self.tx_feed.on_trades.append(self.ctl.on_tape)       # loop 3: a self-trade on the tape pauses the bot
            if self.venue == "lighter":
                self.hl_feed.on_trades.append(self.ctl.on_tape_hedge)
        self.journal.write("start", mode=mode, env=cfg["dn"].get("primary_env") or cfg["env"], primary=self.primary,
                           hedge_env=cfg["dn"]["hedge_env"], hedge_venue=self.venue,
                           markets=cfg["markets"], capital_txflow=cap, capital_hedge=hl_cap,
                           leverage={"primary": dncfg.leverage(cfg, TX), "hedge": dncfg.leverage(cfg, HEDGE)},
                           notional=dncfg.pair_notional(cfg),
                           hedge_mmr=h_mmr, hedge_mode=cfg["dn"]["hedge"]["mode"], turnover=cfg["dn"]["turnover"],
                           alloc=cfg["dn"]["alloc"]["mode"], tuning=cfg["dn"]["tuning"]["enabled"],
                           activity_weekly_usd=cfg["dn"]["activity"]["weekly_usd"], config=cfg.get("_path"),
                           tx_account=tx_account,      # one-account check
                           hl_account=h_acct)

    def _volguard(self):
        """The shared volatility guard (lbot/volguard.py, the market maker's build): only its pre-event pair advice
        is used here. Optional: if it cannot be built, the pair runs on its own deleverage rule and says so."""
        try:
            from .volguard import VolGuard
            vg = VolGuard.from_cfg(self.cfg, self.root)
            if hasattr(vg, "on_trip"):                   # shadow trips (live filter off) go to the journal
                vg.on_trip = lambda sym, kind, range_bps, move_bps: self.journal.write(
                    "volguard_trip", sym=sym, why=kind, range_bps=range_bps, move_bps=move_bps)
            return vg
        except Exception as e:  # noqa: BLE001
            log.warning("volatility guard unavailable (%r): no pre-event pair advice", e)
            return None

    # hedge venue: Lighter-RH (default) or Hyperliquid ------------------------------------------------------------
    def _hedge_creds(self):
        if self.venue == "lighter":
            creds = core.load_creds(self.root)
            if creds.env != self.cfg["dn"]["hedge_env"]:
                raise EnvError(f".env LIGHTER_ENV={creds.env!r} but config dn.hedge_env is "
                               f"{self.cfg['dn']['hedge_env']!r}")
            if creds.env in ("rh", "rh_testnet") and creds.api_key_index == 157:
                raise EnvError("LIGHTER_API_KEY_INDEX 157 is reserved on Lighter-RH: use another index (4..254)")
            if not str(self.cfg["dn"].get("hedge_l1_address") or "").strip():
                raise EnvError("dn.hedge_l1_address is empty: set the wallet that owns the Lighter account (secure "
                               "withdrawals, which an API key can sign, only ever pay out to it)")
            return creds
        from .hyperliquid_exchange import load_hl_creds
        creds = load_hl_creds(self.root)
        if creds.env != self.cfg["dn"]["hedge_env"]:
            raise EnvError(f".env HL_ENV={creds.env!r} but config dn.hedge_env is {self.cfg['dn']['hedge_env']!r}")
        return creds

    async def _hedge_specs(self):
        """(specs, max leverage by market, maintenance margin by market) from the venue's own market data."""
        markets, d = self.cfg["markets"], self.cfg["dn"]
        if self.venue == "lighter":
            env = get_env(d["hedge_env"])
            async with Rest(env.rest) as rest:
                specs = await load_specs(rest, env, markets)
                det = (await rest.get("/api/v1/orderBookDetails")).get("order_book_details", [])
            by = {x.get("symbol"): x for x in det if x.get("market_type", "perp") == "perp"}
            mx = {s: 10_000.0 / float(by[s]["min_initial_margin_fraction"]) for s in markets
                  if float(by.get(s, {}).get("min_initial_margin_fraction") or 0) > 0}
            mmr = {s: float(by[s].get("maintenance_margin_fraction") or 0) / 10_000.0 or float(d["mmr"]["hedge"])
                   for s in markets if s in by}
            return specs, mx, mmr
        env = get_hl_env(d["hedge_env"])
        async with HlRest(env.rest) as rest:
            specs = await load_specs_hl(rest, markets)
            meta = await rest.info({"type": "meta"})
        mx = {a["name"]: float(a.get("maxLeverage") or 0) for a in meta.get("universe", []) if a.get("name") in markets}
        return specs, mx, {s: float(d["mmr"]["hedge"]) for s in markets}

    def _hedge_feed(self, specs):
        if self.venue == "lighter":
            return LighterFeed(get_env(self.cfg["dn"]["hedge_env"]), specs, readonly=(self.mode == "paper"))
        return HlFeed(get_hl_env(self.cfg["dn"]["hedge_env"]), specs)

    def _hedge_paper(self, specs, cap, mmr):
        if self.venue == "lighter":
            env = get_env(self.cfg["dn"]["hedge_env"])          # Standard tier: 0/0 fees, maker/cancel/taker delays
            mk, tk = dncfg.hedge_fees(self.cfg)
            return DnPaperExchange(self.hl_feed, specs, cap, (env.maker_delay_ms + 100) / 1000,
                                   (env.cancel_delay_ms + 100) / 1000, mk,
                                   latency_taker_s=(env.taker_delay_ms + 100) / 1000, taker_fee_bps=tk,
                                   mmr_by_sym=mmr, eat_s=PAPER_EAT_S if self.primary == "dydx" else 0.0)
        mk, tk = dncfg.hedge_fees(self.cfg)
        lat = self.cfg["paper"].get("latency_hedge_ms", 300) / 1000
        return DnPaperExchange(self.hl_feed, specs, cap, lat, lat, mk, latency_taker_s=lat, taker_fee_bps=tk,
                               mmr_by_sym=mmr)

    async def _hedge_exchange(self, creds, specs, mx):
        venue_max = min(mx.get(s, 1.0) for s in self.cfg["markets"])
        lcfg = dncfg.leg_cfg(self.cfg, HEDGE, venue_max)
        if self.venue == "lighter":
            from .lighter_exchange import LighterExchange
            env = get_env(self.cfg["dn"]["hedge_env"])
            rest = Rest(env.rest, limiter=self.hl_limiter)        # every read counts against the 60/min budget
            await rest.__aenter__()
            self.extra_stoppers.append(rest.close)
            return LighterExchange(env=env, creds=creds, specs=specs, feed=self.hl_feed, rest=rest,
                                   limiter=self.hl_limiter, cfg=lcfg, mode=self.mode, live_ok=(self.mode == "live"))
        from .hyperliquid_exchange import HlExchange
        return HlExchange(env=get_hl_env(self.cfg["dn"]["hedge_env"]), creds=creds, specs=specs, feed=self.hl_feed,
                          cfg=lcfg, mode=self.mode, live_ok=(self.mode == "live"))

    async def _check_keys(self, tx_ex, tx_creds, hl_ex, h_creds) -> None:
        """After both adapters started: the TxFlow agent is not the account key (the adapter already checked that
        it trades for the account), and the Lighter account's L1 wallet is the configured one."""
        agent = str(getattr(tx_ex, "agent_address", "") or "").lower()
        if tx_creds is None:                            # dYdX primary: the adapter already refused an owner-key trader
            if not agent:
                raise EnvError("the dYdX adapter reported no trader address")
        elif not agent or agent == tx_creds.account:
            raise EnvError("TXFLOW_AGENT_PRIVATE_KEY must be an approved AGENT key, never the account's own key "
                           "(an account key can withdraw)")
        if self.venue == "lighter":
            d = await hl_ex.rest.get("/api/v1/account", {"by": "index", "value": str(h_creds.account_index)})
            l1 = str(((d.get("accounts") or [{}])[0]).get("l1_address") or "").lower()
            want = str(self.cfg["dn"]["hedge_l1_address"]).strip().lower()
            if not l1 or l1 != want:
                raise EnvError(f"the Lighter account's L1 wallet ({l1[:6]}...{l1[-4:]}) is not dn.hedge_l1_address "
                               f"({want[:6]}...{want[-4:]}): an API key's secure withdrawals pay out to that wallet, "
                               "so it must be yours. Check LIGHTER_ACCOUNT_INDEX")

    async def _dydx_exchange(self, creds, specs, mx):
        """The dYdX v4 order adapter (lbot/dydx_exchange.py): taker IOCs for the pair's primary leg."""
        from .dydx_exchange import DydxExchange
        venue_max = min(mx.get(s, 1.0) for s in self.cfg["markets"])
        return DydxExchange(env=self.denv, creds=creds, specs=specs, feed=self.tx_feed,
                            cfg=dncfg.leg_cfg(self.cfg, TX, venue_max), mode=self.mode,
                            live_ok=(self.mode == "live"),
                            id_state=self.root / "state" / f"{self.channel}-dydx-clientid-{creds.address[-8:]}.json")

    async def _txflow_exchange(self, env, creds, specs, mx):
        """The TxFlow order adapter belongs to the market-maker build (lbot/txflow_exchange.py)."""
        try:
            from .txflow_exchange import TxFlowExchange  # type: ignore[import-not-found]
        except ImportError:
            raise EnvError("the TxFlow order adapter (lbot/txflow_exchange.py) is not in this checkout yet: "
                           "testnet/live pair runs need it") from None
        venue_max = min(mx.get(s, 1.0) for s in self.cfg["markets"])
        return TxFlowExchange(env=env, creds=creds, specs=specs, feed=self.tx_feed,
                              cfg=dncfg.leg_cfg(self.cfg, TX, venue_max), mode=self.mode,
                              live_ok=(self.mode == "live"))

    # ------------------------------------------------------------------ funding
    async def _poll_funding(self) -> None:
        """Both venues fund hourly. TxFlow publishes percent per hour (activeAssetCtx nodeCtx.funding); Lighter
        percent per hour (market_stats current_funding_rate, on the feed already); Hyperliquid a fraction."""
        from .txflow_marketdata import TxRest
        tx_env = get_env(self.cfg["env"])
        ids = {s: str(sp.market_id) for s, sp in self.ctl.tx.specs.items()}
        poll = float(self.cfg["dn"]["funding"]["poll_s"])
        hl_rest = HlRest(get_hl_env(self.cfg["dn"]["hedge_env"]).rest) if self.venue == "hyperliquid" else None
        async with TxRest(tx_env.rest) as txr:
            if hl_rest is not None:
                await hl_rest.__aenter__()
            try:
                while True:
                    try:
                        if self.primary == "dydx":
                            from .dydx import DydxRest, ticker
                            async with DydxRest(self.denv) as dr:
                                for s in ids:
                                    m = (await dr.markets(s)).get(ticker(s)) or {}
                                    if m.get("oraclePrice") not in (None, ""):
                                        self.tx_feed.oracle[s] = (float(m["oraclePrice"]), time.time())
                                    f = m.get("nextFundingRate")
                                    if f not in (None, ""):
                                        self.fb.update(TX, s, float(f) * 100.0)  # dYdX: a fraction per hour
                        for s, i in ids.items():
                            if self.primary == "dydx":
                                break
                            d = await txr.info({"type": "activeAssetCtx", "coin": i})
                            f = (d.get("nodeCtx") or {}).get("funding")
                            if f not in (None, ""):
                                self.fb.update(TX, s, float(f))                  # percent per hour
                        if hl_rest is None:
                            now = time.time()
                            for s in ids:
                                st = self.hl_feed.stats.get(s) or {}
                                # the feed replaces the dict on every market_stats message: one that stays the same
                                # object is stale, and is not re-stamped as fresh (funding-stale trips; audit 5, L7)
                                seen = self._stats_seen.get(s)
                                if seen is None or seen[0] != id(st):
                                    self._stats_seen[s] = (id(st), now)
                                elif now - seen[1] > float(self.cfg["dn"]["funding"]["stale_s"]):
                                    continue
                                f = st.get("current_funding_rate")
                                if f not in (None, ""):
                                    self.fb.update(HEDGE, s, float(f))           # Lighter: percent per hour
                        else:
                            meta, ctx = await hl_rest.info({"type": "metaAndAssetCtxs"})
                            for j, a in enumerate(meta.get("universe", [])):
                                if a.get("name") in ids and ctx[j].get("funding") not in (None, ""):
                                    self.fb.update(HEDGE, a["name"], float(ctx[j]["funding"]) * 100.0)  # fraction
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:  # noqa: BLE001 - the controller treats stale funding as a blocker
                        log.warning("funding poll failed: %s", e)
                    await asyncio.sleep(poll)
            finally:
                if hl_rest is not None:
                    await hl_rest.__aexit__(None, None, None)

    # ------------------------------------------------------------------ run
    async def run(self, hours: float | None = None) -> None:
        await self.build()
        alerts.configure("dn", self.channel, self.mode)
        awake.hold()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stop_event.set)
            except (NotImplementedError, RuntimeError):
                pass
        self.tasks = [asyncio.create_task(self.tx_feed.run(), name="feed-txflow"),
                      asyncio.create_task(self.hl_feed.run(), name="feed-hedge")]
        if not (await self.tx_feed.wait_ready(40.0) and await self.hl_feed.wait_ready(40.0)):
            raise EnvError("order books did not arrive within 40 s on both venues; check connectivity")
        await self._seed_carry()
        self.tasks.append(asyncio.create_task(self._poll_funding(), name="funding"))
        for _ in range(100):
            if all(self.fb.carry(s) is not None for s in self.cfg["markets"]):
                break
            await asyncio.sleep(0.2)
        self.ctl.sync_plans_to_positions()
        self.ctl.on_gap_reseed = self._reseed_carry
        log.info("pair ready: %s on %s + %s (%s)", self.cfg["markets"], self.cfg["env"],
                 self.cfg["dn"]["hedge_env"], self.mode)
        self.tasks.append(asyncio.create_task(self.ctl.run(), name="engine-dn"))
        self.tasks.append(asyncio.create_task(DnConsole(read_stdin=True).run(self), name="console"))
        self.tasks.append(asyncio.create_task(self._summary_loop(), name="summary"))
        deadline = time.time() + hours * 3600 if hours else None
        try:
            while not self.stop_event.is_set():
                await asyncio.sleep(0.5)
                if deadline and time.time() >= deadline:
                    log.info("requested run length reached; stopping")
                    break
                if self.ctl.flatten_done:
                    log.info("FLATTEN done: both legs flat; exiting 0")
                    self.exit_code = 0
                    break
                bad = [t for t in self.tasks if t.done() and t.get_name().startswith(("feed", "engine", "funding"))]
                if bad:
                    for t in bad:
                        log.error("task %s ended: %r", t.get_name(), t.exception() if not t.cancelled() else "cancelled")
                    self.exit_code = 1
                    break
        finally:
            await self.shutdown()

    async def _reseed_carry(self, gap_s: float) -> None:
        """After a long stall (dn.stall.reseed_after_h): start the carry EMAs again from settled history. Only where a
        history source exists (dYdX primary + Lighter hedge); elsewhere the EMA is kept, and FundingBook caps what any
        one poll can move it, so a 40 h sleep no longer jumps it."""
        self.journal.write("carry-reseed", gap_s=round(gap_s))
        await self._seed_carry(force=True)

    async def _seed_carry(self, force: bool = False) -> None:
        """dn.carry.seed_h (dYdX primary, Lighter hedge): start the carry EMAs from that many hours of settled
        hourly funding (dYdX historicalFunding, Lighter /api/v1/fundings), so the trailing mean exists from the
        first minute instead of from one poll (audit 8, M4). A market restored from the state file keeps its EMA.
        Best effort: a failed read leaves the EMAs to start from the first poll, as before, and says so."""
        h = int(float(self.cfg["dn"]["carry"].get("seed_h") or 0))
        if not h or self.primary != "dydx" or self.venue != "lighter":
            return
        from .dydx import DydxRest
        now = time.time()
        since = (int(now // 3600) - h) * 3600
        env = get_env(self.cfg["dn"]["hedge_env"])
        for s in self.cfg["markets"]:
            if self.fb.carry(s) is not None and not force:
                continue
            try:
                async with DydxRest(self.denv) as dr:
                    dy = await dr.funding_history(s, since)
                async with Rest(env.rest) as rest:
                    r = await rest.get("/api/v1/fundings", {"market_id": self.hl_feed.specs[s].market_id,
                                                            "resolution": "1h", "start_timestamp": since,
                                                            "end_timestamp": int(now), "count_back": min(750, h + 2)})
                li = {int(round(int(x["timestamp"]) / 3600.0)) * 3600:
                      (1.0 if x.get("direction") == "long" else -1.0) * float(x["rate"])   # PERCENT/h magnitude
                      for x in r.get("fundings") or []}
                rows = [(t, li[t] - dy[t]) for t in sorted(set(dy) & set(li))]     # carry = hedge - primary
                if force and rows:
                    self.fb.forget(s)                  # only once the history is in hand: a failed read keeps the EMA
                self.fb.seed(s, rows)
                self.journal.write("carry-seed", sym=s, hours=len(rows), dydx_hours=len(dy), hedge_hours=len(li),
                                   carry_ema=self.fb.carry(s), carry_exit=self.fb.carry_exit(s),
                                   mean=sum(c for _, c in rows) / len(rows) if rows else None)
                log.info("carry seeded for %s from %d h of settled funding: EMA %.5f %%/h", s, len(rows),
                         self.fb.carry(s) or 0.0)
            except Exception as e:  # noqa: BLE001 - the poll starts the EMA instead
                self.journal.write("carry-seed-failed", sym=s, error=repr(e))
                log.warning("carry history for %s unavailable (%r): the EMA starts from the first poll", s, e)

    async def _summary_loop(self) -> None:
        from .strategies.dn_report import write_summary
        while True:
            await asyncio.sleep(60)
            try:
                write_summary(self)
            except Exception:  # noqa: BLE001
                log.exception("summary failed")

    async def shutdown(self) -> None:
        """Cancel every resting order on both venues; positions stay (they are hedged) and say so."""
        log.info("shutting down")
        awake.release()
        if self.ctl is not None:
            clean = self.exit_code == 0 and self.ctl.fatal is None and not self.ctl.flatten_done
            self.ctl.request_stop()
            try:
                if clean and self.cfg["dn"]["exit"]["flatten_on_exit"]:
                    # a CLEAN exit only (run length, SIGINT/SIGTERM); a crash or FATAL restart never flattens
                    ok = await self.ctl.flatten_now("flatten_on_exit",
                                                    float(self.cfg["dn"]["exit"]["flatten_timeout_s"]))
                    log.warning("flatten on exit: %s", "both legs flat" if ok else "NOT flat: positions stay open")
                await self.ctl.cancel_all("shutdown")
                await self.ctl.drain(5.0)                  # fills that land while the cancels travel get hedged
                if any(o.status != "cancelling" for l in (self.ctl.tx, self.ctl.hl) for o in l.exchange.live_orders()):
                    await self.ctl.cancel_all("shutdown, after the drain")    # nothing rests behind us (audit-4 M2)
                for s in self.cfg["markets"]:
                    t, h = self.ctl.tx.exchange.pos_units(s), self.ctl.hl.exchange.pos_units(s)
                    if t or h:
                        log.warning("shutdown: %s stays open: txflow %+.6f, hedge %+.6f (net %+.6f)", s, t, h, t + h)
                from .strategies.dn_report import write_summary
                write_summary(self)
            except Exception:  # noqa: BLE001
                log.exception("shutdown cancel")
            self.ctl.save_state()
        for f in (getattr(self, "tx_feed", None), getattr(self, "hl_feed", None)):
            if f is not None:
                f.stop()
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for fn in self.extra_stoppers:
            try:
                r = fn()
                if asyncio.iscoroutine(r):
                    await r
            except Exception:  # noqa: BLE001
                log.exception("stopper")
        try:
            alerts.flush(3.0)
        except Exception:  # noqa: BLE001
            log.exception("alerts.flush")
        self.journal.close()


# ---------------------------------------------------------------------------------------------- console

HELP = """pair bot commands (python -m lbot.ctl --to dn-<mode> <command>):
  status        one status line
  pos           both legs, net delta, naked USD, liquidation distance
  orders        resting / in-flight orders on both venues
  plan          targets, carry, basis
  ledger        this epoch's points inputs and costs
  risk          halts, pair day P&L, vetoes per leg
  kill | pause  cancel resting orders, keep the hedged positions, keep hedging
  exit          orderly exit: maker orders down to flat, hedges follow (until `resume`)
  flatten       urgent pairwise exit: reduce-only IOCs on TxFlow, hedges follow
  resume        clear pause / exit / flatten (not the daily-loss halt, not STOP)
  market off|on <SYM>   stop / restart one market (off = exit it)
  rebase <USD>  after YOU moved collateral in (+) or out (-): today's pair start equity moves by that amount
                (moving money BETWEEN the venues: `rebase -X` before sending, `rebase +X` once it arrived)
  tuning        loop 1 (cost self-tuning): knobs, bounds, samples, last changes
  revert-tuning put every tuned knob back to its config value
The STOP file in the bot folder cancels every resting order on both venues and sends nothing else.
The FLATTEN file in the bot folder (it beats STOP) cancels everything, closes BOTH legs together, writes
logs/flattened-<channel>.json once both are flat and exits 0; it never exits with a position open. A venue down: it keeps
the pair hedged and alerts. Removed before flat: the bot stays paused (`resume`)."""


async def handle(app: DnApp, line: str) -> str:
    c = app.ctl
    parts = line.split()
    if not parts or c is None:
        return "" if not parts else "not ready"
    cmd, args = parts[0].lower(), parts[1:]
    pr = c.pair_risk
    if cmd in ("help", "?"):
        return HELP
    if cmd == "status":
        return c.status_line()
    if cmd == "pos":
        return c.pos_text()
    if cmd == "orders":
        return c.orders_text()
    if cmd == "plan":
        return c.plan_text()
    if cmd == "ledger":
        return "\n".join(f"  {k}: {v}" for k, v in c.ledger.as_dict().items())
    if cmd == "risk":
        eq = c.pair_equity()
        h = pr.halted()
        return (f"halted: {h[0] if h else 'no'}\npair day pnl: {pr.day_pnl(eq)} (limit -{pr.p['daily_loss_usd']})\n"
                f"start equity: {pr.start_equity}  pair equity: {eq}\nloss_halt={pr.loss_halt} paused={pr.paused} "
                f"stop_file={pr.stop_file()} cooldown_until={c.cooldown_until:.0f} delever={c.delever} collateral={c.collateral}\n"
                f"vetoes txflow: {c.tx.risk.vetoes}\nvetoes hedge: {c.hl.risk.vetoes}")
    if cmd in ("kill", "pause"):
        pr.paused, pr.flatten = "killed from console", False
        c.save_state()
        return "paused: resting TxFlow orders are cancelled on the next tick; positions and hedging stay"
    if cmd == "exit":
        c.exit_all = True
        c.save_state()
        return "exit: maker orders take every market to flat; hedges follow (`resume` to trade again)"
    if cmd == "flatten":
        pr.paused, pr.flatten = "flatten from console", True
        c.save_state()
        return "flatten: reduce-only IOCs on TxFlow from the next tick, hedges follow (watch `pos`)"
    if cmd == "resume":
        return c.resume()
    if cmd == "tuning":
        return c.tuner.text()
    if cmd == "revert-tuning":
        return c.tuner.revert()
    if cmd == "market" and len(args) == 2 and args[0].lower() in ("on", "off"):
        sym = args[1].upper()
        if sym not in c.plans:
            return f"unknown market {sym}; have {sorted(c.plans)}"
        if args[0].lower() == "off":
            c.disabled.add(sym)
            c.save_state()
            return f"{sym} OFF: exits to flat with maker orders"
        c.disabled.discard(sym)
        c.save_state()
        return f"{sym} ON"
    if cmd == "rebase":
        try:
            amount = float(args[0]) if args else None
        except ValueError:
            amount = None
        msg = pr.rebase(amount)
        if msg.startswith("day start equity") and amount is not None and c.ledger.start_equity is not None:
            c.ledger.start_equity += amount             # the weekly scorecard's P&L ignores transfers too
        return msg
    return "unknown command; type help"


class DnConsole(Console):
    """The core console's stdin + file channel, with the pair's command set."""

    @staticmethod
    async def _file_one(app, line: str, rep: Path) -> None:
        from .console import TAG
        tag = "-"
        if line.startswith("@") and " " in line:
            head, rest = line[1:].split(" ", 1)
            if TAG.fullmatch(head):
                tag, line = head, rest.strip()
        if not line:
            return
        log.warning("console (file) command: %s", line)
        app.journal.write("console", source="file", line=line)
        try:
            out = await handle(app, line)
        except Exception as e:  # noqa: BLE001
            out = f"error: {e}"
        try:
            with open(rep, "a", encoding="utf-8", newline="\n") as f:
                f.write(f"<<{tag}>>\n{core.scrub(out or '(no output)')}\n<<end {tag}>>\n")
        except OSError:
            log.exception("console reply not written")

    @staticmethod
    async def _one(app, line: str) -> None:
        try:
            out = await handle(app, line)
        except Exception as e:  # noqa: BLE001
            out = f"error: {e}"
        if out:
            print(core.scrub(out), flush=True)
