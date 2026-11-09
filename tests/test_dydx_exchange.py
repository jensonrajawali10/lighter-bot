"""DydxExchange, its signer port, credentials, the gate and the selftest, against a fake dYdX world (no network,
no dydx_v4_client, no real key)."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from dydx_fakes import OWNER, TRADER, FakeFeed, FakeSigner, World, XmrSpec
from dn_fixtures import Clock, make_cfg
from lbot.config import ConfigError, SecretFilter
from lbot.dydx import DYDX_ENVS
from lbot.dydx_creds import DydxCreds, check_no_owner_key, load_dydx_creds
from lbot.dydx_exchange import ClientIds, DydxExchange, MarketParams
from lbot.envs import EnvError
from lbot.orders import Cancel, CancelAll, Fill, Modify, Place, _mint
from lbot.strategies import dn_config as dncfg

KEY = "ab" * 32
ROOT = Path(__file__).resolve().parent.parent


def creds(env="dydx_testnet"):
    return DydxCreds(env, OWNER, 0, KEY, 3)


def params(testnet=False):
    from dydx_fakes import xmr_market
    return MarketParams.from_indexer("XMR", xmr_market(testnet))


def mk(world=None, *, testnet=True, clock=None, **kw):
    world = world or World(testnet=testnet)
    clock = clock or Clock()
    env = DYDX_ENVS["dydx_testnet" if testnet else "dydx"]
    live = not testnet
    cfg = {"limits": {}}
    if live:
        cfg["dydx"] = {"eligibility_confirmed": True, "eligibility_reference": "read 9 Nov"}
    ex = DydxExchange(env=env, creds=creds(env.name), specs={"XMR": XmrSpec()}, feed=FakeFeed(), cfg=cfg,
                      mode="live" if live else "testnet", rest=world, signer=FakeSigner(world), clock=clock,
                      live_ok=live, **kw)
    ex.approver, ex.halt_check = (lambda op: _mint(op, "t", clock())), None
    return ex, world, clock


def place(cid=1, sell=True, px=600.0, size=1.5, tif="ioc", reduce=False, clock=None):
    return _mint(Place("XMR", sell, px, size, cid, tif=tif, reduce_only=reduce, tag="entry"),
                 t=clock() if clock else None)


# ------------------------------------------------------------------------------------------------ math
def test_quantums_and_subticks_match_hand_calculation_mainnet_and_testnet():
    m, t = params(False), params(True)
    # size: x 1e8, rounded down to 1,000,000 (0.01 XMR)
    assert m.quantums(1.23) == 123_000_000 and m.quantums(0.017) == 1_000_000 and m.quantums(0.009) == 0
    assert m.quantums(0.29) == 29_000_000                     # 0.29 * 1e8 = 28999999.999999996 in floats
    # price: x 1e7 (-8 - -9 - -6), rounded to subticksPerTick: mainnet 100,000 (0.01), testnet 1,000,000 (0.1)
    assert m._price_exp == 7 and m.tick == 0.01 and m.step == 0.01
    assert m.subticks(300.25) == 3_002_500_000 and m.subticks(300.259) == 3_002_500_000
    assert m.subticks(300.251, up=True) == 3_002_600_000      # a sell limit rounds UP, a buy limit down
    assert t.tick == 0.1 and t.subticks(300.25) == 3_002_000_000 and t.subticks(300.25, up=True) == 3_003_000_000
    assert t.subticks(0.0001) == 1_000_000                    # never under one tick
    # the floats handed to the client's Market.order() floor back to exactly these integers
    for q in (1_000_000, 29_000_000, 123_000_000):
        assert int(m.size_for_client(q) * 1e8) // 1_000_000 * 1_000_000 == q
    for st in (3_002_500_000, 1_000_000 * 3):
        assert int(m.price_for_client(st) * 1e7) // 100_000 * 100_000 == st


def test_client_ids_are_uint32_increasing_and_a_restart_cannot_reuse_a_previous_runs_ids(tmp_path):
    clock = Clock()
    a = ClientIds(clock)
    ids = [a.next() for _ in range(50)]
    assert ids == sorted(set(ids)) and all(0 <= i < 2 ** 32 for i in ids)
    clock.advance(3.0)                                       # a restart seconds later, no state file: the time floor
    assert ClientIds(clock).next() > max(ids)
    clock.advance(100)
    assert ClientIds(clock).next() > max(ids)
    st = tmp_path / "ids.json"                               # with the state file: even restarts within one second
    run1 = ClientIds(clock, st)
    first = [run1.next() for _ in range(5)]
    run2 = ClientIds(clock, st)
    second = [run2.next() for _ in range(5)]
    run3 = ClientIds(clock, st)
    assert min(second) > max(first) and run3.next() > max(second)


# ------------------------------------------------------------------------------------------------ gates on the class
def test_constructor_refusals():
    w = World()
    base = dict(specs={"XMR": XmrSpec()}, feed=FakeFeed(), rest=w, signer=FakeSigner(w))
    with pytest.raises(ValueError, match="real-money"):
        DydxExchange(env=DYDX_ENVS["dydx"], creds=creds("dydx"), cfg={}, mode="live", **base)
    with pytest.raises(ValueError, match="eligibility"):
        DydxExchange(env=DYDX_ENVS["dydx"], creds=creds("dydx"), cfg={}, mode="live", live_ok=True, **base)
    with pytest.raises(ValueError, match="credentials are for"):
        DydxExchange(env=DYDX_ENVS["dydx_testnet"], creds=creds("dydx"), cfg={}, mode="testnet", **base)
    with pytest.raises(ValueError, match="testnet/live"):
        DydxExchange(env=DYDX_ENVS["dydx_testnet"], creds=creds(), cfg={}, mode="paper", **base)


async def test_taker_only_refusals():
    ex, w, clock = mk()
    await ex.start(background=False)
    rep = await ex.submit([place(1, tif="post_only", clock=clock), _mint(Modify("XMR", 2, 600.0, 1.0)),
                           place(3, tif="gtt", clock=clock)])
    assert [r.ok for r in rep.results] == [False] * 3
    assert all("taker-only" in r.detail for r in rep.results)
    assert w.sent == []


async def test_start_refuses_the_owners_own_key_and_a_missing_subaccount():
    w = World()
    ex, _, _ = mk(w)
    ex.signer = FakeSigner(w, trader=OWNER)
    with pytest.raises(EnvError, match="owner's own key"):
        await ex.start(background=False)
    w2 = World()
    ex2, _, _ = mk(w2)
    async def none(path, params=None):
        return {} if path.startswith("/addresses") else await World.get(w2, path, params)
    w2.get = none
    with pytest.raises(EnvError, match="does not exist"):
        await ex2.start(background=False)


# ------------------------------------------------------------------------------------------------ place + truth
async def test_ioc_is_recorded_before_the_send_uses_gtb_and_confirms_through_the_indexer():
    ex, w, clock = mk()
    await ex.start(background=False)
    fills = []
    ex.on_fill = fills.append
    w.hook = lambda kind, o: (o.client_id in ex._by_client, o.client_id in {r.client_id for r in ex._sent.values()},
                              ex.orders[ex._by_client[o.client_id]].status)
    w.fill_on_place = True
    rep = await ex.submit([place(5, sell=True, px=600.2, size=1.5, clock=clock)])
    assert rep.results[0].ok and rep.results[0].detail == "accepted"
    assert w.seen_at_send == [(True, True, "pending")]                  # written BEFORE the send
    kind, o, seq = w.sent[0]
    assert o.good_til_block == 1000 + 15 and o.tif == "ioc" and o.is_sell and seq == 11
    assert o.quantums == 150_000_000 and o.subticks == 6_002_000_000
    assert ex._seq == 12                                               # incremented after the accepted send
    assert fills == [] and ex.pos_units("XMR") == 0.0                  # the tx result is NOT a fill
    await ex.reconcile()
    assert len(fills) == 1 and fills[0].cid == 5 and fills[0].is_ask and fills[0].size == 1.5
    assert fills[0].fee_usd == pytest.approx(1.5 * 600.5 * 0.0005)
    assert ex.pos_units("XMR") == pytest.approx(-1.5)
    await ex.reconcile()
    ex.handle_ws({"type": "channel_data", "contents": {"fills": list(w.fills)}})     # the stream repeats it
    assert len(fills) == 1                                             # de-duplicated by fill id
    assert 5 not in ex.orders                                          # the FILLED row closed the order


async def test_timeout_resends_the_identical_order_id_and_gtb():
    for script in (["timeout"], ["timeout_after_accept"]):
        ex, w, clock = mk()
        await ex.start(background=False)
        w.script = list(script)
        rep = await ex.submit([place(9, clock=clock)])
        assert rep.results[0].ok
        sends = [(o.client_id, o.good_til_block, o.quantums, o.subticks) for k, o, _ in w.sent]
        assert len(sends) == 2 and sends[0] == sends[1]                # identical OrderId + GTB
        assert len(w.orders) == 1                                      # the chain holds ONE order
        assert 9 in ex.orders and not ex.unsettled("XMR")


async def test_a_second_submit_of_the_same_cid_reuses_the_client_id_and_a_different_order_is_refused():
    ex, w, clock = mk()
    await ex.start(background=False)
    await ex.submit([place(9, clock=clock)])
    clock.advance(0.5)
    w.height += 1
    await ex.submit([place(9, clock=clock)])
    a, b = w.sent[0][1], w.sent[1][1]
    assert (a.client_id, a.good_til_block) == (b.client_id, b.good_til_block) and len(w.orders) == 1
    rep = await ex.submit([place(9, px=601.0, clock=clock)])
    assert not rep.results[0].ok and rep.results[0].detail == "cid-reused-with-different-order"


async def test_sequence_mismatch_refreshes_from_the_chain_and_resends_once():
    ex, w, clock = mk()
    await ex.start(background=False)
    w.account = (7, 42)
    w.script = ["seq"]
    rep = await ex.submit([place(2, clock=clock)])
    assert rep.results[0].ok and ex.seq_mismatches == 1
    assert [s for _, _, s in w.sent] == [11, 11]                       # expected=11 from the error text, same order
    assert w.sent[0][1].client_id == w.sent[1][1].client_id
    w.script = ["seq", "seq"]
    clock.advance(1)
    rep = await ex.submit([place(3, clock=clock)])
    assert not rep.results[0].ok                                       # twice: given up, nothing guessed


async def test_unknown_outcome_settles_through_the_indexer_after_gtb_and_margin():
    ex, w, clock = mk()
    await ex.start(background=False)
    w.script = ["timeout", "timeout"]
    rep = await ex.submit([place(4, clock=clock)])
    assert rep.results[0].ok and rep.results[0].detail == "unknown-outcome"
    assert ex.unsettled("XMR") and 4 in ex.orders
    await ex.reconcile()
    assert ex.unsettled("XMR")                                         # not expired yet: unseen is not proof
    clock.advance(15 * ex.block_s + ex.expiry_margin_s + 1)
    await ex.reconcile()
    assert ex.unsettled("XMR")                                         # wall clock alone is not enough: the chain is at 1000
    w.height = 1000 + 15 + ex.expiry_margin_blocks
    await ex.reconcile()
    assert 4 not in ex.orders and not ex.unsettled("XMR")              # expired: gone


async def test_rejection_drops_the_order_and_an_authenticator_refusal_is_fatal():
    ex, w, clock = mk()
    await ex.start(background=False)
    w.script = [("reject", "insufficient collateral", 5)]
    rep = await ex.submit([place(6, clock=clock)])
    assert not rep.results[0].ok and 6 not in ex.orders and ex.fatal is None
    w.script = [("reject", "authenticator not authorized for message", 9)]
    rep = await ex.submit([place(7, clock=clock)])
    assert not rep.results[0].ok and ex.fatal and not ex.healthy()


async def test_stale_approval_halt_and_rate_limit():
    ex, w, clock = mk()
    await ex.start(background=False)
    a = place(1, clock=clock)
    clock.advance(3.0)
    rep = await ex.submit([a])
    assert rep.results[0].detail == "stale-approval" and not w.sent
    ex.halt_check = lambda: ("loss", False)
    rep = await ex.submit([place(2, clock=clock)])
    assert rep.results[0].detail == "halted-before-send"
    ex.halt_check = lambda: ("loss", True)                              # reduce-only exits stay possible
    rep = await ex.submit([place(3, reduce=True, clock=clock)])
    assert rep.results[0].ok
    ex.halt_check = None
    for i in range(10, 16):
        rep = await ex.submit([place(i, clock=clock)])
    assert rep.rate_limited and not rep.results[0].ok


async def test_a_size_under_one_step_is_refused_not_rounded_up():
    ex, w, clock = mk()
    await ex.start(background=False)
    rep = await ex.submit([place(1, size=0.004, clock=clock)])
    assert rep.results[0].detail == "below-step" and not w.sent


async def test_cancel_and_cancel_all_use_the_short_term_client_id():
    ex, w, clock = mk()
    await ex.start(background=False)
    await ex.submit([place(1, clock=clock)])
    cid = w.sent[0][1].client_id
    rep = await ex.submit([_mint(Cancel("XMR", 1)), _mint(Cancel("XMR", 99))])
    assert rep.results[0].ok and not rep.results[1].ok and rep.results[1].detail == "unknown-order"
    c = w.sent[1][1]
    assert c.client_id == cid and c.good_til_block >= w.sent[0][1].good_til_block
    assert ex.orders[1].status == "cancelling"
    await ex.reconcile()                                               # the indexer shows CANCELED
    assert 1 not in ex.orders
    rep = await ex.submit([_mint(CancelAll(None))])
    assert rep.results[0].detail == "nothing-to-cancel"


# ------------------------------------------------------------------------------------------------ reconcile / state
async def test_start_adopts_the_position_cancels_our_open_orders_and_ignores_old_fills():
    w = World()
    w.positions["XMR-USD"] = {"size": "-1.668", "side": "SHORT"}
    w.fills.append({"id": "old", "market": "XMR-USD", "side": "SELL", "liquidity": "TAKER", "price": "600",
                    "size": "1.668", "fee": "0.5", "orderId": "u0", "createdAt": "2026-11-08T00:00:00.000Z"})
    w.orders[777] = {"id": "u777", "clientId": "777", "status": "OPEN", "side": "SELL", "size": "1", "price": "700",
                     "totalFilled": "0", "ticker": "XMR-USD", "goodTilBlock": "1005", "orderFlags": "0"}
    w.orders[778] = {"id": "u778", "clientId": "778", "status": "OPEN", "side": "BUY", "size": "1", "price": "1",
                     "totalFilled": "0", "ticker": "XMR-USD", "goodTilBlock": "9999", "orderFlags": "64"}
    ex, _, _ = mk(w)
    fills = []
    ex.on_fill = fills.append
    await ex.start(background=False)
    assert ex.pos_units("XMR") == pytest.approx(-1.668) and ex.equity() == pytest.approx(767.0)
    assert fills == []                                                 # history is not a fill
    cancels = [o for k, o, _ in w.sent if k == "cancel"]
    assert [c.client_id for c in cancels] == [777]                     # ours cancelled; the long-term one is not ours
    assert len(ex.foreign_orders) == 1 and ex.agent_address == TRADER


async def test_liq_distance_matches_the_hand_formula():
    w = World()
    w.positions["XMR-USD"] = {"size": "-1.668", "side": "SHORT"}
    ex, _, _ = mk(w)
    await ex.start(background=False)
    # short: p_liq = (767 + 1.668*600) / (1.668 * 1.1) = 963.5; distance = 60.6% (the readiness audit's figure)
    assert ex.liq_distance_pct("XMR") == pytest.approx(60.6, abs=0.1)
    assert ex.liq_distance_pct("BTC") is None
    w.positions["XMR-USD"] = {"size": "1.0", "side": "LONG"}
    await ex.reconcile()
    ex.positions["XMR"] = 1.0
    # long: p_liq = (600 - 767)/(0.9) < 0 -> cannot liquidate by a fall
    assert ex.liq_distance_pct("XMR") == 0.0 or ex.liq_distance_pct("XMR") is None


async def test_healthy_follows_the_stream_and_the_indexer_read():
    ex, w, clock = mk()
    await ex.start(background=False)
    assert ex.healthy()
    ex._ws_connected = False
    assert not ex.healthy()
    ex._ws_connected = True
    clock.advance(ex.stale_s + 1)
    assert not ex.healthy()                                            # the indexer read went stale
    await ex.reconcile()
    assert ex.healthy()


async def test_ws_snapshot_and_channel_data_update_position_orders_and_fills():
    ex, w, clock = mk()
    await ex.start(background=False)
    fills = []
    ex.on_fill = fills.append
    await ex.submit([place(5, sell=True, clock=clock)])
    cid = w.sent[0][1].client_id
    ex.handle_ws({"type": "channel_data", "contents": {"orders": [{"id": "u1", "clientId": str(cid),
                                                                   "status": "BEST_EFFORT_OPENED"}]}})
    assert ex.orders[5].status == "open"
    fill = {"id": "f1", "market": "XMR-USD", "side": "SELL", "liquidity": "TAKER", "price": "600.1", "size": "1.5",
            "fee": "0.45", "orderId": "u1"}
    ex.handle_ws({"type": "channel_batch_data", "contents": [{"fills": [fill], "orders": [
        {"id": "u1", "clientId": str(cid), "status": "FILLED"}]}]})
    assert len(fills) == 1 and fills[0].cid == 5 and 5 not in ex.orders and ex.pos_units("XMR") == -1.5
    ex.handle_ws({"type": "channel_data", "contents": {"perpetualPositions": [{"market": "XMR-USD", "side": "SHORT",
                                                                               "size": "-1.5", "status": "OPEN"}]}})
    with pytest.raises(ConnectionError):
        ex.handle_ws({"type": "error", "message": "bad"})


async def test_resync_refreshes_sequence_height_and_state():
    ex, w, clock = mk()
    await ex.start(background=False)
    w.account, w.height = (7, 99), 5000
    w.positions["XMR-USD"] = {"size": "-2", "side": "SHORT"}
    ex.positions["XMR"] = 0.0
    await ex.resync()
    assert ex._seq == 99 and ex._h == 5000
    clock.advance(70)
    await ex.reconcile()
    assert ex.pos_units("XMR") == -2.0


async def test_stop_sweeps_open_orders_and_closes_the_signer():
    ex, w, clock = mk()
    await ex.start(background=False)
    w.fill_on_place = False
    await ex.submit([place(1, clock=clock)])
    await ex.stop()
    assert any(k == "cancel" for k, _, _ in w.sent) and ex.signer.closed


# ------------------------------------------------------------------------------------------------ the live gate
def dydx_cfg(tmp_path, primary="dydx", hedge="mainnet", entry="taker"):
    cfg = make_cfg(tmp_path, primary_env=primary, hedge_env=hedge)
    cfg["dn"]["entry"]["mode"] = entry
    return cfg


def test_gate_paper_is_always_open_and_a_non_taker_dydx_config_is_refused(tmp_path):
    cfg = dydx_cfg(tmp_path, entry="maker")
    dncfg.check_pair_gate(cfg, "paper", False)
    for mode in ("testnet", "live"):
        with pytest.raises(EnvError, match="taker-only"):
            dncfg.check_pair_gate(cfg, mode, mode == "live")
    cfg = dydx_cfg(tmp_path)
    cfg["dn"]["exit_mode"] = "maker"
    with pytest.raises(EnvError, match="exit_mode"):
        dncfg.check_pair_gate(cfg, "live", True)


def test_gate_testnet_pair_refused_because_xmr_is_not_on_lighter_testnet(tmp_path):
    cfg = dydx_cfg(tmp_path, primary="dydx_testnet", hedge="testnet")
    cfg["markets"] = ["XMR"]
    with pytest.raises(EnvError, match="does not exist on testnet.*adapter selftest"):
        dncfg.check_pair_gate(cfg, "testnet", False)
    cfg["markets"] = ["ETH"]                                           # a market both legs have: allowed
    dncfg.check_pair_gate(cfg, "testnet", False)
    with pytest.raises(EnvError, match="--live"):
        dncfg.check_pair_gate(cfg, "testnet", True)


def test_gate_live_refusals_each_and_the_all_flags_path(tmp_path):
    cfg = dydx_cfg(tmp_path)
    cfg["markets"] = ["XMR"]
    steps = [
        (lambda c: None, "live trading is OFF.*key 1"),
        (lambda c: c.update(live=True), "--live flag"),
    ]
    with pytest.raises(EnvError, match="key 1"):
        dncfg.check_pair_gate(cfg, "live", True)
    cfg["live"] = True
    with pytest.raises(EnvError, match="--live flag"):
        dncfg.check_pair_gate(cfg, "live", False)
    with pytest.raises(EnvError, match="dydx.eligibility_confirmed"):
        dncfg.check_pair_gate(cfg, "live", True)
    cfg["dydx"] = {"eligibility_confirmed": True, "eligibility_reference": ""}
    with pytest.raises(EnvError, match="dydx.eligibility_confirmed"):
        dncfg.check_pair_gate(cfg, "live", True)                       # a flag without a reference
    cfg["dydx"]["eligibility_reference"] = "read dYdX terms 9 Nov"
    with pytest.raises(EnvError, match="lighter.eligibility_confirmed"):
        dncfg.check_pair_gate(cfg, "live", True)
    cfg["lighter"] = {"eligibility_confirmed": True, "eligibility_reference": "", "account_allocation": "xmr-hedge"}
    with pytest.raises(EnvError, match="lighter.eligibility_confirmed"):
        dncfg.check_pair_gate(cfg, "live", True)
    cfg["lighter"] = {"eligibility_confirmed": True, "eligibility_reference": "read Lighter ToS 9 Nov"}
    with pytest.raises(EnvError, match="account_allocation: xmr-hedge"):
        dncfg.check_pair_gate(cfg, "live", True)
    cfg["lighter"]["account_allocation"] = "carry"
    with pytest.raises(EnvError, match="account_allocation: xmr-hedge"):
        dncfg.check_pair_gate(cfg, "live", True)
    cfg["lighter"]["account_allocation"] = "xmr-hedge"
    dncfg.check_pair_gate(cfg, "live", True)                           # every flag set: open
    cfg["dydx"]["eligibility_confirmed"] = False
    with pytest.raises(EnvError, match="dydx.eligibility_confirmed"):
        dncfg.check_pair_gate(cfg, "live", True)


def test_no_shipped_config_sets_an_eligibility_flag():
    import yaml
    for f in ROOT.glob("config*.yaml"):
        d = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        assert not (d.get("dydx") or {}).get("eligibility_confirmed"), f
        assert not (d.get("lighter") or {}).get("eligibility_confirmed"), f
        assert not d.get("live"), f


# ------------------------------------------------------------------------------------------------ credentials
GOOD = {"DYDX_ENV": "dydx_testnet", "DYDX_ADDRESS": OWNER, "DYDX_TRADER_PRIVATE_KEY": KEY, "DYDX_AUTHENTICATOR_ID": "3"}


def write_env(tmp_path, d):
    (tmp_path / ".env").write_text("\n".join(f"{k}={v}" for k, v in d.items()) + "\n", encoding="utf-8")
    return tmp_path


def test_credentials_load_register_the_key_and_never_print_it(tmp_path):
    c = load_dydx_creds(write_env(tmp_path, GOOD), environ={})
    assert c.address == OWNER and c.subaccount == 0 and c.authenticator_id == 3 and c.env == "dydx_testnet"
    assert KEY not in repr(c) and KEY not in str(c)
    assert KEY in SecretFilter._secrets


@pytest.mark.parametrize("extra", [
    {"DYDX_MNEMONIC": "abandon " * 11 + "about"},
    {"SOMETHING": " ".join(["legal"] * 12)},
    {"WORDS": " ".join(["winner"] * 24)},
    {"DYDX_OWNER_PRIVATE_KEY": KEY},
    {"DYDX_PRIVATE_KEY": "cd" * 32},
    {"MNEMONIC": "x"},
    {"WALLET_SEED": "x"},
])
def test_a_mnemonic_or_owner_key_anywhere_in_env_is_refused(tmp_path, extra):
    with pytest.raises(EnvError, match="TRADE-ONLY"):
        load_dydx_creds(write_env(tmp_path, {**GOOD, **extra}), environ={})


def test_a_mnemonic_in_the_process_environment_is_refused_too(tmp_path):
    with pytest.raises(EnvError, match="environment"):
        load_dydx_creds(write_env(tmp_path, GOOD), environ={"DYDX_MNEMONIC": "x y"})


@pytest.mark.parametrize("bad", [{"DYDX_ENV": "mainnet"}, {"DYDX_ADDRESS": "0x" + "1" * 40},
                                 {"DYDX_TRADER_PRIVATE_KEY": "abc"}, {"DYDX_AUTHENTICATOR_ID": "x"},
                                 {"DYDX_SUBACCOUNT": "999"}])
def test_bad_credentials_are_refused(tmp_path, bad):
    with pytest.raises(ConfigError):
        load_dydx_creds(write_env(tmp_path, {**GOOD, **bad}), environ={})
    with pytest.raises(ConfigError):
        load_dydx_creds(tmp_path / "missing", environ={})


def test_dn_app_key_sets_know_the_trader_key():
    from lbot.dn_app import TRADING_KEYS, check_no_wallet_key
    assert "DYDX_TRADER_PRIVATE_KEY" in TRADING_KEYS
    check_no_wallet_key(Path(__file__).parent / "nonexistent")        # no .env: fine


def test_dn_app_wallet_check_allows_the_trader_key_and_refuses_a_mnemonic(tmp_path):
    from lbot.dn_app import check_no_wallet_key
    write_env(tmp_path, GOOD)
    check_no_wallet_key(tmp_path)
    write_env(tmp_path, {**GOOD, "DYDX_MNEMONIC": "x"})
    with pytest.raises(EnvError):
        check_no_wallet_key(tmp_path)


# ------------------------------------------------------------------------------------------------ paper never loads the client
def test_paper_and_the_adapter_never_import_dydx_v4_client():
    code = ("import sys, asyncio\n"
            "import lbot.dn_app, lbot.dydx, lbot.dydx_exchange, lbot.dydx_signer, lbot.dydx_creds, lbot.dydx_selftest\n"
            "from lbot.strategies import dn_config\n"
            "from lbot.dydx_exchange import MarketParams\n"
            "assert 'dydx_v4_client' not in sys.modules\n"
            "assert 'v4_proto' not in sys.modules\n"
            "print('clean')")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "clean" in r.stdout, r.stderr[-500:]


def test_only_the_signer_module_mentions_the_client_import():
    for f in (ROOT / "lbot").glob("*.py"):
        if f.name in ("dydx_signer.py",):
            continue
        txt = f.read_text(encoding="utf-8")
        assert "import dydx_v4_client" not in txt and "from dydx_v4_client" not in txt, f


# ------------------------------------------------------------------------------------------------ selftest end to end
async def test_selftest_passes_against_the_fake_world_and_refuses_mainnet(tmp_path, capsys):
    from lbot import dydx_selftest
    from lbot.dydx_selftest import run_selftest
    w = World(testnet=True)
    w.fill_on_place = False

    # make the crossing IOC (step 6) and the reduce-only (step 7) fill; the far IOC and the resting probe do not
    async def step(kind, obj, sequence, _orig=w._step):
        if kind == "place" and obj.tif == "ioc":
            w.fill_on_place = obj.price_f > 300 and abs(obj.price_f - 600 * 0.5) > 1
        return await _orig(kind, obj, sequence)
    w._step = step
    c = creds()
    signer = FakeSigner(w)
    ev = []
    rc = await run_selftest(tmp_path, creds=c, signer=signer, rest=w, wait_s=3.0, poll_s=0.01,
                            background=False)
    out = capsys.readouterr().out
    assert rc == 0, out
    for s in ("1 keys", "2 market params", "3 start", "4 far IOC", "5 resting+cancel", "6 crossing IOC",
              "7 reduce-only", "8 trade-only"):
        assert f"| {s} | PASS |" in out, out
    w.withdraw_result = type(w.withdraw_result)(0, "")                 # a key that CAN withdraw must fail step 8
    w.positions.clear()
    rc = await run_selftest(tmp_path, creds=c, signer=FakeSigner(w), rest=w, wait_s=2.0, poll_s=0.01, background=False)
    assert rc == 1 and "NOT trade-only" in capsys.readouterr().out
    rc = await run_selftest(tmp_path, creds=creds("dydx"), signer=signer, rest=w)
    assert rc == 2


def test_the_production_adapter_has_no_withdraw_or_transfer_call():
    """Only the signer (selftest probe) and the selftest may call a withdrawal; the adapter the bot trades through never."""
    import re
    call = re.compile(r"\w*(withdraw|transfer)\w*\s*\(", re.I)
    for name in ("dydx_exchange.py", "dydx_creds.py"):
        for i, line in enumerate((ROOT / "lbot" / name).read_text(encoding="utf-8").splitlines(), 1):
            assert not call.search(line), (name, i, line)


async def test_dn_app_builds_the_dydx_adapter_and_checks_the_trader_key(tmp_path):
    from lbot.dn_app import DnApp
    cfg = dydx_cfg(tmp_path, primary="dydx_testnet", hedge="testnet")
    app = DnApp(cfg, "testnet", False)
    app.denv, app.tx_feed = DYDX_ENVS["dydx_testnet"], FakeFeed()
    ex = await app._dydx_exchange(creds(), {"XMR": XmrSpec()}, {"XMR": 5.0})
    assert isinstance(ex, DydxExchange) and ex.mode == "testnet" and ex.env.name == "dydx_testnet"
    assert ex.ids.state.name.startswith("dn-testnet-dydx-clientid-")
    ex.agent_address = TRADER
    app.venue = "paper"
    await app._check_keys(ex, None, None, None)
    ex.agent_address = None
    with pytest.raises(EnvError, match="no trader address"):
        await app._check_keys(ex, None, None, None)


# ------------------------------------------------------------------------------------------------ fix round
async def test_an_unknown_send_then_a_refused_retry_settles_through_the_indexer():
    ex, w, clock = mk()
    await ex.start(background=False)
    w.script = ["timeout_after_accept", ("reject", "something nobody documented", 11)]
    rep = await ex.submit([place(9, clock=clock)])
    assert rep.results[0].ok and rep.results[0].detail == "unknown-outcome" and ex.unsettled("XMR")
    await ex.reconcile()                                               # the indexer shows the order (CANCELED IOC row)
    assert 9 not in ex.orders and not ex.unsettled("XMR")


def test_owner_address_name_is_not_a_false_positive_but_owner_keys_are():
    check_no_owner_key({"DYDX_OWNER_ADDRESS": OWNER})
    for k in ("DYDX_OWNER_PRIVATE_KEY", "DYDX_OWNER_KEY", "DYDX_WALLET_SECRET"):
        with pytest.raises(EnvError):
            check_no_owner_key({k: "x"})


def test_raw_env_scan_finds_commented_and_bare_secrets_without_printing_them(tmp_path):
    from lbot.dn_app import check_no_wallet_key
    phrase = " ".join(["legal"] * 11 + ["winner"])
    for body in (f"# {phrase}\n", f"{phrase}\n", f"#old=0x{'cd' * 32}\n", f"X={'ef' * 32}\n"):
        (tmp_path / ".env").write_text(body + f"DYDX_TRADER_PRIVATE_KEY={KEY}\n", encoding="utf-8")
        with pytest.raises(EnvError) as e:
            check_no_wallet_key(tmp_path)
        assert phrase not in str(e.value) and "cd" * 32 not in str(e.value) and "ef" * 32 not in str(e.value)
        with pytest.raises(EnvError):
            load_dydx_creds(tmp_path, environ={})
    (tmp_path / ".env").write_text(f"# just a note about the bot\nDYDX_TRADER_PRIVATE_KEY={KEY}\n", encoding="utf-8")
    check_no_wallet_key(tmp_path)


@pytest.mark.parametrize("junk", [None, False, 0, "  "])
def test_txflow_permission_reference_must_be_a_real_string(tmp_path, junk):
    cfg = make_cfg(tmp_path, hedge_env="rh")
    cfg.update({"live": True, "txflow": {"bot_permission_confirmed": True, "permission_reference": "x"}})
    dncfg.check_pair_gate(cfg, "live", True)
    cfg["txflow"]["permission_reference"] = junk
    with pytest.raises(EnvError):
        dncfg.check_pair_gate(cfg, "live", True)


async def test_non_finite_and_non_positive_inputs_are_refused():
    ex, w, clock = mk()
    await ex.start(background=False)
    for i, (px, sz) in enumerate([(float("inf"), 1.0), (-1.0, 1.0), (600.0, 0.0), (600.0, float("inf"))]):
        rep = await ex.submit([place(30 + i, px=px, size=sz, clock=clock)])
        assert rep.results[0].detail == "bad-price-or-size"
    assert not w.sent
