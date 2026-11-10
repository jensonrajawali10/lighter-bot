"""Config: secrets from .env, everything else from config.yaml (deep-merged over DEFAULTS).

Live trading sits behind TWO deliberately separate keys: `live: true` in config.yaml AND the
`--live` command-line flag (see check_live_gate). Neither alone is enough.
"""
from __future__ import annotations

import copy
import re
import logging
import os
from pathlib import Path

import yaml
from dotenv import dotenv_values

from .envs import ENVS, REAL_ENVS, TEST_ENVS, EnvError, get_env
from .volguard import DEFAULTS as VOLGUARD_DEFAULTS

ROOT = Path(__file__).resolve().parent.parent
MODES = ("paper", "testnet", "live")

DEFAULTS: dict = {
    "mode": "paper",               # paper | testnet | live (the CLI --mode overrides)
    "live": False,                 # key 1 of 2 for real money; key 2 is the --live flag
    "env": "rh",                   # exchange to trade (testnet/live) or to read (paper)
    "markets": ["BTC", "ETH", "SOL"],
    "capital_usd": 500.0,          # the pilot cap; every limit below is sized against this
    "tick_ms": 200,                # strategy evaluation period per market
    "ref": {
        "sources": ["binance", "hyperliquid"],   # order matters in mode `first`
        "mode": "first",           # first: Binance prices, Hyperliquid cross-checks (its bbo stream is too
                                   # slow to lead: lead-lag study in docs/design.md); mean: average both
        "max_age_s": 3.0,          # a source silent this long is dropped
        "max_div_bps": 12.0,       # two live sources further apart than this: stop quoting
        "basis_tau_s": 120.0,      # EMA time constant of lighter_mid / reference_mid
        "basis_max_bps": 60.0,     # |basis| beyond this: the reference is not usable
        "symbols": {
            "BTC": {"binance": "BTCUSDT", "hyperliquid": "BTC"},
            "ETH": {"binance": "ETHUSDT", "hyperliquid": "ETH"},
            "SOL": {"binance": "SOLUSDT", "hyperliquid": "SOL"},
            "LIT": {"binance": "LITUSDT", "hyperliquid": "LIT"},           # Lighter's own token
            "LIT/USDC": {"binance": "LITUSDT", "hyperliquid": "LIT"},      # Lighter spot, same reference
        },
    },
    "quote": {
        "half_spread_bps": 4.0,    # distance of each quote from the skewed fair price
        "min_edge_bps": 1.5,       # never closer to fair than this, whatever else is added
        "vol_mult": 0.0,           # extra half-spread = vol_mult x 1-minute stdev of fair moves (bps)
        "vol_window_s": 60.0,
        "skew_bps": 5.0,           # fair shifted this far (against inventory) at full soft inventory
        "size_usd": 80.0,          # notional of each resting quote
        "size_min_frac": 0.25,     # the side that adds inventory shrinks to this share of size_usd
        "reprice_bps": 0.8,        # follow fair when it moved this far TOWARD the quote (edge lost) ...
        "reprice_frac": 0.4,       # ... or this share of the half-spread, whichever is larger
        "reprice_far_bps": 3.0,    # follow it when it moved this far AWAY (only fill chance lost) ...
        "reprice_far_frac": 1.0,   # ... or this share of the half-spread, whichever is larger
        "min_rest_s": 2.0,         # least time between modifications of one order
        "max_order_age_s": 240.0,  # refresh an order this old even if the price is right
        "order_expiry_s": 900.0,   # exchange-side expiry on every order: the bot's dead-man switch
        "fast_move_bps": 0.0,      # 0 = off. Reference moved this far within fast_window_s: pull that side
        "fast_window_s": 0.3,
        "fast_hold_s": 1.5,
        "flow_k": 0.0,             # 0 = off. Lighter tape: signed 1 s flow beyond flow_k x its recent typical
        "flow_window_s": 1.0,      #   size (and >= flow_min_usd) pulls the side the flow is running into
        "flow_min_usd": 1500.0,
        "flow_hold_s": 2.0,
        "post_fill_bps": 0.0,      # 0 = off. After a fill, that side quotes this much wider ...
        "post_fill_s": 3.0,        # ... for this long (fills cluster in runs)
        "pull_move_bps": 4.0,      # reference jumped this far ...
        "pull_window_s": 1.0,      # ... within this window: pull the quote on the side it moves toward
        "pull_hold_s": 3.0,        # and stay out this long
        "half_spread_scale": {"BTC": 1.0, "ETH": 1.1, "SOL": 1.4},   # wider on thinner, jumpier books
        "by_market": {},           # per-market overrides of anything above
    },
    "risk": {
        "leverage_cap": 2.0,       # hard ceiling 3.0 (design.md)
        "max_inventory_usd": 200.0,   # |net position| per market
        "max_gross_usd": 400.0,       # sum of |net positions|
        "max_order_usd": 150.0,       # one order
        "soft_inv_frac": 0.5,         # skew / shrink starts here, adding side stops at 1.0
        "daily_loss_usd": 15.0,       # realised + unrealised since 00:00 UTC; halt + cancel (+ flatten)
        "loss_confirm_s": 20.0,       # the loss must hold this long, on trusted marks, before the halt fires
        "blind_alert_s": 30.0,        # a market with a position/orders and no trusted book this long: crit alert, unhealthy
                                      # heartbeat, REST mark for equity and the loss check
        "blind_flatten_s": 300.0,     # ... this long (testnet/live): flatten it with a reduce-only IOC off the REST mark
        "flatten_on_loss_halt": True,
        "min_liq_distance_pct": 20.0,
        "book_stale_s": 5.0,
        "max_spread_bps": 25.0,       # Lighter spread wider than this: pause that market
        "max_dev_bps": 60.0,          # an order priced further than this from fair is refused
        "rate_breaches_halt": 3,      # 429/405 answers inside 10 minutes before the bot halts
        "kill_file": "STOP",          # cancel everything, keep positions, exit 0
        "flatten_file": "FLATTEN",    # flatten-only: cancel, close every position reduce-only, marker, exit 0
        "unwind": {"enabled": True, "trigger_frac": 0.9, "target_frac": 0.5, "max_slippage_bps": 10.0},
    },
    "limits": {
        "tier": "standard",        # Lighter account tier: standard (60 req/min, 0/0 fees) | premium (0.4/2.8 bps, no
                                   # maker delay, needed for the Liquidity Partner Program; the docs give Plus/Premium
                                   # 4,000 sendTx/min). Outside paper, premium needs premium_confirmed: true
        "premium_confirmed": False,
        "count": "tx",             # tx: every transaction in a sendTxBatch spends one unit (conservative until
                                   # testnet shows a batch counts once); request: one unit per HTTP request
        "requests_per_min": 60,    # Standard tier: ONE budget for every REST call incl. sendTx
        "reserve": 12,             # held back for cancels, kill, reconcile
        "reconcile_s": 60.0,
        "min_batch_gap_s": 2.0,    # routine order batches at most this often (urgent ones bypass)
    },
    "paper": {
        "tag": None,               # set to run several paper bots on one env: logs/paper-<env>-<tag>, own mutex
        "lpp_markets": [],         # journal LPP book snapshots (about once a minute) for these markets
        "latency_place_ms": None,  # None = the env's Standard-tier delay + 100 ms network
        "latency_cancel_ms": None,
        "fee_bps": None,           # maker fee; None = the env's (Lighter Standard 0, TxFlow VIP0 1.5)
        "taker_fee_bps": None,     # None = the env's (Lighter Standard 0, TxFlow VIP0 4.5)
        "variants": [],            # [{name:, quote:{...}, risk:{...}}] run side by side on one feed
        "mark_outs_s": [1, 5, 30],
        "readonly_ws": True,       # wss://...?readonly=true : market data only, for restricted regions
    },
    # exit: what a CLEAN exit (deadline reached, `ctl exit`) and the FLATTEN kill file do. A crash, SIGINT or
    # SIGTERM never flattens: the restarted bot adopts the venue's positions.
    "exit": {
        "flatten_on_exit": None,   # None = true for testnet/live, false for paper
        "flatten_timeout_s": 120.0,   # flatten not complete this long after it began: crit alert (and, for a
                                      # clean exit, give up and exit non-zero; FLATTEN never gives up)
        "flatten_alert_every_s": 300.0,   # FLATTEN still not flat: repeat the crit alert this often
    },
    "console": {"file": True, "poll_s": 0.1},
    # TxFlow (env txflow / txflow_testnet). Its Terms (3.1(l)) forbid bots without written permission:
    # live mode refuses unless this is true AND permission_reference says where that permission is.
    "txflow": {"bot_permission_confirmed": False, "permission_reference": "", "agent_name": "lbot"},
    # Lighter (mainnet-class envs rh / mainnet): live needs Jenson's own eligibility decision, recorded here, and the
    # account's role: mm (market maker), rh-pair-hedge (TxFlow pair's Lighter-RH hedge), xmr-hedge (XMR pair's hedge)
    "lighter": {"eligibility_confirmed": False, "eligibility_reference": "", "account_allocation": ""},
    "supervisor": {"quiet_s": 300, "restart_s": 30},
    # volatility guard (lbot/volguard.py; numbers chosen in docs/volatility.md): scheduled event blackouts,
    # hour-of-day windows, a 1-minute live filter, and pre-event advice for the pair bot
    "volguard": copy.deepcopy(VOLGUARD_DEFAULTS),
}


