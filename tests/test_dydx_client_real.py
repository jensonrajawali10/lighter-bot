"""The adapter's encoding against the REAL official dYdX client (github.com/dydxprotocol/v4-clients at the commit pinned in
requirements-dydx.txt). Skipped unless `dydx_v4_client` imports, which it never does in the laptop's bot venv: CI installs
requirements-dydx.txt in an ephemeral runner. Never install PyPI 1.1.5.post1 (malicious, GHSA-4f84-67cv-qrv3) or 1.1.6.
Everything here is OFFLINE: orders are built and a transaction is signed with a random
throwaway key; nothing opens a network connection and nothing is broadcast."""
import inspect
import os
import random

import pytest

pytest.importorskip("dydx_v4_client", reason="needs the real client (CI only): pip install -r requirements-dydx.txt")

from dydx_fakes import OWNER, xmr_market                                    # noqa: E402
from lbot.dydx import DYDX_ENVS                                             # noqa: E402
from lbot.dydx_exchange import MarketParams                                 # noqa: E402
from lbot.dydx_signer import RealDydxSigner, ShortTermCancel, ShortTermOrder  # noqa: E402

from coincurve import PrivateKey                                            # noqa: E402
from dydx_v4_client import MAX_CLIENT_ID, OrderFlags                        # noqa: E402
from dydx_v4_client.indexer.rest.constants import OrderType                 # noqa: E402
from dydx_v4_client.key_pair import KeyPair                                 # noqa: E402
from dydx_v4_client.network import TESTNET, NodeConfig                      # noqa: E402
from dydx_v4_client.node.builder import Builder, TxOptions                  # noqa: E402
from dydx_v4_client.node.client import NodeClient                           # noqa: E402
from dydx_v4_client.node.market import Market                               # noqa: E402
from dydx_v4_client.wallet import Wallet                                    # noqa: E402
from v4_proto.dydxprotocol.clob.order_pb2 import Order                      # noqa: E402

DEST = {"mainnet": xmr_market(False), "testnet": xmr_market(True)}


PINNED_COMMIT = "e761be3e2c0ad5455942acacebea6819dcd02786"


def test_the_package_is_the_pinned_official_source():
    """requirements-dydx.txt installs the client from github.com/dydxprotocol/v4-clients at PINNED_COMMIT, never from
    PyPI (1.1.5.post1 there was malicious; 1.1.6 there is not traceable to the official source)."""
    import importlib.util
    import json
    from importlib.metadata import distribution
    dist = distribution("dydx-v4-client")
    assert dist.version == "1.1.5"                         # what the official pyproject declares at the pinned commit
    direct = json.loads(dist.read_text("direct_url.json") or "{}")
    assert "github.com/dydxprotocol/v4-clients" in direct.get("url", ""), direct
    assert direct.get("vcs_info", {}).get("commit_id") == PINNED_COMMIT, direct
    assert importlib.util.find_spec("dydx_v4_client._bootstrap") is None   # the malicious upload's loader module


def test_client_names_and_signatures_the_signer_codes_against():
    assert OrderFlags.SHORT_TERM == 0 and MAX_CLIENT_ID == 2 ** 32 - 1
    assert hasattr(Order, "TIME_IN_FORCE_IOC") and hasattr(Order, "TIME_IN_FORCE_UNSPECIFIED")
    assert hasattr(Order.Side, "SIDE_BUY") and hasattr(Order.Side, "SIDE_SELL")
    assert [f for f in ("authenticators", "sequence", "account_number")
            if f in inspect.signature(TxOptions).parameters] == ["authenticators", "sequence", "account_number"]
    assert {"chain_id", "chaintoken_denom", "usdc_denom", "channel"} <= set(inspect.signature(NodeConfig).parameters)
    for fn, names in ((NodeClient.place_order, ("wallet", "order", "tx_options")),
                      (NodeClient.cancel_order, ("wallet", "order_id", "good_til_block", "tx_options")),
                      (NodeClient.broadcast_message, ("wallet", "message", "tx_options")),
                      (NodeClient.get_account, ("address",)), (NodeClient.latest_block_height, ())):
        assert set(names) <= set(inspect.signature(fn).parameters), (fn, inspect.signature(fn))
    assert callable(KeyPair.from_hex) and {"key", "account_number", "sequence"} <= set(inspect.signature(Wallet).parameters)
    from dydx_v4_client.node.message import subaccount, withdraw
    assert len(inspect.signature(withdraw).parameters) >= 4 and callable(subaccount)


def test_env_constants_match_the_clients_own_testnet_config():
    t = DYDX_ENVS["dydx_testnet"]
    assert TESTNET.node.chain_id == t.chain_id == "dydx-testnet-4"
    assert TESTNET.node.usdc_denom == t.fee_denom == DYDX_ENVS["dydx"].fee_denom
    assert TESTNET.node.chaintoken_denom == t.chain_denom
    assert TESTNET.rest_indexer.rstrip("/") == t.indexer.removesuffix("/v4")
    assert TESTNET.websocket_indexer == t.ws


