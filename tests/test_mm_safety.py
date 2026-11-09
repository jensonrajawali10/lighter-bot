"""MM mainnet-readiness safety lane: flatten veto, missing marks, own-orders-only reconcile, pair-bot mutex,
kill files, flatten-on-exit, restart / reconnect / idempotent submits, hard ceilings, stall + alerts.

Everything here runs against the paper exchange or tests/fake_lighter.py: no network, no keys, no orders."""
import asyncio
import copy
import json

import pytest

from conftest import BTC, build_engine, make_ref, refresh, set_book
from fake_lighter import FakeLighter
from lbot import alerts
from lbot import config as cfgmod
from lbot.app import App
from lbot.config import Creds
from lbot.console import handle
from lbot.engine import CID_RESERVE, CidExhausted, Engine
from lbot.envs import ENVS, EnvError
from lbot.journal import Journal
from lbot.lighter_exchange import LighterExchange
from lbot.orders import CID_FLOOR, MAX_CLIENT_ORDER_INDEX, Fill, Place, is_own_cid
from lbot.ratelimit import SlidingWindow
from lbot.risk import RiskManager, Veto
from lbot.suspend import SuspendDetector
from test_engine import settle, step

PRICES = {"BTC": 80000.5, "ETH": 2400.05, "SOL": 100.005}
OWN = 10 ** 13                                     # an own-range client index (CID_FLOOR <= cid <= 2**48 - 1)


# ------------------------------------------------------------------------------------------ helpers
def long_btc(eng, clock, usd=400.0):
    eng.ex.book.apply(Fill("BTC", False, 80000.0, usd / 80000.0, clock.t, 0))


def flat(eng, sym="BTC"):
    return abs(eng.pos_units(sym)) < 1e-9


@pytest.fixture
def rec(monkeypatch):
    """A recording stand-in for lbot.alerts."""
    calls = {"alert": [], "heartbeat": [], "configure": [], "flush": 0}
    monkeypatch.setattr(alerts, "alert", lambda level, key, text: calls["alert"].append((level, key, text)))
    monkeypatch.setattr(alerts, "heartbeat", lambda ok=True, note="": calls["heartbeat"].append((ok, note)))
    monkeypatch.setattr(alerts, "configure", lambda *a, **k: calls["configure"].append((a, k)))
    monkeypatch.setattr(alerts, "flush", lambda timeout_s=3.0: calls.__setitem__("flush", calls["flush"] + 1))
    return calls


def alert_keys(rec, level=None):
    return [k for lv, k, _ in rec["alert"] if level is None or lv == level]


def fl_order(cid, order_index=None, sym_id=None, price="80500.0", is_ask=True, size="0.001"):
    return {"market_index": sym_id if sym_id is not None else BTC.market_id, "client_order_index": cid,
            "is_ask": is_ask, "price": price, "remaining_base_amount": size, "initial_base_amount": size,
            "status": "open", "order_index": order_index if order_index is not None else 10_000 + cid % 1000,
            "reduce_only": False, "time_in_force": "post-only"}


async def build_live(cfg, feed, clock, tmp_path, preload=None, mode="testnet"):
    """test_live_path.build, with a hook to put things on the fake venue BEFORE the bot starts."""
    fl = FakeLighter(feed, feed.specs, clock=clock)
    if preload:
        preload(fl)
    lim = SlidingWindow(60, clock=clock)
    ex = LighterExchange(env=ENVS["testnet"], creds=Creds("testnet", 7, 5, "k" * 64), specs=feed.specs, feed=feed,
                         rest=fl, limiter=lim, cfg=cfg, mode=mode, signer=fl, clock=clock)
    fl.push = ex.handle_account_msg
    risk = RiskManager(cfgmod.risk_params(cfg), 500.0, feed.specs, tmp_path, clock=clock)
    ex.approver = risk.approve
    ex.halt_check = risk.halted
    ref = make_ref(clock, cfg, feed)
    eng = Engine(name="main", cfg=cfg, mode=mode, specs=feed.specs, feed=feed, ref=ref, exchange=ex, risk=risk,
                 journal=Journal(tmp_path / "logs", prefix="m"), limiter=lim, clock=clock)
    await ex.start(background=False)
    return eng, ex, fl


def creates(fl):
    return [tx for b in fl.sent for tx in b if tx["kind"] == "create"]


def cancels(fl):
    return [tx for b in fl.sent for tx in b if tx["kind"] == "cancel"]


def make_app(cfg, mode, eng):
    app = App(cfg, mode, False)
    app.engines = {eng.name: eng}
    return app


