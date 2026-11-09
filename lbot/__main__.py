"""CLI.

    python -m lbot run                         paper mode (default; no account, no keys)
    python -m lbot run --mode paper --hours 2
    python -m lbot run --mode testnet          test exchange, test keys from .env
    python -m lbot run --mode live --live      real money: needs `live: true` in config.yaml too
    python -m lbot selftest                    testnet only: one tiny order lifecycle, then exit
    python -m lbot report logs/paper           summarise a paper run
    python -m lbot check                       validate config + env, touch nothing
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from . import config as cfgmod
from .envs import ConnectivityError, EnvError


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="lbot", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--mode", choices=cfgmod.MODES, default=None)
    r.add_argument("--live", action="store_true", help="key 2 of 2 for real-money trading")
    r.add_argument("--hours", type=float, default=None, help="stop after this many hours (paper runs)")
    s = sub.add_parser("selftest")
    s.add_argument("--live", action="store_true", help=argparse.SUPPRESS)
    rep = sub.add_parser("report")
    rep.add_argument("folder", nargs="?", default="logs/paper")
    rep.add_argument("--engine", default=None)
    sub.add_parser("check")
    a = ap.parse_args(argv)

    try:
        cfg = cfgmod.load_config(a.config)
    except cfgmod.ConfigError as e:
        print(f"config problem: {e}", file=sys.stderr)
        return 2

    if a.cmd == "report":
        from .report import report_cli
        return report_cli(cfg, a.folder, a.engine)

    if a.cmd == "check":
        mode = cfg["mode"]
        try:
            cfgmod.check_live_gate(cfg, mode, False)
        except EnvError as e:
            print(f"mode {mode}: gate says: {e}")
        print(f"mode={mode} env={cfg['env']} live_key1={cfg['live']} markets={cfg['markets']} "
              f"capital={cfg['capital_usd']} leverage_cap={cfg['risk']['leverage_cap']}")
        return 0

    if a.cmd == "selftest":
        from .envs import ENVS
        if cfg["env"] in ENVS and ENVS[cfg["env"]].venue == "txflow":
            from .txflow_selftest import run_txflow_selftest
            return asyncio.run(run_txflow_selftest(cfg))
        from .selftest import run_selftest
        return asyncio.run(run_selftest(cfg))

    mode = a.mode or cfg["mode"]
    from .app import App, setup_logging
    setup_logging(cfgmod.Path(cfg["_root"]), cfgmod.channel_name(cfg, mode))
    app = App(cfg, mode, bool(a.live))
    try:
        asyncio.run(app.run(a.hours))
    except ConnectivityError as e:                      # transient: exit 1 = a supervisor restarts it
        print(f"could not reach the venues: {cfgmod.scrub(str(e))}", file=sys.stderr)
        return 1
    except (EnvError, cfgmod.ConfigError) as e:
        print(f"refusing to start: {cfgmod.scrub(str(e))}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        pass
    return app.exit_code


if __name__ == "__main__":
    sys.exit(main())
