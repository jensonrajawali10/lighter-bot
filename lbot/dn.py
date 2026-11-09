"""CLI for the delta-neutral pair bot (TxFlow leg + Hyperliquid hedge). Config: config.dn.yaml.

    python -m lbot.dn check                        validate config + gate, touch nothing
    python -m lbot.dn run --mode paper --hours 6   public data from both venues, simulated fills
    python -m lbot.dn run --mode testnet           test exchanges, test keys from .env
    python -m lbot.dn run --mode live --live       real money: refused unless config `live: true` AND
                                                   txflow.bot_permission_confirmed + permission_reference
    python -m lbot.dn report logs/dn-paper         tables from the journals
    python -m lbot.dn selftest                     testnet only: Hyperliquid hedge open/close through the gate

Long runs: start them through Explorer (dn-paper.lnk etc. from tools/make_dn_shortcuts.py), never from a
Claude session: the Claude app kills the processes its sessions started when it restarts.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from . import config as core
from .envs import ConnectivityError, EnvError
from .strategies import dn_config as dncfg


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="lbot.dn", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=None, help=f"default {dncfg.DN_CONFIG}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--mode", choices=core.MODES, default=None)
    r.add_argument("--live", action="store_true", help="key 2 of 2 for real-money trading")
    r.add_argument("--hours", type=float, default=None)
    rep = sub.add_parser("report")
    rep.add_argument("folder", nargs="?", default="logs/dn-paper")
    sub.add_parser("check")
    sub.add_parser("selftest")
    a = ap.parse_args(argv)

    if a.cmd == "report":
        from .strategies.dn_report import report_cli
        return report_cli(a.folder)
    try:
        cfg = dncfg.load_dn_config(a.config)
    except (core.ConfigError, EnvError) as e:
        print(f"config problem: {e}", file=sys.stderr)
        return 2
    if a.cmd == "selftest":
        from .app import setup_logging
        from .strategies.dn_selftest import run_selftest
        setup_logging(Path(cfg["_root"]), "dn-testnet-selftest")
        return asyncio.run(run_selftest(cfg))
    if a.cmd == "check":
        mode = cfg["mode"]
        for m in dict.fromkeys((mode, "live")):          # the configured mode, and what live would say
            try:
                dncfg.check_pair_gate(cfg, m, m == "live")
                print(f"mode {m}: gate OPEN")
            except EnvError as e:
                print(f"mode {m}: gate says: {e}")
        for m in dict.fromkeys((mode, "testnet", "live")):
            try:
                bad = dncfg.check_hard_ceilings(cfg, m)
                print(f"mode {m}: hard ceilings {'WARN (paper unaffected): ' + '; '.join(bad) if bad else 'ok'}")
            except EnvError as e:
                print(f"mode {m}: {e}")
            try:
                w = dncfg.check_cost_floor(cfg, m)
                print(f"mode {m}: cost model {'ok' if w is None else 'WARN: ' + w}")
            except EnvError as e:
                print(f"mode {m}: {e}")
        d = cfg["dn"]
        print(f"mode={mode} env={cfg['env']} hedge_env={d['hedge_env']} ({dncfg.hedge_venue(cfg)}) "
              f"live_key1={cfg['live']} permission={cfg['txflow']['bot_permission_confirmed']} "
              f"markets={cfg['markets']} collateral txflow={cfg['capital_usd']} hedge={d['hedge_capital_usd']} "
              f"leverage={d['leverage']} notional/leg={dncfg.pair_notional(cfg):.0f} turnover={d['turnover']} "
              f"{dncfg.turnover(cfg)} budget=${d['budget']['weekly_cost_usd']}/week "
              f"activity_floor=${d['activity']['weekly_usd']}/week tuning={'on' if d['tuning']['enabled'] else 'off'}")
        return 0

    mode = a.mode or cfg["mode"]
    from .app import setup_logging
    from .dn_app import DnApp
    setup_logging(Path(cfg["_root"]), dncfg.channel(mode, cfg))
    app = DnApp(cfg, mode, bool(a.live))
    try:
        asyncio.run(app.run(a.hours))
    except ConnectivityError as e:                      # transient: exit 1 = a supervisor restarts it
        print(f"could not reach the venues: {core.scrub(str(e))}", file=sys.stderr)
        return 1
    except (EnvError, core.ConfigError) as e:
        print(f"refusing to start: {core.scrub(str(e))}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        pass
    return app.exit_code


if __name__ == "__main__":
    sys.exit(main())