class ConfigError(Exception):
    pass


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | os.PathLike | None = None, *, root: Path | None = None) -> dict:
    root = Path(root) if root else ROOT
    cfg_path = Path(path) if path else root / "config.yaml"
    user = {}
    if cfg_path.exists():
        user = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    cfg = _merge(DEFAULTS, user)
    cfg["_root"] = str(root)
    validate(cfg)
    return cfg


def validate(cfg: dict) -> None:
    if cfg["mode"] not in MODES:
        raise ConfigError(f"mode must be one of {MODES}")
    if cfg["env"] not in ENVS:
        raise ConfigError(f"env must be one of {sorted(ENVS)}")
    r = cfg["risk"]
    if not 0 < r["leverage_cap"] <= 3.0:
        raise ConfigError("risk.leverage_cap must be in (0, 3]")
    cap = cfg["capital_usd"]
    if cap <= 0:
        raise ConfigError("capital_usd must be positive")
    if r["max_gross_usd"] > r["leverage_cap"] * cap + 1e-9:
        raise ConfigError(f"risk.max_gross_usd {r['max_gross_usd']} exceeds leverage_cap x capital "
                          f"= {r['leverage_cap'] * cap}")
    if r["max_inventory_usd"] > r["max_gross_usd"]:
        raise ConfigError("risk.max_inventory_usd cannot exceed risk.max_gross_usd")
    if r["daily_loss_usd"] <= 0:
        raise ConfigError("risk.daily_loss_usd must be positive (the loss limit cannot be disabled)")
    if not 0 <= float(r["loss_confirm_s"]) <= 120:
        raise ConfigError("risk.loss_confirm_s must be in [0, 120] s")
    if not 0 < float(r["blind_alert_s"]) <= float(r["blind_flatten_s"]):
        raise ConfigError("risk.blind_alert_s must be > 0 and <= risk.blind_flatten_s")
    ex = cfg["exit"]
    if ex["flatten_on_exit"] is not None and not isinstance(ex["flatten_on_exit"], bool):
        raise ConfigError("exit.flatten_on_exit must be true, false or null (null = on for testnet/live)")
    if not (float(ex["flatten_timeout_s"]) > 0 and float(ex["flatten_alert_every_s"]) > 0):
        raise ConfigError("exit.flatten_timeout_s and exit.flatten_alert_every_s must be positive")
    if not cfg["markets"]:
        raise ConfigError("markets is empty")
    lim = cfg["limits"]
    venue = get_env(cfg["env"]).venue
    tag = cfg["paper"].get("tag")
    if tag is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", str(tag)):
        raise ConfigError("paper.tag must be 1-32 letters, digits, _ or - (it names a folder and a mutex)")
    if lim.get("tier", "standard") not in ("standard", "premium"):
        raise ConfigError("limits.tier must be standard or premium")
    # Lighter Standard 60/min, Premium 4,000 sendTx/min (we stay far below); TxFlow /exchange 10/s per IP
    cap = (4000 if lim.get("tier") == "premium" else 60) if venue == "lighter" else 480
    if not 1 <= lim["requests_per_min"] <= cap:
        raise ConfigError(f"limits.requests_per_min must be 1..{cap} on {venue}")
    if not 0 <= lim["reserve"] < lim["requests_per_min"]:
        raise ConfigError("limits.reserve must be below limits.requests_per_min")
    if lim.get("count", "tx") not in ("tx", "request"):
        raise ConfigError("limits.count must be tx or request")
    if not 330 <= cfg["quote"]["order_expiry_s"] <= 29 * 86400:
        raise ConfigError("quote.order_expiry_s must be 330 s .. 29 days (the venue allows 5 min .. 30 days)")
    for m in cfg["markets"]:
        if m not in cfg["ref"]["symbols"]:
            raise ConfigError(f"no reference symbols configured for {m}")
    for where, v in [("volguard", None)] + [(f"paper variant {x.get('name')}", x) for x in cfg["paper"]["variants"]
                                             if x.get("volguard")]:
        validate_volguard(_merge(cfg["volguard"], (v or {}).get("volguard") or {}), where)


