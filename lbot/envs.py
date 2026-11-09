"""The exchanges the bot can talk to (four Lighter, two TxFlow), with everything that must travel
together: base URL, WebSocket URL, signing chain id, venue, fees, and whether orders there cost real money.

Lighter on Robinhood Chain is a SEPARATE exchange from Lighter mainnet (own accounts, keys, market
ids, collateral). Its testnet shares chain id 300 with the mainnet testnet, so the chain id alone
cannot tell the two apart: `sentinel` market ids (read from orderBookDetails at startup) do.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Env:
    name: str
    rest: str
    ws: str
    chain_id: int
    real_money: bool
    collateral: str
    sentinel: dict          # symbol -> market_id that MUST match orderBookDetails, or we refuse to run
    maker_delay_ms: int     # Standard-tier post-only delay (docs: mainnet 0, RH 200)
    cancel_delay_ms: int
    taker_delay_ms: int
    venue: str = "lighter"          # lighter | txflow: selects feed, spec loader and order adapter
    eip712_name: str = ""           # TxFlow signing domain name (a testnet signature cannot replay on mainnet)
    maker_fee_bps: float = 0.0      # our tier's fees (Lighter Standard 0/0; TxFlow VIP0 1.5/4.5)
    taker_fee_bps: float = 0.0


ENVS: dict[str, Env] = {
    "testnet": Env("testnet", "https://testnet.zklighter.elliot.ai",
                   "wss://testnet.zklighter.elliot.ai/stream", 300, False, "USDC",
                   {"ETH": 4095, "BTC": 4096, "SOL": 4097}, 0, 300, 300),
    "rh_testnet": Env("rh_testnet", "https://api.rh-testnet.lighter.xyz",
                      "wss://api.rh-testnet.lighter.xyz/stream", 300, False, "USDG",
                      {"ETH": 4095, "BTC": 4096, "SOL": 4097}, 200, 200, 300),
    "rh": Env("rh", "https://api.rh.lighter.xyz", "wss://api.rh.lighter.xyz/stream",
              466324, True, "USDG", {"ETH": 0, "BTC": 1, "SOL": 3}, 200, 200, 300),
    "mainnet": Env("mainnet", "https://mainnet.zklighter.elliot.ai",
                   "wss://mainnet.zklighter.elliot.ai/stream", 304, True, "USDC",
                   {"ETH": 0, "BTC": 1, "SOL": 2}, 0, 300, 300),
    # TxFlow: its own L1. Same instrument ids on both networks, so the EIP-712 domain (name + chain id),
    # not the market ids, keeps them apart. Latencies are an estimate (BFT block, not a speed bump).
    "txflow_testnet": Env("txflow_testnet", "https://rpc.txflow-testnet.xyz", "wss://rpc.txflow-testnet.xyz/ws",
                          2511, False, "USDC", {"BTC": 1, "ETH": 2, "SOL": 13}, 300, 300, 300,
                          venue="txflow", eip712_name="TxFlow-Testnet", maker_fee_bps=1.5, taker_fee_bps=4.5),
    "txflow": Env("txflow", "https://rpc.txflow.com", "wss://rpc.txflow.com/ws",
                  869, True, "USDC", {"BTC": 1, "ETH": 2, "SOL": 13}, 300, 300, 300,
                  venue="txflow", eip712_name="TxFlow-Mainnet", maker_fee_bps=1.5, taker_fee_bps=4.5),
}

REAL_ENVS = frozenset(n for n, e in ENVS.items() if e.real_money)
TEST_ENVS = frozenset(n for n, e in ENVS.items() if not e.real_money)


class EnvError(Exception):
    """Config, credentials and exchange do not agree: refuse to start."""


class ConnectivityError(Exception):
    """A transient failure to reach the venues at start (order books never arrived). NOT a config/key problem:
    the process exits 1, so a supervisor restarts it instead of treating it as exit 2 and giving up."""


def get_env(name: str) -> Env:
    try:
        return ENVS[name]
    except KeyError:
        raise EnvError(f"unknown env {name!r}; choose one of {sorted(ENVS)}") from None


def check_sentinels(env: Env, details: list[dict]) -> None:
    """Every sentinel symbol must exist with exactly the expected market id on this exchange."""
    by_sym = {d.get("symbol"): d for d in details if d.get("market_type", "perp") == "perp"}
    if env.venue == "txflow":                       # perpMeta rows: name BTC-USDC, index
        by_sym = {d.get("baseCurrency"): {"market_id": d.get("index"), **d} for d in details
                  if str(d.get("name", "")).endswith("-USDC")}
    for sym, want in env.sentinel.items():
        d = by_sym.get(sym)
        if d is None:
            raise EnvError(f"{env.name}: sentinel market {sym} not listed; is this really {env.name}?")
        if int(d["market_id"]) != want:
            raise EnvError(f"{env.name}: {sym} has market_id {d['market_id']}, expected {want}; "
                           f"this is not the {env.name} exchange")