# ============================================================================== 1. flatten veto
def test_risk_exempts_reduce_only_ioc_from_max_order_usd_but_nothing_else(cfg, clock, tmp_path):
    from test_risk import View
    r = RiskManager(cfgmod.risk_params(cfg), 500.0, {"BTC": BTC}, tmp_path, clock=clock)
    v = View(clock)
    r.view = v
    assert r.p["max_order_usd"] == 150.0
    v.pos["BTC"] = 0.005                                   # long $400 at the mark
    r.approve(Place("BTC", True, v.mark("BTC") * 0.9995, 0.005, 1, "ioc", True, "flatten"))     # $400 IOC passes
    with pytest.raises(Veto) as e:                          # a post-only order of that size is still capped
        r.approve(Place("BTC", True, v.fair("BTC") * 1.0005, 0.005, 2, "post_only", True, "reduce"))
    assert e.value.reason == "max-order-usd"
    with pytest.raises(Veto) as e:                          # reduce-only: never bigger than the position
        r.approve(Place("BTC", True, v.mark("BTC") * 0.9995, 0.01, 3, "ioc", True, "flatten"))
    assert e.value.reason == "reduce-only-wrong-way"
    with pytest.raises(Veto) as e:                          # and the slippage limit still prices it
        r.approve(Place("BTC", True, v.mark("BTC") * 0.99, 0.005, 4, "ioc", True, "flatten"))
    assert e.value.reason == "unwind-slippage"
    with pytest.raises(Veto) as e:                          # an IOC that would open risk is refused outright
        r.approve(Place("BTC", False, v.mark("BTC") * 1.0005, 0.001, 5, "ioc", False, "unwind"))
    assert e.value.reason == "ioc-must-reduce"