def validate_volguard(vg: dict, where: str = "volguard") -> None:
    lv = vg["live"]
    if not lv["calm_min"] >= 0:
        raise ConfigError(f"{where}.live.calm_min must be >= 0")
    for m, th in (lv.get("by_market") or {}).items():
        if not (float(th.get("max_range_bps", 0)) > 0 and float(th.get("max_jump_bps", 0)) > 0):
            raise ConfigError(f"{where}.live.by_market.{m}: max_range_bps and max_jump_bps must be > 0")
    if not (vg["events"]["before_min"] >= 0 and vg["events"]["after_min"] >= 0):
        raise ConfigError(f"{where}.events: before_min and after_min must be >= 0")
    if not (0 < vg["pair"]["leverage_scale"] <= 1 and 0 < vg["pair"]["adl_scale"] <= 1):
        raise ConfigError(f"{where}.pair: leverage_scale and adl_scale must be in (0, 1] (they only ever tighten)")


# Ceilings a testnet/live config may not exceed (paper is unaffected). They live in code, not in the config
# file: raising one is a code change that gets reviewed. The first real-money pilot sits well inside them.
HARD_CEILINGS: dict[str, float] = {
    "max_inventory_usd": 500.0,
    "max_gross_usd": 1000.0,
    "daily_loss_usd": 50.0,
    "leverage_cap": 3.0,
    "max_order_usd": 250.0,
}


