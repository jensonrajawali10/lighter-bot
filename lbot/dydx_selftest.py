"""dYdX v4 adapter selftest: TESTNET ONLY (refuses mainnet), run by the owner with his own testnet trader key.

    python -m lbot.dydx_selftest [--root DIR] [--market XMR]
    (a standalone module on purpose: `lbot.dn selftest` stays the Lighter/TxFlow pair selftest)

.env (in --root, default the repo folder): DYDX_ENV=dydx_testnet, DYDX_ADDRESS, DYDX_SUBACCOUNT, DYDX_TRADER_PRIVATE_KEY,
DYDX_AUTHENTICATOR_ID. The testnet subaccount needs USDC from the faucet (faucet.v4testnet.dydx.exchange).
Needs the real client: pip install -r requirements.txt -r requirements-dydx.txt (official source, pinned commit; see
docs/dydx-adapter.md).

Steps (each PASS / FAIL / SKIP), every order the minimum size (about $3):
  1 keys            .env is dydx_testnet, no mnemonic / owner key, trader key + authenticator id load (never printed)
  2 market params   XMR-USD params read from the testnet indexer
  3 start           adapter starts: trader != owner, account + sequence read, equity > 0, our open orders cancelled
  4 far IOC         buy IOC at 50% of the oracle: accepted, must NOT fill, must expire (gone from our orders)
  5 resting+cancel  short-term GTT buy at 50% of the oracle shows OPEN on the indexer, then a cancel removes it
  6 crossing IOC    buy IOC through the ask: fill confirmed by the indexer within N s, position = +1 step
  7 reduce-only     sell IOC reduce-only through the bid: flat again
  8 trade-only      the trader key tries to WITHDRAW 1 quantum to the owner: must be REJECTED
Nothing here runs unless DYDX_ENV is dydx_testnet. The selftest's approver is its own (it mints approvals only here,
on testnet; production orders always pass RiskManager).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path

from .config import ConfigError, scrub
from .dydx import DYDX_ENVS, DydxRest
from .dydx_creds import load_dydx_creds
from .dydx_exchange import DydxExchange, MarketParams
from .dydx_signer import SequenceMismatch, SignerError
from .envs import EnvError
from .orders import Cancel, Place, _mint

log = logging.getLogger("lbot.dydx.selftest")
MAX_NOTIONAL_USD = 25.0          # the selftest refuses any order above this




def _approve(op):
    return _mint(op, "dydx-selftest (testnet)", time.time())


async def run_selftest(root: Path, market: str = "XMR", *, creds=None, signer=None, rest=None, ws_connect=None, background: bool = True,
                       wait_s: float = 30.0, poll_s: float = 1.0) -> int:
    rows: list[tuple[str, str, str]] = []

    def row(step, ok, detail=""):
        rows.append((step, "PASS" if ok is True else ("SKIP" if ok is None else "FAIL"), str(detail)))
        print(f"{step:<18} {rows[-1][1]:<5} {scrub(str(detail))}", flush=True)

    # 1 keys ------------------------------------------------------------------------------------------------
    try:
        creds = creds or load_dydx_creds(root)
        if creds.env != "dydx_testnet" or DYDX_ENVS[creds.env].real_money:
            print("selftest refuses mainnet: set DYDX_ENV=dydx_testnet")
            return 2
        row("1 keys", True, f"{creds.env} {creds.address} sub {creds.subaccount} authenticator {creds.authenticator_id}")
    except (EnvError, ConfigError) as e:
        row("1 keys", False, e)
        return 1
    env = DYDX_ENVS[creds.env]
    own_rest = rest is None
    if own_rest:
        rest = DydxRest(env)
        await rest.__aenter__()
    ex = None
    spent_ok = True
    try:
        # 2 params ------------------------------------------------------------------------------------------
        try:
            mk = (await rest.get("/perpetualMarkets", {"ticker": f"{market}-USD"}))["markets"][f"{market}-USD"]
            pr = MarketParams.from_indexer(market, mk)
            oracle = float(mk["oraclePrice"])
            row("2 market params", True, f"clobPairId {pr.clob_pair_id}, tick {pr.tick}, step {pr.step}, "
                f"atomicRes {pr.atomic_resolution}, oracle {oracle}")
        except Exception as e:  # noqa: BLE001
            row("2 market params", False, f"{type(e).__name__}: {e}")
            return 1
        if pr.step * oracle > MAX_NOTIONAL_USD:
            row("2 market params", False, f"one step is worth ${pr.step * oracle:.0f}, over the selftest cap")
            return 1

        class _Spec:                                      # what DydxExchange needs of a MarketSpec
            symbol, market_id = market, pr.clob_pair_id
            step, tick = pr.step, pr.tick

        class _Feed:
            books: dict = {}

        ex = DydxExchange(env=env, creds=creds, specs={market: _Spec()}, feed=_Feed(), cfg={"limits": {}},
                          mode="testnet", rest=rest, signer=signer, ws_connect=ws_connect)
        ex.approver, ex.halt_check = _approve, None
        ex._allow_resting = True                          # step 5 only: a resting short-term probe
        fills: list = []
        ex.on_fill = fills.append

        async def until(cond, what):
            t_end = time.monotonic() + wait_s
            while time.monotonic() < t_end:
                if cond():
                    return True
                await asyncio.sleep(poll_s)
                try:
                    await ex.reconcile()
                except Exception as e:  # noqa: BLE001
                    log.debug("selftest reconcile: %r", e)
            return cond()

        # 3 start -------------------------------------------------------------------------------------------
        try:
            await ex.start(background=background)
            eq = ex.equity()
            row("3 start", bool(eq and eq > 0) and not ex.pos_units(market),
                f"equity {eq}, position {ex.pos_units(market)}, sequence {ex._seq}, trader {str(ex.agent_address)[:12]}...")
            if not eq or eq <= 0 or ex.pos_units(market):
                row("4 far IOC", None, "needs testnet USDC (faucet) and a flat position")
                return 1
        except Exception as e:  # noqa: BLE001
            row("3 start", False, f"{type(e).__name__}: {scrub(str(e))[:200]}")
            return 1
        step = pr.step
        cid0 = int(time.time() * 1000) * 100

        def px(raw, up):
            return pr.subticks(raw, up=up) / 10 ** pr._price_exp

        # 4 far IOC -----------------------------------------------------------------------------------------
        far = px(oracle * 0.5, False)
        rep = await ex.submit([_approve(Place(market, False, far, step, cid0, tif="ioc", tag="selftest"))])
        gone = await until(lambda: cid0 not in ex.orders, "expiry")
        row("4 far IOC", rep.results[0].ok and gone and not fills and abs(ex.pos_units(market)) < step / 2,
            f"{rep.results[0].detail}; expired={gone}; fills={len(fills)}; seq mismatches {ex.seq_mismatches}")

        # 5 resting short-term order, then cancel -------------------------------------------------------------
        cid1 = cid0 + 1
        rep = await ex.submit([_approve(Place(market, False, far, step, cid1, tif="gtt", tag="selftest"))])
        seen = await until(lambda: cid1 in ex.orders and ex.orders[cid1].status == "open", "open")
        rep2 = await ex.submit([_approve(Cancel(market, cid1))]) if seen else None
        gone = await until(lambda: cid1 not in ex.orders, "cancel") if seen else False
        row("5 resting+cancel", rep.results[0].ok and seen and rep2 is not None and rep2.results[0].ok and gone,
            f"place {rep.results[0].detail}; open on indexer={seen}; "
            f"cancel {rep2.results[0].detail if rep2 else 'not sent'}; gone={gone}")

        # 6 crossing IOC ------------------------------------------------------------------------------------
        book = await rest.get(f"/orderbooks/perpetualMarket/{market}-USD")
        asks = [float(a["price"]) for a in book.get("asks") or []]
        if not asks:
            row("6 crossing IOC", None, "no asks on the testnet book")
        else:
            cid2 = cid0 + 2
            rep = await ex.submit([_approve(Place(market, False, px(min(asks) * 1.02, False), step, cid2, tif="ioc",
                                                  tag="selftest"))])
            ok = await until(lambda: ex.pos_units(market) >= step / 2 and fills, "fill")
            row("6 crossing IOC", rep.results[0].ok and ok,
                f"{rep.results[0].detail}; position {ex.pos_units(market)}; fills {len(fills)}; "
                f"fee {sum(f.fee_usd for f in fills):.5f}; fill cid {[f.cid for f in fills]}")

            # 7 reduce-only back to flat -------------------------------------------------------------------
            bids = [float(b["price"]) for b in (await rest.get(f"/orderbooks/perpetualMarket/{market}-USD")).get("bids") or []]
            if ex.pos_units(market) >= step / 2 and bids:
                cid3 = cid0 + 3
                rep = await ex.submit([_approve(Place(market, True, px(max(bids) * 0.98, True), ex.pos_units(market),
                                                      cid3, tif="ioc", reduce_only=True, tag="selftest"))])
                flat = await until(lambda: abs(ex.pos_units(market)) < step / 2, "flat")
                row("7 reduce-only", rep.results[0].ok and flat, f"{rep.results[0].detail}; position {ex.pos_units(market)}")
            else:
                row("7 reduce-only", None, "no position to close" if not bids else "step 6 did not fill")

        # 8 the key must not be able to withdraw ---------------------------------------------------------------
        try:
            an, sq = await ex.signer.account()
            res = await ex.signer.withdraw_probe(account_number=an, sequence=sq)
            row("8 trade-only", not res.ok, "withdraw REJECTED as it must be: " + res.log[:100] if not res.ok
                else "WITHDRAW WAS ACCEPTED: the key is NOT trade-only: remove it and re-register the authenticator")
        except SequenceMismatch as e:
            row("8 trade-only", None, f"sequence mismatch ({e}): rerun")
        except SignerError as e:
            row("8 trade-only", True, f"withdraw refused ({scrub(str(e))[:100]})")
        row("9 sequence", True, f"info: seq mismatches {ex.seq_mismatches} over this run (chain sequence now {ex._seq}). "
            "0 with several accepted sends = short-term orders consume the sequence; >= 1 = they do NOT (the adapter "
            "refreshes from the chain, harmless but note it)")
    finally:
        if ex is not None:
            try:
                await ex.stop()
            except Exception:  # noqa: BLE001
                pass
        if own_rest:
            await rest.__aexit__(None, None, None)
    print("\n| Step | Result | Detail |\n|---|---|---|")
    for s, r, d in rows:
        print(f"| {s} | {r} | {scrub(d)} |")
    return 0 if all(r != "FAIL" for _, r, _ in rows) else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m lbot.dydx_selftest")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--market", default="XMR")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    return asyncio.run(run_selftest(Path(a.root), a.market))


if __name__ == "__main__":
    sys.exit(main())
