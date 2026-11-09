"""Supervisor for the delta-neutral pair bot: keeps `python -m lbot.dn run --mode <mode>` up.

    pythonw.exe run_dn.py --mode paper [--hours 24] [--config config.dn-active.yaml]
    pythonw.exe run_dn.py --mode testnet
    pythonw.exe run_dn.py --mode live        (passes --live; the bot STILL refuses without `live: true` and
                                              TxFlow's written bot permission in the config)

Same rules as run_bot.py, whose loop it reuses (absolute --hours deadline, FLATTEN/STOP, alerts, POSIX) (restart 30 s after a crash, stop on a STOP file, on a clean
exit 0, or on a config/key problem exit 2), with one change: a pair bot whose log has been quiet 2 minutes
(it logs every 30 s) is killed and restarted after 5 s, because TxFlow orders have no expiry and a hung bot
cannot hedge their fills. Every start cancels orphan orders on both venues before trading. Start it
ONLY through Explorer (the dn-*.lnk shortcuts from tools/make_dn_shortcuts.py): the Claude app kills the
processes its sessions started when it restarts. Notes go to logs/supervisor-<channel>.log.
"""
from __future__ import annotations

import argparse
import sys

import run_bot
from lbot import alerts, singleton
from run_bot import PY, ROOT


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["paper", "testnet", "live"], required=True)
    ap.add_argument("--hours", type=float, default=None)
    ap.add_argument("--config", default=None, help="config file (default config.dn.yaml)")
    a = ap.parse_args()
    mode = a.mode
    (ROOT / "logs").mkdir(exist_ok=True)
    from lbot.dn_app import DN_BOT, DN_SUPERVISOR
    from lbot.strategies import dn_config as dncfg
    flat_to = 120.0
    try:
        _cfg = dncfg.load_dn_config(a.config)
        channel = dncfg.channel(mode, _cfg)
        flat_to = float(_cfg["dn"]["exit"]["flatten_timeout_s"])
    except Exception:                                    # the bot itself will report the config problem
        channel = f"dn-{mode}"
    run_bot.BOT_LOG = ROOT / "logs" / f"bot-{channel}.log"
    run_bot.QUIET_S = 120                                 # the pair bot logs a status line every 30 s
    if not singleton.acquire(DN_SUPERVISOR[mode] + channel[len(f"dn-{mode}"):]):
        run_bot.note(channel, "another supervisor is running; this one exits")
        return 0
    run_bot.note(channel, f"supervisor up (python {sys.executable})")

    def build(remaining: float | None) -> list[str]:
        cmd = [str(PY), "-m", "lbot.dn"] + (["--config", a.config] if a.config else []) + ["run", "--mode", mode]
        if mode == "live":
            cmd.append("--live")
        if remaining is not None:                         # the REMAINING hours: a restart never moves the end
            cmd += ["--hours", f"{remaining:.4f}"]
        return cmd

    # a hung pair bot left TxFlow orders (no expiry) unwatched: restart it after 5 s, not 30
    return run_bot.run_loop(label=channel, mode=mode, channel=channel, build_cmd=build, hours=a.hours,
                            bot_mutex=DN_BOT[mode] if mode != "paper" else None, quiet_restart_s=5,
                            flatten_timeout_s=flat_to,
                            bot_kind="pair bot")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:                         # pythonw has no console: leave the reason behind
        import traceback
        run_bot.note("dn-crash", "supervisor crashed:\n" + traceback.format_exc())
        alerts.alert("crit", "sup-crashed", "run_dn supervisor crashed (see logs/supervisor-dn-crash.log)")
        alerts.flush(3.0)
        raise