# The loss-protection knobs: a testnet/live config may not loosen them past these (a daily-loss limit that waits
# two minutes, or halts without closing the position, is not a limit). min_liq_distance_pct is a FLOOR.
LOSS_PROTECTION_MAX: dict[str, float] = {"loss_confirm_s": 30.0, "book_stale_s": 10.0, "max_dev_bps": 100.0,
                                          "blind_alert_s": 60.0, "blind_flatten_s": 900.0}
MIN_LIQ_DISTANCE_FLOOR = 10.0


def check_hard_ceilings(cfg: dict, mode: str) -> None:
    """Refuse to start testnet/live with a risk limit above HARD_CEILINGS or a loss-protection knob loosened past
    LOSS_PROTECTION_MAX. Paper is never checked."""
    if mode == "paper":
        return
    r = cfg["risk"]
    over = [f"risk.{k} {r[k]} > {cap:g}" for k, cap in HARD_CEILINGS.items() if float(r[k]) > cap + 1e-9]
    over += [f"risk.{k} {r[k]} > {cap:g}" for k, cap in LOSS_PROTECTION_MAX.items() if float(r[k]) > cap + 1e-9]
    if r.get("flatten_on_loss_halt") is not True:
        over.append("risk.flatten_on_loss_halt must be true (a loss halt must close the position)")
    floor = max(MIN_LIQ_DISTANCE_FLOOR, float(DEFAULTS["risk"]["min_liq_distance_pct"]))
    if float(r["min_liq_distance_pct"]) < floor - 1e-9:
        over.append(f"risk.min_liq_distance_pct {r['min_liq_distance_pct']} < {floor:g}")
    if over:
        raise EnvError(f"{mode} refuses to start: " + "; ".join(over) +
                       " (hard ceilings in lbot/config.py HARD_CEILINGS; paper is not limited)")