@pytest.mark.asyncio
async def test_daily_loss_halt_flattens_a_400_usd_position_over_the_150_order_cap(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    eng.risk.loss_halt = "daily loss 16.00 USD <= -15.00"
    await settle(eng, clock, feed, 60)
    assert flat(eng) and eng.live_orders() == []
    assert eng.risk.vetoes.get("max-order-usd", 0) == 0
    assert max(f.price * f.size for f in eng.ex.fills if not f.maker) == pytest.approx(400.0, rel=0.01)


@pytest.mark.asyncio
async def test_ctl_flatten_flattens_a_400_usd_position_over_the_150_order_cap(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    app = make_app(cfg, "paper", eng)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    assert "paused" in await handle(app, "flatten")
    await settle(eng, clock, feed, 60)
    assert flat(eng) and eng.risk.vetoes.get("max-order-usd", 0) == 0


@pytest.mark.asyncio
async def test_52002_reduce_only_exit_flattens_a_400_usd_position_over_the_150_order_cap(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    eng.ex.fatal = "Standard trading limit reached"        # what the venue adapter sets on error 52002
    await settle(eng, clock, feed, 60)
    assert eng.risk.halted() and flat(eng) and eng.risk.vetoes.get("max-order-usd", 0) == 0


@pytest.mark.asyncio
async def test_flatten_on_the_venue_sends_one_whole_reduce_only_ioc(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    fl.positions["BTC"] = 0.005
    ex.positions["BTC"] = 0.005
    eng.risk.exchange_halt = None
    ex.fatal = "Standard trading limit reached"
    await settle(eng, clock, feed, 60)
    ioc = [tx for tx in creates(fl) if not tx["post_only"]]
    assert len(ioc) == 1 and ioc[0]["reduce_only"] and abs(fl.positions["BTC"]) < 1e-9


# ============================================================================== 2. missing marks
@pytest.mark.asyncio
async def test_paper_equity_uses_the_last_trusted_mark_while_the_book_is_missing(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    set_book(feed, "BTC", [(78999.0, 1.0)], [(79000.0, 1.0)], clock.t, nonce=5)
    await settle(eng, clock, feed, 3)
    eq = eng.ex.equity()
    assert eq == pytest.approx(500.0 + 0.005 * (78999.5 - 80000.0), abs=1e-6)
    feed.books["BTC"].reset()                                 # feed reconnect: no mid
    assert eng.ex.equity() == pytest.approx(eq)               # NOT 500: the position keeps its last mark
    assert eng.ex.marks_missing() == []
    assert eng.trusted_equity() is None                       # but no loss decision on a book that is gone
    clock.advance(301)                                        # the last mark is now too old to stand in
    assert eng.ex.marks_missing() == ["BTC"]


@pytest.mark.asyncio
async def test_missing_mark_never_fires_a_loss_halt_and_blocks_the_day_roll(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    await settle(eng, clock, feed, 3)
    day0, start0 = eng.risk.day_key, eng.risk.start_equity
    eng.ex.capital -= 40.0                                    # equity far below the limit
    feed.books["BTC"].reset()
    for _ in range(300):                                      # 60 s with the book missing: no halt, ever
        await step(eng, clock, feed, 0.2, fresh=False)
    assert eng.risk.loss_halt is None and eng.risk.halted() is None
    # across 00:00 UTC with the book still missing: the day does not roll on equity that lacks a mark
    clock.t = (int(clock.t) // 86400 + 1) * 86400 + 5
    await step(eng, clock, feed, 0.2, fresh=False)
    assert eng.risk.day_key == day0 and eng.risk.start_equity == start0
    set_book(feed, "BTC", [(80000.0, 1.0)], [(80001.0, 1.0)], clock.t, nonce=9)
    await settle(eng, clock, feed, 5)
    assert eng.risk.day_key != day0 and eng.risk.start_equity == pytest.approx(eng.ex.equity(), abs=1.0)
    assert eng.risk.loss_halt is None                        # the new day starts from the real equity


@pytest.mark.asyncio
async def test_a_loss_must_hold_for_the_confirm_window(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    assert eng.rp["loss_confirm_s"] == 20.0
    await settle(eng, clock, feed, 25)
    eng.ex.capital -= 20.0                                    # past the 15 USD limit ...
    await settle(eng, clock, feed, 50)                        # ... for 10 s
    assert eng.risk.halted() is None
    eng.ex.capital += 20.0                                    # the glitch passes
    await settle(eng, clock, feed, 20)
    assert eng.risk.halted() is None and eng._loss_seen is None
    eng.ex.capital -= 20.0                                    # a real loss
    await settle(eng, clock, feed, 80)                        # 16 s: not yet
    assert eng.risk.halted() is None
    await settle(eng, clock, feed, 40)
    assert eng.risk.halted() and "daily loss" in eng.risk.halted()[0]


@pytest.mark.asyncio
async def test_lighter_equity_uses_the_last_trusted_mid_and_reports_missing_marks(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path)
    fl.positions["BTC"] = 0.01
    await ex.reconcile()
    set_book(feed, "BTC", [(78999.0, 1.0)], [(79000.0, 1.0)], clock.t, nonce=5)
    eq = ex.equity()
    assert eq == pytest.approx(500.0 + 0.01 * (78999.5 - 80000.5), abs=1e-6)
    feed.books["BTC"].reset()
    assert ex.equity() == pytest.approx(eq) and ex.marks_missing() == []
    clock.advance(400)
    assert ex.marks_missing() == ["BTC"]
    assert ex.equity() == pytest.approx(500.0)                # the adjustment cannot be made: flagged, not trusted
    assert eng.trusted_equity() is None


# ============================================================================== 3. cid-0 reconcile
@pytest.mark.asyncio
async def test_reconcile_cancels_only_orders_it_can_identify_as_its_own(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path)
    fl.orders[4242] = fl_order(0, order_index=4242)            # placed by hand: client index 0
    fl.orders[777] = fl_order(777, order_index=9)              # someone else's small client index
    fl.orders[OWN + 5] = fl_order(OWN + 5, order_index=11)     # ours, from a run that crashed
    for _ in range(3):
        clock.advance(61)
        await ex.reconcile()
    assert 4242 in fl.orders and 777 in fl.orders             # left alone, not cancelled every 60 s
    assert OWN + 5 not in fl.orders                           # the identifiable orphan was cancelled
    assert [tx["cid"] for tx in cancels(fl)] == [OWN + 5]


@pytest.mark.asyncio
async def test_startup_sweep_still_clears_everything_on_the_bots_markets(feed, cfg, clock, tmp_path):
    def pre(fl):
        fl.orders[4242] = fl_order(0, order_index=4242)
        fl.orders[OWN + 5] = fl_order(OWN + 5, order_index=11)
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path, preload=pre)
    assert fl.orders == {}                                    # the documented startup orphan sweep


def test_own_cid_range():
    assert not is_own_cid(0) and not is_own_cid(777) and is_own_cid(CID_FLOOR) and is_own_cid(MAX_CLIENT_ORDER_INDEX)
    assert not is_own_cid(MAX_CLIENT_ORDER_INDEX + 1)


# ============================================================================== 4. mutex
@pytest.mark.asyncio
@pytest.mark.parametrize("env_name", ["testnet", "txflow_testnet"])
async def test_testnet_refuses_to_start_while_a_pair_bot_holds_its_mutex(monkeypatch, cfg, env_name):
    import lbot.app as appmod
    asked = []
    monkeypatch.setattr(appmod.singleton, "acquire", lambda name, fail_closed=False: True)
    monkeypatch.setattr(appmod.singleton, "held_elsewhere",
                        lambda name: asked.append(name) or name == "Global\\lbot-dn-testnet-bot")
    monkeypatch.setattr(cfgmod, "load_creds", lambda root=None: Creds("testnet", 7, 5, "k" * 64))
    monkeypatch.setattr(cfgmod, "load_txflow_creds",
                        lambda root=None: cfgmod.TxFlowCreds("txflow_testnet", "0x" + "1" * 40, "k" * 64))
    c = copy.deepcopy(cfg)
    c["env"], c["mode"] = env_name, "testnet"
    if env_name == "txflow_testnet":
        c["markets"] = ["BTC"]
    app = App(c, "testnet", False)
    with pytest.raises(EnvError, match="pair bot is running in testnet mode"):
        await app.build()
    assert asked == ["Global\\lbot-dn-testnet-bot"]


@pytest.mark.asyncio
async def test_a_pair_bot_of_the_other_mode_does_not_block(monkeypatch, cfg):
    import lbot.app as appmod
    monkeypatch.setattr(appmod.singleton, "acquire", lambda name, fail_closed=False: True)
    monkeypatch.setattr(appmod.singleton, "held_elsewhere", lambda name: name == "Global\\lbot-dn-live-bot")
    monkeypatch.setattr(cfgmod, "load_creds", lambda root=None: Creds("testnet", 7, 5, "k" * 64))
    c = copy.deepcopy(cfg)
    c["env"], c["mode"] = "testnet", "testnet"
    app = App(c, "testnet", False)
    try:
        await asyncio.wait_for(app.build(), 0.01)             # gets PAST the mutex check (then needs the network)
    except EnvError as e:
        assert "pair bot" not in str(e)
    except Exception:  # noqa: BLE001 - the network read after the mutex check: not what this test is about
        pass


# ============================================================================== 5. kill switch + flatten on exit
@pytest.mark.asyncio
async def test_flatten_file_flattens_a_400_usd_position_writes_the_marker_and_exits_0(feed, cfg, clock, rec):
    eng = build_engine(cfg, feed, clock)
    app = make_app(cfg, "paper", eng)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    (app.root / "FLATTEN").write_text("")
    await settle(eng, clock, feed, 60)
    assert flat(eng) and eng.live_orders() == [] and eng.finished == "flattened"
    await asyncio.wait_for(app.watch(None), 5)
    marker = json.loads((app.root / "logs" / f"flattened-{app.channel}.json").read_text())
    assert marker["ok"] is True and marker["t"] > 0 and set(marker["positions"]) == {"BTC", "ETH", "SOL"}
    assert abs(marker["positions"]["BTC"]) < 1e-9
    assert app.exit_code == 0 and app.clean_exit == "kill-file"
    assert "kill:flatten-file" in alert_keys(rec, "warn")


@pytest.mark.asyncio
async def test_a_bot_that_starts_with_flatten_present_starts_flatten_only(feed, cfg, clock, tmp_path):
    (tmp_path / "FLATTEN").write_text("")
    eng = build_engine(cfg, feed, clock)
    long_btc(eng, clock)
    assert eng.risk.halted() == ("FLATTEN file", True)
    await settle(eng, clock, feed, 60)
    assert flat(eng) and eng.finished == "flattened"
    assert eng.ex.submitted >= 1 and all(o.tag != "quote" for o in eng.live_orders())
    assert not any(f.maker for f in eng.ex.fills)             # it never quoted: only the reduce-only exit traded


@pytest.mark.asyncio
async def test_flatten_beats_stop(feed, cfg, clock, tmp_path):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    (tmp_path / "STOP").write_text("")
    (tmp_path / "FLATTEN").write_text("")
    assert eng.risk.halted() == ("FLATTEN file", True)
    await settle(eng, clock, feed, 60)
    assert flat(eng) and eng.finished == "flattened"          # not "stop" with $400 still open


@pytest.mark.asyncio
async def test_stop_alone_cancels_keeps_positions_and_exits_0(feed, cfg, clock, tmp_path, rec):
    eng = build_engine(cfg, feed, clock)
    app = make_app(cfg, "paper", eng)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    (tmp_path / "STOP").write_text("")
    await settle(eng, clock, feed, 30)
    assert eng.finished == "stop" and eng.live_orders() == [] and eng.pos_units("BTC") > 0
    await asyncio.wait_for(app.watch(None), 5)
    assert app.exit_code == 0 and not (tmp_path / "logs" / f"flattened-{app.channel}.json").exists()
    assert "kill:stop-file" in alert_keys(rec, "warn")


@pytest.mark.asyncio
async def test_flatten_that_cannot_complete_keeps_trying_alerts_crit_and_never_exits(feed, cfg, clock, tmp_path, rec):
    cfg["exit"]["flatten_timeout_s"] = 5.0
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    feed.books["BTC"].reset()                                 # no book: no reduce-only exit possible
    (tmp_path / "FLATTEN").write_text("")
    await settle(eng, clock, feed, 80, prices=PRICES)         # 16 s
    assert eng.finished is None and not flat(eng)
    assert alert_keys(rec, "crit") == ["flatten-incomplete"]  # once, not every tick
    set_book(feed, "BTC", [(80000.0, 1.0)], [(80001.0, 1.0)], clock.t, nonce=11)
    await settle(eng, clock, feed, 60)
    assert flat(eng) and eng.finished == "flattened"


def clean_exit_app(cfg, feed, clock, flatten, tmp_path):
    c = copy.deepcopy(cfg)
    c["exit"]["flatten_on_exit"] = flatten
    eng = build_engine(c, feed, clock)
    return eng, make_app(c, "paper", eng)


@pytest.mark.asyncio
@pytest.mark.parametrize("flatten", [True, False])
async def test_clean_exit_flattens_only_when_flatten_on_exit_is_true(feed, cfg, clock, tmp_path, rec, flatten):
    eng, app = clean_exit_app(cfg, feed, clock, flatten, tmp_path)
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    app.request_clean_exit("deadline")

    done = []

    async def drive():                                        # the engine task, on the fake clock
        while not done:
            await step(eng, clock, feed, 0.2)
            await asyncio.sleep(0)

    async def stop():
        await app.shutdown()
        done.append(1)
    await asyncio.gather(stop(), drive())
    assert app.exit_code == 0
    assert flat(eng) == flatten                               # flat if it flattened; position kept if not
    assert ("info", "exit:clean") in [(lv, k) for lv, k, _ in rec["alert"]] and rec["flush"] == 1


@pytest.mark.asyncio
async def test_a_clean_exit_that_cannot_flatten_alerts_crit_and_exits_nonzero(feed, cfg, clock, tmp_path, rec):
    cfg["exit"]["flatten_timeout_s"] = 0.5
    eng, app = clean_exit_app(cfg, feed, clock, True, tmp_path)
    app.cfg["exit"]["flatten_timeout_s"] = 0.5
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    feed.books["BTC"].reset()
    app.request_clean_exit("console")
    await app.shutdown()                                      # nothing drives the engine: it cannot get flat
    assert app.exit_code == 3 and "flatten-incomplete" in alert_keys(rec, "crit")
    assert eng.pos_units("BTC") > 0


@pytest.mark.asyncio
async def test_crash_and_signals_never_flatten(feed, cfg, clock, tmp_path, rec):
    eng, app = clean_exit_app(cfg, feed, clock, True, tmp_path)   # flatten_on_exit true: still no flatten
    await settle(eng, clock, feed, 25)
    long_btc(eng, clock)
    n = eng.ex.submitted

    async def boom():
        raise RuntimeError("engine died")
    app.tasks = [asyncio.create_task(boom(), name="engine-t")]
    await asyncio.sleep(0.01)
    await asyncio.wait_for(app.watch(None), 5)
    assert app.exit_code == 1 and app.clean_exit is None      # a crash: the supervisor restarts, the bot adopts
    await app.shutdown()
    assert eng.pos_units("BTC") > 0 and not any(f for f in eng.ex.fills if not f.maker)
    assert "exit:clean" not in alert_keys(rec)
    # SIGINT / SIGTERM set stop_event only: a clean_exit reason is never set, so nothing flattens
    eng2, app2 = clean_exit_app(cfg, feed, clock, True, tmp_path)
    long_btc(eng2, clock)
    app2.stop_event.set()
    await asyncio.wait_for(app2.watch(None), 5)
    await app2.shutdown()
    assert app2.exit_code == 0 and eng2.pos_units("BTC") > 0


def test_flatten_on_exit_defaults_follow_the_mode(cfg):
    assert cfgmod.flatten_on_exit(cfg, "paper") is False
    assert cfgmod.flatten_on_exit(cfg, "testnet") is True and cfgmod.flatten_on_exit(cfg, "live") is True
    c = copy.deepcopy(cfg)
    c["exit"]["flatten_on_exit"] = True
    assert cfgmod.flatten_on_exit(c, "paper") is True
    c["exit"]["flatten_on_exit"] = False
    assert cfgmod.flatten_on_exit(c, "live") is False


@pytest.mark.asyncio
async def test_console_exit_requests_a_clean_exit(feed, cfg, clock):
    eng = build_engine(cfg, feed, clock)
    app = make_app(cfg, "paper", eng)
    out = await handle(app, "exit")
    assert app.clean_exit == "console" and "clean exit requested" in out


# ============================================================================== 6. restart, reconnect, idempotent ids
@pytest.mark.asyncio
async def test_start_adopts_venue_positions_and_sweeps_orphans(feed, cfg, clock, tmp_path):
    def pre(fl):
        fl.positions["BTC"] = 0.003
        fl.orders[OWN + 1] = fl_order(OWN + 1)
        fl.orders[4242] = fl_order(0, order_index=4242)
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path, preload=pre)
    assert ex.pos_units("BTC") == pytest.approx(0.003)
    assert eng.inv_usd("BTC") == pytest.approx(0.003 * feed.books["BTC"].mid)
    assert fl.orders == {}


@pytest.mark.asyncio
async def test_after_a_ws_drop_the_bot_resyncs_over_rest_before_quoting(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    assert ex.healthy() and len(fl.orders) == 6
    # the socket drops; while it is down: a fill (position), a stray own-range order, a ghost, new equity
    ex._ws_connected = False
    fl.positions["BTC"] = 0.002
    fl.equity = 497.0
    fl.orders[OWN + 9] = fl_order(OWN + 9)
    ghost = next(iter(ex.orders))
    fl.orders.pop(ghost)
    for o in ex.orders.values():
        o.modified = clock.t - 60
    assert not ex.healthy()
    ex.on_ws_connected()                                      # the socket is back
    assert not ex.healthy()                                   # but the view is stale until REST has been read
    eng._eval_guards("BTC", clock.t)
    assert "exchange-unhealthy" in eng._guards["BTC"]         # so the engine does not quote on it
    await ex._resync_task
    assert ex.healthy()
    assert ex.pos_units("BTC") == pytest.approx(0.002)        # REST wins at once, not after a second mismatch
    assert ex.rest_equity == pytest.approx(497.0)
    assert ghost not in ex.orders and OWN + 9 not in fl.orders
    assert [tx["cid"] for tx in cancels(fl)][-1:] == [OWN + 9]


@pytest.mark.asyncio
async def test_a_failing_resync_keeps_the_adapter_unhealthy_until_it_lands(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path)
    real_get, fails = fl.get, [2]

    async def flaky(path, params=None, headers=None):
        if fails[0] > 0 and path == "/api/v1/account":
            fails[0] -= 1
            raise ConnectionError("down")
        return await real_get(path, params, headers)
    fl.get = flaky
    ex.on_ws_connected()
    await asyncio.sleep(0)
    assert not ex.healthy()
    await asyncio.wait_for(ex._resync_task, 10)
    assert ex.healthy() and fails[0] == 0


@pytest.mark.asyncio
async def test_cids_never_collide_across_restarts_and_stay_in_lighters_range(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path)
    first = [eng.new_cid() for _ in range(1000)]
    assert first == sorted(set(first)) and all(is_own_cid(c) for c in first)
    assert max(first) < 2 ** 48 and min(first) > 10 ** 10
    st = json.loads((tmp_path / "state" / "cid-testnet-main.json").read_text())
    assert st["reserved"] >= max(first)                       # a block is reserved on disk BEFORE it is used
    # the process restarts with the wall clock an hour BEHIND (NTP step, bad RTC): still above every cid sent
    clock.advance(-3600)
    eng2, _, _ = await build_live(cfg, feed, clock, tmp_path)
    second = [eng2.new_cid() for _ in range(1000)]
    assert min(second) > max(first) and second == sorted(set(second))
    # a corrupt state file is set aside and the clock takes over
    (tmp_path / "state" / "cid-testnet-main.json").write_text("{not json")
    eng3, _, _ = await build_live(cfg, feed, clock, tmp_path)
    assert is_own_cid(eng3.new_cid())
    assert list((tmp_path / "state").glob("cid-testnet-main.json.corrupt-*"))


@pytest.mark.asyncio
async def test_cid_overflow_raises_instead_of_wrapping(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path)
    eng._last_cid = MAX_CLIENT_ORDER_INDEX - 1
    assert eng.new_cid() == MAX_CLIENT_ORDER_INDEX
    with pytest.raises(CidExhausted):
        eng.new_cid()
    assert CID_RESERVE > 0


def test_paper_engines_write_no_cid_state(feed, cfg, clock, tmp_path):
    eng = build_engine(cfg, feed, clock)
    assert is_own_cid(eng.new_cid()) and not (tmp_path / "state").exists()


async def drive_until(eng, clock, feed, n, dt=0.2):
    for _ in range(n):
        await step(eng, clock, feed, dt)


def per_side(fl, sym_id):
    return sorted(o["is_ask"] for o in fl.orders.values() if o["market_index"] == sym_id)


@pytest.mark.asyncio
async def test_a_submit_that_landed_but_timed_out_cannot_leave_a_duplicate(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    eng.disabled.add("ETH")
    await settle(eng, clock, feed, 12)
    assert not any(o["market_index"] == feed.specs["ETH"].market_id for o in fl.orders.values())
    eng.disabled.discard("ETH")
    fl.fail_after_apply = [asyncio.TimeoutError()]            # the place batch LANDS, the reply never arrives
    await settle(eng, clock, feed, 60)
    eth = feed.specs["ETH"].market_id
    assert per_side(fl, eth) == [False, True]                 # exactly one bid and one ask, no duplicate
    clock.advance(70)
    await ex.reconcile()                                      # the timer path: reconcile settles pending orders
    await settle(eng, clock, feed, 40)
    assert per_side(fl, eth) == [False, True]
    assert set(fl.orders) == set(ex.orders)                   # our books and the venue's agree
    assert all(o.status == "open" for o in ex.orders.values())
    cids = [tx["cid"] for tx in creates(fl)]
    assert len(cids) == len(set(cids))                        # no cid ever sent twice


@pytest.mark.asyncio
async def test_a_submit_that_never_landed_is_replaced_once_with_a_new_cid(feed, cfg, clock, tmp_path):
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    eng.disabled.add("ETH")
    await settle(eng, clock, feed, 12)
    eng.disabled.discard("ETH")
    fl.fail_next = [asyncio.TimeoutError()]                   # lost on the way: the venue never saw it
    await settle(eng, clock, feed, 25)
    eth = feed.specs["ETH"].market_id
    lost = [cid for cid, o in ex.orders.items() if o.symbol == "ETH" and o.status == "pending"]
    assert lost and per_side(fl, eth) == []                   # pending locally, nothing on the venue
    await settle(eng, clock, feed, 40)
    assert per_side(fl, eth) == []                            # no second order while the first is unresolved
    clock.advance(40)
    await ex.reconcile()                                      # past 30 s with no sight of it: dropped
    await settle(eng, clock, feed, 40)
    assert per_side(fl, eth) == [False, True]
    assert not set(lost) & set(fl.orders)                     # the replacements carry NEW cids
    assert ex.errors == 1                                     # one error (the timeout): the nonce re-read worked


# ============================================================================== 7. hard ceilings
@pytest.mark.parametrize("key,cap", [("max_inventory_usd", 500.0), ("max_gross_usd", 1000.0),
                                     ("daily_loss_usd", 50.0), ("leverage_cap", 3.0), ("max_order_usd", 250.0)])
def test_hard_ceilings_refuse_testnet_and_live_but_not_paper(cfg, key, cap):
    assert cfgmod.HARD_CEILINGS[key] == cap
    c = copy.deepcopy(cfg)
    c["risk"][key] = cap
    for m in ("paper", "testnet", "live"):
        cfgmod.check_hard_ceilings(c, m)                      # exactly at the ceiling is allowed
    c["risk"][key] = cap + 0.01
    cfgmod.check_hard_ceilings(c, "paper")                    # paper is never limited
    for m in ("testnet", "live"):
        with pytest.raises(EnvError, match=key):
            cfgmod.check_hard_ceilings(c, m)


def test_the_current_pilot_is_inside_the_ceilings(cfg):
    cfgmod.check_hard_ceilings(cfg, "live")
    assert (cfg["risk"]["max_inventory_usd"], cfg["risk"]["max_gross_usd"], cfg["risk"]["daily_loss_usd"],
            cfg["risk"]["leverage_cap"], cfg["risk"]["max_order_usd"]) == (200.0, 400.0, 15.0, 2.0, 150.0)


@pytest.mark.asyncio
async def test_app_build_refuses_a_testnet_config_above_a_ceiling_before_anything_else(monkeypatch, cfg):
    import lbot.app as appmod
    monkeypatch.setattr(appmod.singleton, "acquire", lambda *a, **k: pytest.fail("mutex taken before the ceilings"))
    c = copy.deepcopy(cfg)
    c["env"] = "testnet"
    c["risk"]["max_order_usd"] = 300.0
    with pytest.raises(EnvError, match="max_order_usd"):
        await App(c, "testnet", False).build()


# ============================================================================== 8. stall detection + alerts
class FakeClocks:
    def __init__(self):
        self.w = self.m = 1000.0

    def advance(self, s):
        self.w += s
        self.m += s


def stall_detector(tick_s, fc):
    return SuspendDetector(expected_s=tick_s, threshold_s=30.0, wall=lambda: fc.w, mono=lambda: fc.m)


@pytest.mark.asyncio
async def test_a_stall_cancels_everything_resyncs_journals_alerts_then_resumes(feed, cfg, clock, tmp_path, rec):
    eng, ex, fl = await build_live(cfg, feed, clock, tmp_path)
    await settle(eng, clock, feed, 25)
    assert len(fl.orders) == 6
    fc = FakeClocks()
    eng.stall = stall_detector(0.2, fc)
    await eng.loop_once()                                     # starts the detector's clocks
    assert eng.stall.count == 0
    fl.positions["SOL"] = 0.5                                 # something happened on the venue meanwhile
    fl.equity = 495.0
    fc.advance(300)                                           # the laptop slept for 5 minutes
    clock.advance(300)
    refresh(clock, feed, eng.ref)
    seen = []
    real_resync = ex.resync
    ex.resync = lambda: (seen.append(len(fl.orders)), real_resync())[1]
    await eng.loop_once()
    assert eng.stall.count == 1
    assert seen == [0]                                        # resync only AFTER the cancel-all landed
    assert ex.pos_units("SOL") == pytest.approx(0.5) and ex.rest_equity == pytest.approx(495.0)
    assert ("warn", "stall") in [(lv, k) for lv, k, _ in rec["alert"]]
    assert "loop frozen 300 s" in [t for lv, k, t in rec["alert"] if k == "stall"][0]
    journal = "".join(p.read_text() for p in (tmp_path / "logs").glob("m-*.jsonl"))
    assert '"kind": "stall"' in journal
    assert len(rec["heartbeat"]) == 2
    await settle(eng, clock, feed, 60)                        # and then it carries on quoting
    assert len(fl.orders) >= 4 and eng.risk.halted() is None


@pytest.mark.asyncio
async def test_a_stall_in_paper_cancels_and_holds_quoting(feed, cfg, clock, rec):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    assert eng.live_orders()
    fc = FakeClocks()
    eng.stall = stall_detector(0.2, fc)
    await eng.loop_once()
    fc.advance(120)
    clock.advance(0.2)
    refresh(clock, feed, eng.ref)
    await eng.loop_once()
    assert not [o for o in eng.live_orders() if o.status != "cancelling"]
    assert alert_keys(rec) == ["stall"]


@pytest.mark.asyncio
async def test_alerts_heartbeat_every_loop_and_alert_on_halts_and_faults(feed, cfg, clock, tmp_path, rec):
    eng = build_engine(cfg, feed, clock)
    await settle(eng, clock, feed, 25)
    n = len(rec["heartbeat"])
    clock.advance(0.2)
    refresh(clock, feed, eng.ref)
    await eng.loop_once()
    assert len(rec["heartbeat"]) == n + 1 and rec["heartbeat"][-1][0] is True
    # console kill: warn, and the heartbeat reports unhealthy while halted
    eng.risk.paused = "killed from console"
    await step(eng, clock, feed)
    assert "kill:console" in alert_keys(rec, "warn")
    await eng.loop_once()
    assert rec["heartbeat"][-1][0] is False
    eng.risk.paused = None
    # daily-loss halt: crit
    eng.risk.loss_halt = "daily loss 16.00 USD <= -15.00"
    await step(eng, clock, feed)
    assert "halt:daily-loss" in alert_keys(rec, "crit")
    # engine fault pause: crit
    eng.risk.loss_halt = None

    async def bad_tick():
        raise RuntimeError("boom")
    eng.tick = bad_tick
    for _ in range(5):
        await eng.loop_once()
    assert eng.risk.paused and "engine-fault" in alert_keys(rec, "crit")


@pytest.mark.asyncio
async def test_app_configures_alerts_and_flushes_at_shutdown(feed, cfg, clock, rec):
    eng = build_engine(cfg, feed, clock)
    app = make_app(cfg, "paper", eng)
    app.request_clean_exit("deadline")
    await app.shutdown()
    assert rec["flush"] == 1 and ("info", "exit:clean") in [(lv, k) for lv, k, _ in rec["alert"]]
    import inspect
    assert "alerts.configure(" in inspect.getsource(App.run)
