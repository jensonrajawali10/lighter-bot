"""dYdX credentials: the owner's PUBLIC address plus a TRADER key that an authenticator limits to place/cancel.

.env names:
  DYDX_ENV                  dydx | dydx_testnet
  DYDX_ADDRESS              the owner's dydx1... address (public)
  DYDX_SUBACCOUNT           subaccount number, default 0
  DYDX_TRADER_PRIVATE_KEY   hex secp256k1 key of the TRADER (never the owner's)
  DYDX_AUTHENTICATOR_ID     the id the chain gave the trader's authenticator (owner registered it)

The bot refuses to start when anything that could withdraw sits next to it: a mnemonic or seed under any name, a
12/24-word phrase under any name, or an owner/wallet private key by name. The owner's key never touches this machine.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from dotenv import dotenv_values

from .config import ConfigError, SecretFilter
from .dydx import DYDX_ENVS
from .envs import EnvError

ENV_NAMES = ("DYDX_ENV", "DYDX_ADDRESS", "DYDX_SUBACCOUNT", "DYDX_TRADER_PRIVATE_KEY", "DYDX_AUTHENTICATOR_ID")
TRADER_KEY_NAME = "DYDX_TRADER_PRIVATE_KEY"
# names that mean a key able to move funds, the trader key's own name exempt
_OWNER_KEY = re.compile(r"MNEMONIC|SEED|PASSPHRASE|^DYDX_(PRIVATE_?KEY|PK|SECRET\w*|(OWNER|WALLET|MASTER)_?(PRIVATE_?KEY|PK|KEY|SECRET\w*))$"
                        r"|^(OWNER|WALLET|MASTER)_?(PRIVATE_?KEY|PK|KEY)$", re.I)
_PHRASE = re.compile(r"^([a-z]{3,10}\s+){11}[a-z]{3,10}(\s+[a-z]{3,10}){0,12}$")
_ADDR = re.compile(r"^dydx1[02-9ac-hj-np-z]{38}$")
_HEX = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")


class DydxCreds:
    __slots__ = ("env", "address", "subaccount", "_pk", "authenticator_id")

    def __init__(self, env: str, address: str, subaccount: int, trader_private_key: str, authenticator_id: int):
        self.env, self.address, self.subaccount = env, address, subaccount
        self._pk, self.authenticator_id = trader_private_key, authenticator_id

    def private_key(self) -> str:
        return self._pk

    def register_secret(self) -> None:
        SecretFilter.register(self._pk)

    def __repr__(self) -> str:
        return (f"DydxCreds(env={self.env!r}, address={self.address!r}, subaccount={self.subaccount}, "
                f"authenticator_id={self.authenticator_id}, trader_key=<hidden>)")

    __str__ = __repr__


_WORDS: set | None = None


def _bip39_words() -> set:
    """The BIP39 English list that ships offline inside the installed eth_account package (no network). If it cannot be
    loaded the scan falls back to the strict shape check (any 12+ lowercase word run), which can only over-refuse."""
    global _WORDS
    if _WORDS is None:
        try:
            import importlib.resources as r
            _WORDS = set((r.files("eth_account.hdaccount") / "wordlist" / "english.txt").read_text(
                encoding="utf-8").split())
            if len(_WORDS) != 2048:
                _WORDS = set()
        except Exception:  # noqa: BLE001
            _WORDS = set()
    return _WORDS


def _has_phrase(text: str) -> bool:
    """A run of 12+ consecutive BIP39 words (a plain English comment has non-BIP39 words in it, 'the' among them)."""
    toks = re.findall(r"[a-z]+", text.lower())
    words = _bip39_words()
    if not words:
        return bool(_PHRASE.match(" ".join(toks)))
    run = 0
    for t in toks:
        run = run + 1 if t in words else 0
        if run >= 12:
            return True
    return False


_RAW_HEX = re.compile(r"(?<![0-9a-fA-F])(0x)?[0-9a-fA-F]{64}(?![0-9a-fA-F])")


def raw_secret_lines(text: str, exempt_keys: frozenset | set = frozenset()) -> list[int]:
    """1-based numbers of lines of the RAW file that hold a 12+ word phrase or a raw 64-hex key, comments and
    bare (no '=') lines included: dotenv parses those as {text: None}, so a value-only check never sees them. A live
    `NAME=value` line whose NAME is in exempt_keys (the bot's own trading keys) is skipped. Never returns the match."""
    bad = []
    for n, line in enumerate(text.splitlines(), 1):
        raw = line.strip()
        body = re.sub(r"^(#+\s*)?(export\s+)?", "", raw).strip()
        name, _, val = body.partition("=")
        if raw and not raw.startswith("#") and "=" in body and name.strip() in exempt_keys:
            continue
        cand = [body, val.strip().strip("'\"")]
        if any(_RAW_HEX.search(c) for c in cand) or any(_has_phrase(c) for c in cand if c):
            bad.append(n)
    return bad


def check_raw_env_text(path: Path, exempt_keys=frozenset()) -> None:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    lines = raw_secret_lines(text, exempt_keys)
    if lines:
        raise EnvError(f".env lines {', '.join(map(str, lines[:10]))} hold a seed phrase or a raw private key "
                       "(comments and bare lines count): the bot takes trading keys only, a TRADE-ONLY key, never a "
                       "wallet key or seed. Remove them from this machine's bot folder")


def check_no_owner_key(values: dict[str, str | None], where: str = ".env") -> None:
    """Refuse a mnemonic, a seed phrase (by name or as a 12+ word value) or an owner private key."""
    bad = []
    for k, v in values.items():
        v = (v or "").strip()
        if k == TRADER_KEY_NAME:
            continue
        if _OWNER_KEY.search(k or "") and v:
            bad.append(k)
        elif _PHRASE.match(re.sub(r"[,;\s]+", " ", v).strip().lower()):
            bad.append(k)
        elif (k or "").upper().startswith("DYDX") and _HEX.match(v):
            bad.append(k)                                     # a raw key under a DYDX name the bot does not read
    if bad:
        raise EnvError(f"{where} carries {', '.join(sorted(bad))}: the dYdX bot may hold only a TRADE-ONLY key "
                       f"({TRADER_KEY_NAME}), never a mnemonic, seed phrase or owner key (it could withdraw). "
                       "Remove it from this machine")


def load_dydx_creds(root: Path | None = None, environ: dict | None = None) -> DydxCreds:
    """From <root>/.env (and the process environment for the same names). Registers the trader key with the log filter."""
    vals = dict(dotenv_values(Path(root) / ".env")) if root is not None else {}
    env_vars = dict(os.environ if environ is None else environ)
    if root is not None:
        check_raw_env_text(Path(root) / ".env", {TRADER_KEY_NAME})
    check_no_owner_key(vals, ".env")
    check_no_owner_key({k: v for k, v in env_vars.items() if k.upper().startswith(("DYDX", "MNEMONIC", "SEED"))},
                       "the environment")
    g = lambda n: (vals.get(n) or env_vars.get(n) or "").strip()      # noqa: E731
    env, addr, key, aid = g("DYDX_ENV"), g("DYDX_ADDRESS"), g(TRADER_KEY_NAME), g("DYDX_AUTHENTICATOR_ID")
    sub = g("DYDX_SUBACCOUNT") or "0"
    if not (env and addr and key and aid):
        raise ConfigError("missing dYdX credentials: .env needs DYDX_ENV, DYDX_ADDRESS, DYDX_TRADER_PRIVATE_KEY and "
                          "DYDX_AUTHENTICATOR_ID (docs/dydx-adapter.md)")
    if env not in DYDX_ENVS:
        raise ConfigError(f"DYDX_ENV={env!r} is not a dYdX env ({' | '.join(sorted(DYDX_ENVS))})")
    if not _ADDR.match(addr):
        raise ConfigError("DYDX_ADDRESS must be the owner's dydx1... address (public), not a key")
    if not _HEX.match(key):
        raise ConfigError("DYDX_TRADER_PRIVATE_KEY must be a 32-byte hex key")
    if not (sub.isdigit() and 0 <= int(sub) <= 127) or not aid.isdigit():
        raise ConfigError("DYDX_SUBACCOUNT must be 0..127 and DYDX_AUTHENTICATOR_ID a number")
    c = DydxCreds(env, addr, int(sub), key[2:] if key.startswith("0x") else key, int(aid))
    c.register_secret()
    return c