def flatten_on_exit(cfg: dict, mode: str) -> bool:
    """exit.flatten_on_exit, defaulting to true for testnet/live and false for paper."""
    v = (cfg.get("exit") or {}).get("flatten_on_exit")
    return (mode != "paper") if v is None else bool(v)


def channel_name(cfg: dict, mode: str) -> str:
    """Log file and console channel of a bot: one per mode, and per data source for paper bots."""
    if mode != "paper":
        return mode
    tag = (cfg.get("paper") or {}).get("tag")
    return f"paper-{cfg['env']}" + (f"-{tag}" if tag else "")


def quote_params(cfg: dict, symbol: str, variant: dict | None = None) -> dict:
    q = copy.deepcopy(cfg["quote"])
    q = _merge(q, (cfg["quote"].get("by_market") or {}).get(symbol, {}))
    if variant:
        q = _merge(q, variant.get("quote", {}))
        q = _merge(q, (variant.get("quote", {}).get("by_market") or {}).get(symbol, {}))
    scale = (q.get("half_spread_scale") or {}).get(symbol, 1.0)
    q["half_spread_bps"] = q["half_spread_bps"] * scale
    q.pop("by_market", None)
    q.pop("half_spread_scale", None)
    return q


def risk_params(cfg: dict, variant: dict | None = None) -> dict:
    return _merge(cfg["risk"], (variant or {}).get("risk", {}))


# ---------------------------------------------------------------------------------------------
# credentials and the live gate

class Creds:
    """API key triple for ONE exchange. The private key never leaves this object: repr and str are
    masked, and register_secrets() teaches the logging filter its value."""
    __slots__ = ("env", "account_index", "api_key_index", "_pk")

    def __init__(self, env: str, account_index: int, api_key_index: int, private_key: str):
        self.env = env
        self.account_index = account_index
        self.api_key_index = api_key_index
        self._pk = private_key

    def private_key(self) -> str:
        return self._pk

    def __repr__(self) -> str:
        return f"Creds(env={self.env!r}, account_index={self.account_index}, " \
               f"api_key_index={self.api_key_index}, private_key=<hidden>)"

    __str__ = __repr__


