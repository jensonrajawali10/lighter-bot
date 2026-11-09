"""Reproductions for the independent audit of the dYdX adapter (commit 3114a6f). Each test FAILS on that commit for the
reason in its docstring; do not weaken them, fix lbot instead."""
import asyncio

import pytest

from dydx_fakes import OWNER, FakeSigner, World
from test_dydx_exchange import dydx_cfg, mk, place, KEY
from lbot.dydx import DYDX_ENVS
from lbot.dydx_creds import check_no_owner_key, load_dydx_creds
from lbot.dydx_exchange import DydxExchange
from lbot.dydx_signer import RealDydxSigner, SignerError
from lbot.envs import EnvError
from lbot.strategies import dn_config as dncfg

PHRASE = "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about"


def _live_cfg(tmp_path):
    cfg = dydx_cfg(tmp_path)
    cfg["markets"] = ["XMR"]
    cfg["live"] = True
    cfg["dydx"] = {"eligibility_confirmed": True, "eligibility_reference": "read dYdX terms"}
    cfg["lighter"] = {"eligibility_confirmed": True, "eligibility_reference": "read Lighter ToS",
                      "account_allocation": "xmr-hedge"}
    return cfg


@pytest.mark.parametrize("junk", [None, False, 0, [], {}])
def test_gate_refuses_a_non_string_eligibility_reference(tmp_path, junk):
    """A blank YAML value (`eligibility_reference:`) is None; str(None) == 'None' is non-empty, so the gate opens."""
    cfg = _live_cfg(tmp_path)
    dncfg.check_pair_gate(cfg, "live", True)                  # sanity: the all-flags config is open
    cfg["dydx"]["eligibility_reference"] = junk
    with pytest.raises(EnvError):
        dncfg.check_pair_gate(cfg, "live", True)


@pytest.mark.parametrize("junk", [None, False, 0])
def test_lighter_hedge_rule_refuses_a_non_string_reference(tmp_path, junk):
    cfg = _live_cfg(tmp_path)
    cfg["lighter"]["eligibility_reference"] = junk
    with pytest.raises(EnvError):
        dncfg.check_pair_gate(cfg, "live", True)


def test_adapter_constructor_refuses_a_null_dydx_reference():
    """Second lock has the same str(None) hole."""
    w = World(testnet=False)
    from test_dydx_exchange import creds, FakeFeed, XmrSpec
    with pytest.raises(ValueError):
        DydxExchange(env=DYDX_ENVS["dydx"], creds=creds("dydx"), specs={"XMR": XmrSpec()}, feed=FakeFeed(),
                     cfg={"limits": {}, "dydx": {"eligibility_confirmed": True, "eligibility_reference": None}},
                     mode="live", rest=w, signer=FakeSigner(w), live_ok=True)


def test_a_bare_seed_phrase_line_in_dotenv_is_refused(tmp_path):
    """python-dotenv parses a line with no '=' as {phrase: None}; the value-only phrase check never sees it."""
    (tmp_path / ".env").write_text(f"{PHRASE}\nDYDX_ENV=dydx_testnet\nDYDX_ADDRESS={OWNER}\n"
                                   f"DYDX_TRADER_PRIVATE_KEY={KEY}\nDYDX_AUTHENTICATOR_ID=3\n", encoding="utf-8")
    with pytest.raises(EnvError):
        load_dydx_creds(tmp_path, environ={})


def test_withdraw_probe_has_its_own_mainnet_guard():
    """The probe must refuse on a real-money env by itself (defence in depth): today it only relies on the selftest's
    caller. It should raise SignerError('mainnet') before touching the client; instead it reaches the client import."""
    s = RealDydxSigner(DYDX_ENVS["dydx"], OWNER, 0, KEY, 3)
    with pytest.raises(SignerError):
        asyncio.run(s.withdraw_probe(account_number=1, sequence=1))


async def test_retry_rejected_after_an_unknown_first_send_must_not_forget_the_order():
    """First send times out AFTER the chain accepted (and an IOC can fill at once); the identical re-send is then
    rejected with a wording _duplicate() does not know (the chain's real duplicate/filled text is undocumented).
    The adapter _forget()s the cid and reports a rejection although the order is live or filled."""
    ex, w, clock = mk()
    await ex.start(background=False)
    w.script = ["timeout_after_accept", ("reject", "order has already been fully filled", 11)]
    rep = await ex.submit([place(9, clock=clock)])
    assert len(w.orders) == 1                                   # the chain holds the order
    assert rep.results[0].ok or 9 in ex.orders or ex.unsettled("XMR")


async def test_a_zero_or_negative_price_is_refused_not_clamped_to_one_tick():
    """subticks() clamps to >= 1 tick: a sell IOC at price 0 goes out at 0.01 USD (a market dump)."""
    ex, w, clock = mk()
    await ex.start(background=False)
    rep = await ex.submit([place(5, sell=True, px=0.0, clock=clock)])
    assert not rep.results[0].ok and not w.sent


async def test_nan_size_is_refused_not_raised():
    ex, w, clock = mk()
    await ex.start(background=False)
    rep = await ex.submit([place(6, size=float("nan"), clock=clock)])
    assert not rep.results[0].ok and not w.sent


async def test_seen_fills_pruning_keeps_the_newest_ids():
    """The 20000-id cap keeps sorted(ids)[10000:] (largest uuid strings), not the newest: a recent fill can be
    forgotten while still inside the indexer's last-100 window and then re-applied to the position."""
    ex, w, clock = mk()
    await ex.start(background=False)
    n = 20001
    for i in range(n):                                          # ids descend: the newest has the smallest string
        ex._ingest_fill({"id": f"f{n - i:06d}", "market": "XMR-USD", "side": "BUY", "price": "600", "size": "0.01",
                         "fee": "0"})
    pos = ex.pos_units("XMR")
    ex._ingest_fill({"id": f"f{1:06d}", "market": "XMR-USD", "side": "BUY", "price": "600", "size": "0.01",
                     "fee": "0"})                               # the newest fill replayed by a reconcile
    assert ex.pos_units("XMR") == pos


async def test_expiry_is_declared_only_when_the_chain_height_passed_gtb():
    """Expiry is wall-clock (GTB-h blocks x 1 s + 8 s). With the chain stalled below GTB the order is still
    placeable, yet reconcile() drops it and clears unsettled(): the pair may then place a second order."""
    ex, w, clock = mk()
    await ex.start(background=False)
    w.script = ["timeout", "timeout"]
    await ex.submit([place(4, clock=clock)])
    assert ex.unsettled("XMR")
    clock.advance(15 * ex.block_s + ex.expiry_margin_s + 1)     # w.height unchanged: the chain is stalled at 1000
    await ex.reconcile()
    assert 4 in ex.orders or ex.unsettled("XMR")


async def test_a_lagging_indexer_makes_the_adapter_unhealthy():
    """healthy() only checks that a REST call answered recently; the indexer's own height is never compared with
    the node's, so an indexer minutes behind still reads 'healthy' and the pair keeps trading on old truth."""
    ex, w, clock = mk()
    await ex.start(background=False)
    ex._ws_connected = True
    inner = w.get

    async def lagging(path, params=None):
        if path == "/height":
            return {"height": "10", "time": "2026-11-09T00:00:00Z"}
        return await inner(path, params)
    ex.rest = type("R", (), {"get": staticmethod(lagging)})()
    w.height = 100000                                           # the chain is far ahead of the indexer
    clock.advance(10)
    await ex.reconcile()
    assert not ex.healthy()