def _bot_order(net, size, price, sell, reduce, cid=123456, gtb=2_000_015):
    mp = MarketParams.from_indexer("XMR", DEST[net])
    q, st = mp.quantums(size), mp.subticks(price, up=sell)
    return mp, ShortTermOrder(mp.raw, OWNER, 0, cid, sell, q, st, mp.size_for_client(q), mp.price_for_client(st),
                              reduce, gtb)


class _Node:
    """Stands in for NodeClient: records what the signer hands to place_order/cancel_order (no network)."""

    def __init__(self):
        self.calls = []

    async def place_order(self, wallet, order, tx_options=None):
        self.calls.append(("place", order, tx_options))
        return type("R", (), {"tx_response": type("T", (), {"code": 0, "raw_log": "", "txhash": "AB"})()})()

    async def cancel_order(self, wallet, order_id, good_til_block=None, good_til_block_time=None, tx_options=None):
        self.calls.append(("cancel", (order_id, good_til_block), tx_options))
        return type("R", (), {"tx_response": type("T", (), {"code": 0, "raw_log": "", "txhash": "AB"})()})()


def _signer(net):
    env = DYDX_ENVS["dydx_testnet" if net == "testnet" else "dydx"]
    s = RealDydxSigner(env, OWNER, 0, "ab" * 32, 3)
    s.node, s.wallet = _Node(), Wallet(KeyPair(PrivateKey(os.urandom(32))), 7, 11)
    return s


@pytest.mark.parametrize("net", ["mainnet", "testnet"])
@pytest.mark.parametrize("sell,reduce", [(True, False), (False, False), (True, True)])
async def test_the_signers_order_equals_the_adapters_encoding(net, sell, reduce):
    mp, o = _bot_order(net, 1.5, 600.25, sell, reduce)
    s = _signer(net)
    r = await s.place(o, account_number=7, sequence=11)
    assert r.ok
    kind, order, opts = s.node.calls[0]
    assert order.quantums == o.quantums == 150_000_000
    assert order.subticks == o.subticks
    assert order.time_in_force == Order.TIME_IN_FORCE_IOC
    assert order.side == (Order.Side.SIDE_SELL if sell else Order.Side.SIDE_BUY)
    assert order.reduce_only is reduce and order.good_til_block == o.good_til_block
    oid = order.order_id
    assert (oid.subaccount_id.owner, oid.subaccount_id.number, oid.client_id, oid.order_flags, oid.clob_pair_id) == (
        OWNER, 0, 123456, 0, mp.clob_pair_id)
    assert (opts.authenticators, opts.sequence, opts.account_number) == ([3], 11, 7)
    # the client's own float math, given the RAW size/price, lands on the same integers when they are step-aligned
    ref = Market(DEST[net]).order(Market(DEST[net]).order_id(OWNER, 0, 123456, OrderFlags.SHORT_TERM),
                                  OrderType.LIMIT, order.side, size=1.5, price=600.25,
                                  time_in_force=Order.TIME_IN_FORCE_IOC, reduce_only=reduce,
                                  good_til_block=o.good_til_block)
    assert ref.quantums == order.quantums and ref.time_in_force == order.time_in_force
    if net == "mainnet":
        assert ref.subticks == order.subticks                          # 600.25 is on the 0.01 tick; testnet tick is 0.1


async def test_float_trap_sizes_and_many_random_prices_survive_the_clients_float_math():
    rnd = random.Random(7)
    for net in ("mainnet", "testnet"):
        s = _signer(net)
        mp = MarketParams.from_indexer("XMR", DEST[net])
        cases = [(0.29, 300.25), (0.57, 599.99), (1.15, 0.01)] + [
            (rnd.randrange(1, 4000) / 100, rnd.randrange(1, 90000) / 100) for _ in range(400)]
        for size, price in cases:
            for sell in (False, True):
                q, st = mp.quantums(size), mp.subticks(price, up=sell)
                o = ShortTermOrder(mp.raw, OWNER, 0, 1, sell, q, st, mp.size_for_client(q),
                                   mp.price_for_client(st), False, 100)
                await s.place(o, account_number=7, sequence=11)
                got = s.node.calls[-1][1]
                assert (got.quantums, got.subticks) == (q, st), (net, size, price, sell)


async def test_cancel_uses_the_same_order_id_fields():
    mp = MarketParams.from_indexer("XMR", DEST["testnet"])
    s = _signer("testnet")
    await s.cancel(ShortTermCancel(mp.raw, OWNER, 0, 777, 2_000_020), account_number=7, sequence=12)
    _, (oid, gtb), opts = s.node.calls[0]
    assert (oid.subaccount_id.owner, oid.client_id, oid.order_flags, oid.clob_pair_id) == (OWNER, 777, 0, 64)
    assert gtb == 2_000_020 and opts.sequence == 12