def load_creds(root: Path | None = None) -> Creds:
    """Read .env WITHOUT touching os.environ (child processes and crash dumps never see the key)."""
    root = Path(root) if root else ROOT
    vals = dotenv_values(root / ".env")
    env = (vals.get("LIGHTER_ENV") or "").strip()
    acct = (vals.get("LIGHTER_ACCOUNT_INDEX") or "").strip()
    kidx = (vals.get("LIGHTER_API_KEY_INDEX") or "").strip()
    pk = (vals.get("LIGHTER_API_PRIVATE_KEY") or "").strip()
    if not (env and acct and kidx and pk):
        raise ConfigError("missing credentials: .env needs LIGHTER_ENV, LIGHTER_ACCOUNT_INDEX, "
                          "LIGHTER_API_KEY_INDEX and LIGHTER_API_PRIVATE_KEY (see .env.example)")
    if env not in ENVS:
        raise ConfigError(f"LIGHTER_ENV={env!r} is not one of {sorted(ENVS)}")
    try:
        acct_i, kidx_i = int(acct), int(kidx)
    except ValueError:
        raise ConfigError("LIGHTER_ACCOUNT_INDEX and LIGHTER_API_KEY_INDEX must be integers") from None
    if not 4 <= kidx_i <= 254:
        raise ConfigError("LIGHTER_API_KEY_INDEX must be 4..254 (0-3 belong to Lighter's own apps)")
    if env in ("rh", "rh_testnet") and kidx_i == 157:
        raise ConfigError("LIGHTER_API_KEY_INDEX 157 is reserved on Lighter-on-Robinhood: pick another (e.g. 5)")
    return Creds(env, acct_i, kidx_i, pk)


def ref_ok(v) -> bool:
    """A reference field counts only when it is a real, non-blank string: str(None) is "None", which would open a
    gate on a blank YAML value."""
    return isinstance(v, str) and bool(v.strip())


def check_lighter_eligibility(cfg: dict, allocation: str) -> None:
    """Live on a Lighter mainnet-class env needs Jenson's OWN recorded reading of Lighter's terms (like TxFlow and
    dYdX) and the account recorded as hosting exactly this strategy (`lighter.account_allocation`)."""
    lt = cfg.get("lighter") or {}
    if lt.get("eligibility_confirmed") is not True or not ref_ok(lt.get("eligibility_reference")):
        raise EnvError("live Lighter trading needs `lighter.eligibility_confirmed: true` and a non-empty "
                       "`lighter.eligibility_reference`: Jenson's own reading of Lighter's terms and restricted regions")
    if lt.get("account_allocation") != allocation:
        raise EnvError(f"live Lighter trading here needs `lighter.account_allocation: {allocation}`: one Lighter "
                       "account hosts one lbot strategy, and Jenson records which")


def check_live_gate(cfg: dict, mode: str, live_flag: bool) -> None:
    """The single choke point deciding whether real orders may EVER be built.

    paper   -> never sends anything.
    testnet -> env must be a test exchange; --live is refused (it would mean the wrong thing).
    live    -> env must be a real-money exchange AND config live: true AND the --live flag.
    Raises EnvError otherwise."""
    env = cfg["env"]
    if mode == "paper":
        return
    if mode == "testnet":
        if env not in TEST_ENVS:
            raise EnvError(f"mode testnet needs env in {sorted(TEST_ENVS)}, config says {env!r}")
        if live_flag:
            raise EnvError("--live is for mode live only; a testnet run must not carry it")
        return
    if mode == "live":
        if env not in REAL_ENVS:
            raise EnvError(f"mode live needs env in {sorted(REAL_ENVS)}, config says {env!r}")
        if not cfg.get("live") is True:
            raise EnvError("live trading is OFF: set `live: true` in config.yaml (key 1 of 2)")
        if not live_flag:
            raise EnvError("live trading is OFF: start with the --live flag (key 2 of 2)")
        if ENVS[env].venue == "txflow":
            tx = cfg.get("txflow") or {}
            if tx.get("bot_permission_confirmed") is not True or not ref_ok(tx.get("permission_reference")):
                raise EnvError("TxFlow live trading needs TxFlow's WRITTEN bot permission (Terms 3.1(l)): set "
                               "txflow.bot_permission_confirmed: true and txflow.permission_reference")
        else:
            check_lighter_eligibility(cfg, "mm")
        return
    raise EnvError(f"unknown mode {mode!r}")


