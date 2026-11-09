"""The ONLY module that imports dydx_v4_client (lazily, inside functions). Everything else talks to the
DydxSigner port, so tests run with a fake and the trader key never travels further than RealDydxSigner.

SUPPLY CHAIN: PyPI dydx-v4-client 1.1.5.post1 was a compromised upload (GHSA-4f84-67cv-qrv3) and PyPI 1.1.6 is not
traceable to the official source, so requirements-dydx.txt installs the client from github.com/dydxprotocol/v4-clients
at commit e761be3e (declares 1.1.5). This module was written against that SOURCE (read on GitHub, not executed);
tests/test_dydx_client_real.py checks the match with the real library in CI.

Client names used (official source, commit e761be3e):
  dydx_v4_client.network.NodeConfig(chain_id, chaintoken_denom, usdc_denom, channel)
  dydx_v4_client.node.client.NodeClient.connect(config) / place_order(wallet, order, tx_options)
      / cancel_order(wallet, order_id, good_til_block=None, good_til_block_time=None, tx_options=None)
      / get_account(address) / latest_block_height() / broadcast_message(wallet, message, ..., tx_options=)
  dydx_v4_client.node.message.withdraw(sender_subaccount, recipient, asset_id, quantums) / subaccount(owner, n)
  dydx_v4_client.node.market.Market(market_dict).order_id(address, subaccount, client_id, order_flags)
      / .order(order_id, order_type, side, size, price, time_in_force, reduce_only, good_til_block=...)
  dydx_v4_client.node.builder.TxOptions(authenticators, sequence, account_number)
  dydx_v4_client.wallet.Wallet(key, account_number, sequence), .address
  dydx_v4_client.key_pair.KeyPair.from_hex(hex)
  dydx_v4_client.OrderFlags.SHORT_TERM (0), dydx_v4_client.indexer.rest.constants.OrderType.LIMIT

Trade-only key path: the TRADER key signs, the transaction names the OWNER's account number and sequence plus the
authenticator id (TxOptions). With tx_options the client skips its own sequence manager, so the adapter keeps the
sequence (dydx_exchange.py) and, on a mismatch, refreshes it from the chain and re-sends the identical order.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol

from .config import scrub


class SignerError(Exception):
    pass


class SequenceMismatch(SignerError):
    """The chain rejected the account sequence (cosmos code 32). `expected` is parsed from the log when present."""

    def __init__(self, message: str, expected: int | None = None):
        super().__init__(message)
        self.expected = expected


@dataclass(frozen=True)
class ShortTermOrder:
    """Everything one short-term IOC needs, already encoded (quantums/subticks come from MarketParams, never from
    the client's float math). `size_f`/`price_f` are floats that the client's Market.order() turns back into exactly
    `quantums`/`subticks` (centred in the step/tick, so float error cannot move them one step)."""
    market: dict                    # the indexer's perpetualMarkets entry for the ticker
    address: str                    # the OWNER's dydx1... address (the order is the owner's)
    subaccount: int
    client_id: int                  # uint32
    is_sell: bool
    quantums: int
    subticks: int
    size_f: float
    price_f: float
    reduce_only: bool
    good_til_block: int
    tif: str = "ioc"


@dataclass(frozen=True)
class ShortTermCancel:
    market: dict
    address: str
    subaccount: int
    client_id: int
    good_til_block: int             # the cancel's own GTB (>= the order's)


@dataclass
class TxResult:
    code: int = 0
    log: str = ""
    txhash: str = ""

    @property
    def ok(self) -> bool:
        return self.code == 0


class DydxSigner(Protocol):
    def trader_address(self) -> str: ...
    async def connect(self) -> None: ...
    async def block_height(self) -> int: ...
    async def account(self) -> tuple[int, int]: ...                       # (account_number, sequence) of the OWNER
    async def place(self, o: ShortTermOrder, *, account_number: int, sequence: int) -> TxResult: ...
    async def cancel(self, c: ShortTermCancel, *, account_number: int, sequence: int) -> TxResult: ...
    async def withdraw_probe(self, *, account_number: int, sequence: int) -> TxResult: ...
    async def close(self) -> None: ...


_EXPECTED = re.compile(r"expected (\d+)")


def classify(resp) -> TxResult:
    """A node BroadcastTxResponse (sync mode: the CheckTx verdict) -> TxResult; raises SequenceMismatch."""
    r = getattr(resp, "tx_response", resp)
    code = int(getattr(r, "code", 0) or 0)
    log = str(getattr(r, "raw_log", "") or "")
    txh = str(getattr(r, "txhash", "") or "")
    low = log.lower()
    if code == 32 or "account sequence mismatch" in low:
        m = _EXPECTED.search(low)
        raise SequenceMismatch(log[:200], int(m.group(1)) if m else None)
    return TxResult(code, scrub(log)[:300], txh)


class RealDydxSigner:
    """Real signer over the official client. Needs `pip install -r requirements-dydx.txt` (the official repository at
    a pinned commit; never on this laptop: CI and the trading host only)."""

    def __init__(self, env, owner_address: str, subaccount: int, trader_key_hex: str, authenticator_id: int):
        self.env = env
        self.owner = owner_address
        self.subaccount = subaccount
        self._key_hex = trader_key_hex
        self.auth_id = int(authenticator_id)
        self.node = None
        self.wallet = None

    async def connect(self) -> None:
        import grpc                                                    # noqa: PLC0415
        from dydx_v4_client.key_pair import KeyPair                    # noqa: PLC0415
        from dydx_v4_client.network import NodeConfig                  # noqa: PLC0415
        from dydx_v4_client.node.client import NodeClient              # noqa: PLC0415
        from dydx_v4_client.wallet import Wallet                       # noqa: PLC0415
        try:
            channel = grpc.aio.secure_channel(self.env.node_grpc, grpc.ssl_channel_credentials())
            cfg = NodeConfig(chain_id=self.env.chain_id, chaintoken_denom=self.env.chain_denom,
                             usdc_denom=self.env.fee_denom, channel=channel)
            self.node = await NodeClient.connect(cfg)
            acct = await self.node.get_account(self.owner)
            self.wallet = Wallet(KeyPair.from_hex(self._key_hex), int(acct.account_number), int(acct.sequence))
        except Exception as e:  # noqa: BLE001 - library text may echo inputs: scrub it
            raise SignerError(f"dYdX signer could not connect: {scrub(str(e))[:200]}") from None

    def trader_address(self) -> str:
        return self.wallet.address

    async def block_height(self) -> int:
        return int(await self.node.latest_block_height())

    async def account(self) -> tuple[int, int]:
        a = await self.node.get_account(self.owner)
        return int(a.account_number), int(a.sequence)

    def _opts(self, account_number: int, sequence: int):
        from dydx_v4_client.node.builder import TxOptions              # noqa: PLC0415
        return TxOptions(authenticators=[self.auth_id], sequence=sequence, account_number=account_number)

    async def place(self, o: ShortTermOrder, *, account_number: int, sequence: int) -> TxResult:
        from dydx_v4_client import OrderFlags                          # noqa: PLC0415
        from dydx_v4_client.indexer.rest.constants import OrderType    # noqa: PLC0415
        from dydx_v4_client.node.market import Market                  # noqa: PLC0415
        from v4_proto.dydxprotocol.clob.order_pb2 import Order         # noqa: PLC0415
        if o.tif not in ("ioc", "gtt"):          # gtt: the selftest's resting probe only; the adapter sends IOC
            raise SignerError("only IOC (and the selftest's GTT probe) short-term orders are supported")
        mk = Market(o.market)
        oid = mk.order_id(o.address, o.subaccount, o.client_id, OrderFlags.SHORT_TERM)
        order = mk.order(oid, OrderType.LIMIT, Order.Side.SIDE_SELL if o.is_sell else Order.Side.SIDE_BUY,
                         size=o.size_f, price=o.price_f, time_in_force=(Order.TIME_IN_FORCE_IOC if o.tif == "ioc"
                                        else Order.TIME_IN_FORCE_UNSPECIFIED),
                         reduce_only=o.reduce_only, good_til_block=o.good_til_block)
        try:
            resp = await self.node.place_order(self.wallet, order, self._opts(account_number, sequence))
        except Exception as e:  # noqa: BLE001
            raise SignerError(scrub(f"{type(e).__name__}: {e}")[:200]) from None
        return classify(resp)

    async def cancel(self, c: ShortTermCancel, *, account_number: int, sequence: int) -> TxResult:
        from dydx_v4_client import OrderFlags                          # noqa: PLC0415
        from dydx_v4_client.node.market import Market                  # noqa: PLC0415
        mk = Market(c.market)
        oid = mk.order_id(c.address, c.subaccount, c.client_id, OrderFlags.SHORT_TERM)
        try:
            resp = await self.node.cancel_order(self.wallet, oid, good_til_block=c.good_til_block,
                                                tx_options=self._opts(account_number, sequence))
        except Exception as e:  # noqa: BLE001
            raise SignerError(scrub(f"{type(e).__name__}: {e}")[:200]) from None
        return classify(resp)

    async def withdraw_probe(self, *, account_number: int, sequence: int) -> TxResult:
        """Selftest only: ask the chain to withdraw 1 quantum (0.000001 USDC) from the owner's subaccount to the
        owner's own address, signed by the trader key. A trade-only key must be REJECTED. Testnet only: refuses by
        itself on a real-money env, whoever calls it."""
        if self.env.real_money:
            raise SignerError("mainnet: the withdraw probe is testnet only")
        from dydx_v4_client.node.message import subaccount, withdraw   # noqa: PLC0415
        try:
            # NodeClient.withdraw() takes no tx_options, so build the message and broadcast it with them
            msg = withdraw(subaccount(self.owner, self.subaccount), self.owner, 0, 1)
            resp = await self.node.broadcast_message(self.wallet, msg,
                                                     tx_options=self._opts(account_number, sequence))
        except Exception as e:  # noqa: BLE001 - a rejection can surface as an exception too
            return TxResult(1, scrub(f"{type(e).__name__}: {e}")[:300])
        return classify(resp)

    async def close(self) -> None:
        ch = getattr(getattr(self.node, "config", None), "channel", None)
        if ch is not None and hasattr(ch, "close"):
            try:
                await ch.close()
            except Exception:  # noqa: BLE001
                pass