def test_a_transaction_signs_offline_with_a_throwaway_key_and_carries_the_authenticator():
    from dydx_v4_client.node.message import place_order
    mp, o = _bot_order("testnet", 1.5, 600.2, True, False)
    mk = Market(mp.raw)
    order = mk.order(mk.order_id(OWNER, 0, o.client_id, OrderFlags.SHORT_TERM), OrderType.LIMIT, Order.Side.SIDE_SELL,
                     size=o.size_f, price=o.price_f, time_in_force=Order.TIME_IN_FORCE_IOC, reduce_only=False,
                     good_til_block=o.good_til_block)
    wallet = Wallet(KeyPair(PrivateKey(os.urandom(32))), 7, 11)
    b = Builder(DYDX_ENVS["dydx_testnet"].chain_id, DYDX_ENVS["dydx_testnet"].fee_denom)
    tx = b.build(wallet, place_order(order), tx_options=TxOptions(authenticators=[3], sequence=11, account_number=7))
    assert len(tx.signatures) == 1 and len(tx.signatures[0]) == 64
    assert len(tx.body.non_critical_extension_options) == 1
    assert b"\x0a\x01\x03" in tx.body.non_critical_extension_options[0].value      # selected_authenticators = [3]
    assert tx.auth_info.signer_infos[0].sequence == 11


# ---- calls the independent audit could not confirm from the client's source: CI settles each one -------------------
def test_confirm_nodeconfig_takes_a_grpc_aio_secure_channel_and_nodeclient_keeps_it_for_close():
    import asyncio
    import grpc
    cfg = NodeConfig(chain_id="dydx-testnet-4", chaintoken_denom="adv4tnt", usdc_denom=DYDX_ENVS["dydx"].fee_denom,
                     channel=grpc.aio.secure_channel("localhost:1", grpc.ssl_channel_credentials()))   # lazy: no connect

    async def go():
        node = await NodeClient.connect(cfg)
        ch = getattr(getattr(node, "config", None), "channel", None)
        assert ch is not None and hasattr(ch, "close"), "NodeClient does not keep config.channel: fix RealDydxSigner.close"
        await ch.close()
    asyncio.run(go())


def test_confirm_enum_attribute_paths():
    assert Order.Side.SIDE_BUY != Order.Side.SIDE_SELL
    assert Order.TIME_IN_FORCE_IOC == Order.TimeInForce.TIME_IN_FORCE_IOC != Order.TIME_IN_FORCE_UNSPECIFIED
    assert OrderType.LIMIT == "LIMIT"


def test_confirm_keypair_from_hex():
    kp = KeyPair.from_hex(os.urandom(32).hex())
    assert len(kp.public_key_bytes) == 33 and len(kp.sign(b"x" * 32)) == 64


def test_confirm_a_raw_withdraw_message_signs_offline_with_tx_options_and_the_fee_needs_no_simulation():
    from dydx_v4_client.node.message import subaccount, withdraw
    wallet = Wallet(KeyPair(PrivateKey(os.urandom(32))), 7, 11)
    b = Builder(DYDX_ENVS["dydx_testnet"].chain_id, DYDX_ENVS["dydx_testnet"].fee_denom)
    tx = b.build(wallet, withdraw(subaccount(OWNER, 0), OWNER, 0, 1),
                 tx_options=TxOptions(authenticators=[3], sequence=11, account_number=7))
    assert tx.body.messages[0].type_url.endswith("MsgWithdrawFromSubaccount")
    assert tx.auth_info.fee.gas_limit > 0, "build() needs a simulated gas figure: RealDydxSigner must simulate first"
    src = inspect.getsource(NodeClient.broadcast_message)
    assert "tx_options" in src


def test_confirm_the_anyof_place_cancel_authenticator_composes_and_validates():
    import json
    from dydx_v4_client.node import authenticators as A
    pub = KeyPair(PrivateKey(os.urandom(32))).public_key_bytes
    inner = A.Authenticator.compose(A.AuthenticatorType.AnyOf, [
        A.Authenticator.message_filter("/dydxprotocol.clob.MsgPlaceOrder"),
        A.Authenticator.message_filter("/dydxprotocol.clob.MsgCancelOrder")])
    auth = A.Authenticator.compose(A.AuthenticatorType.AllOf, [A.Authenticator.signature_verification(pub), inner])
    top = json.loads(bytes(auth.config))
    assert len(top) == 2 and json.loads(bytes(bytes(top[1]["config"]))) and True
    for name in ("validate_authenticator", "check_authenticator", "is_authenticator_alike"):
        fn = getattr(A, name, None)
        if fn is not None and len(inspect.signature(fn).parameters) == 1:
            fn(auth)                                   # must not raise for the shape docs/dydx-adapter.md recommends