class TxFlowCreds:
    """TxFlow trading credentials: the ACCOUNT address (public) and an AGENT key that can only trade.
    The account's own wallet key is never read by the bot (approveAgent is signed in Jenson's wallet)."""
    __slots__ = ("env", "account", "_agent_pk")

    def __init__(self, env: str, account: str, agent_private_key: str):
        self.env = env
        self.account = account.lower()
        self._agent_pk = agent_private_key

    def private_key(self) -> str:
        return self._agent_pk

    def __repr__(self) -> str:
        return f"TxFlowCreds(env={self.env!r}, account={self.account!r}, agent_key=<hidden>)"

    __str__ = __repr__


def load_txflow_creds(root: Path | None = None) -> TxFlowCreds:
    root = Path(root) if root else ROOT
    vals = dotenv_values(root / ".env")
    env = (vals.get("TXFLOW_ENV") or "").strip()
    acct = (vals.get("TXFLOW_ACCOUNT_ADDRESS") or "").strip()
    pk = (vals.get("TXFLOW_AGENT_PRIVATE_KEY") or "").strip()
    if not (env and acct and pk):
        raise ConfigError("missing TxFlow credentials: .env needs TXFLOW_ENV, TXFLOW_ACCOUNT_ADDRESS and "
                          "TXFLOW_AGENT_PRIVATE_KEY (docs/txflow-setup.md)")
    if env not in ENVS or ENVS[env].venue != "txflow":
        raise ConfigError(f"TXFLOW_ENV={env!r} is not a TxFlow env (txflow_testnet | txflow)")
    if not (acct.startswith("0x") and len(acct) == 42):
        raise ConfigError("TXFLOW_ACCOUNT_ADDRESS must be a 0x address (the account, not the agent)")
    return TxFlowCreds(env, acct, pk)


def check_creds_match(cfg: dict, creds: Creds) -> None:
    if creds.env != cfg["env"]:
        raise EnvError(f".env is for {creds.env!r} but config.yaml env is {cfg['env']!r}: "
                       "credentials from one exchange must never be used on another")


# ---------------------------------------------------------------------------------------------
# keeping secrets out of logs

class SecretFilter(logging.Filter):
    """Replaces any registered secret (and its 0x-stripped form) in every log record."""
    _secrets: set[str] = set()
    _tokens: list[str] = []                     # short-lived auth tokens: only the newest few are kept

    @classmethod
    def register(cls, secret: str) -> None:
        s = secret.strip()
        if len(s) >= 8:
            bare = s[2:] if s.startswith("0x") else s
            for form in (s, bare, "0x" + bare):
                cls._secrets.update((form, form.lower(), form.upper()))   # hex keys show up in either case

    @classmethod
    def register_token(cls, token: str, keep: int = 16) -> None:
        t = token.strip()
        if len(t) < 8 or t in cls._tokens:
            return
        cls._tokens.append(t)
        cls._secrets.add(t)
        while len(cls._tokens) > keep:
            cls._secrets.discard(cls._tokens.pop(0))

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        hit = False
        for s in self._secrets:
            if s in msg:
                msg = msg.replace(s, "<redacted>")
                hit = True
        if hit:
            record.msg, record.args = msg, ()
        if record.exc_info and not record.exc_text:          # tracebacks too (the formatter reuses exc_text)
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = scrub(record.exc_text)
        return True


def install_secret_filter(creds: Creds | None = None) -> None:
    if creds is not None:
        SecretFilter.register(creds.private_key())
    flt = SecretFilter()
    root = logging.getLogger()
    root.addFilter(flt)
    for h in root.handlers:
        h.addFilter(flt)


def scrub(text: str) -> str:
    """Apply the registered secrets to arbitrary text (journal lines, console replies, exceptions)."""
    for s in SecretFilter._secrets:
        if s in text:
            text = text.replace(s, "<redacted>")
    return text
