"""Create the Explorer shortcuts that start the supervisor windowless:

    lbot-paper.lnk     pythonw run_bot.py --mode paper [--hours N]
    lbot-testnet.lnk   pythonw run_bot.py --mode testnet
    lbot-live.lnk      pythonw run_bot.py --mode live        (harmless until config.yaml says `live: true`)
    lbot-trend-paper.lnk    pythonw run_trend.py --weeks N           (--trend-weeks N; trend paper books)
    lbot-carry-monitor.lnk  pythonw tools/carry_monitor.py --loop    (--carry; read-only funding monitor)

Usage:  .venv\\Scripts\\python.exe tools\\make_shortcuts.py [--paper-hours 2.5] [--startup]
--startup also copies each created PAPER shortcut (testnet/live only with --startup-live) into the user's Startup folder, so Explorer starts it at logon
(Windows VPS: see deploy/windows/README.md; never Task Scheduler). Windows only; Linux uses deploy/linux/.
Then start one through Explorer:  explorer.exe lbot-paper.lnk   (or double-click it).
The shortcut is created with the Windows Script Host COM object through plain PowerShell (no
-ExecutionPolicy Bypass). Nothing is started by this script.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYW = Path(sys.executable).with_name("pythonw.exe")


def startup_dir() -> Path:
    import os
    return Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def to_startup(lnk: Path) -> Path:
    """Copy a shortcut into the user's Startup folder (Explorer launches it at logon, as the user, not a child of
    any other process)."""
    import shutil
    d = startup_dir()
    d.mkdir(parents=True, exist_ok=True)
    return Path(shutil.copy2(lnk, d / lnk.name))


def want_startup(args: str, startup: bool, startup_live: bool) -> bool:
    """--startup never copies a testnet or live shortcut (a real-money supervisor launching at every logon) unless
    --startup-live is also given."""
    if not startup:
        return False
    return startup_live or not ("--mode live" in args or "--mode testnet" in args)


def make(name: str, args: str, startup: bool = False) -> Path:
    if sys.platform != "win32":
        raise SystemExit("make_shortcuts.py creates Windows .lnk files; on Linux use deploy/linux/README.md")
    lnk = ROOT / f"{name}.lnk"
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s');"
          "$s.TargetPath='%s';$s.Arguments='%s';$s.WorkingDirectory='%s';$s.WindowStyle=7;$s.Save()"
          % (lnk, PYW, args.replace("'", "''"), ROOT))
    r = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"could not create {lnk}: {r.stderr.strip()}")
    if startup:
        print("startup copy", to_startup(lnk))
    return lnk


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--paper-hours", type=float, default=None)
    ap.add_argument("--paper-config", default=None, help="extra paper shortcut lbot-paper-<stem>.lnk for this config")
    ap.add_argument("--testnet-config", default=None,
                    help="extra testnet shortcut lbot-testnet-<stem>.lnk for this config (e.g. TxFlow testnet)")
    ap.add_argument("--trend-weeks", type=float, default=None, help="only lbot-trend-paper.lnk (run_trend.py)")
    ap.add_argument("--carry", action="store_true", help="only lbot-carry-monitor.lnk (tools/carry_monitor.py --loop)")
    ap.add_argument("--startup", action="store_true",
                    help="also copy each PAPER shortcut into the Startup folder (testnet/live are skipped)")
    ap.add_argument("--startup-live", action="store_true", help="with --startup: include testnet and live shortcuts")
    a = ap.parse_args()
    if a.trend_weeks or a.carry:
        jobs = []
        if a.trend_weeks:
            jobs.append(("lbot-trend-paper", f'"{ROOT / "run_trend.py"}" --weeks {a.trend_weeks}'))
        if a.carry:
            jobs.append(("lbot-carry-monitor", f'"{ROOT / "tools" / "carry_monitor.py"}" --loop'))
        for name, args in jobs:
            print("created", make(name, args, want_startup(args, a.startup, a.startup_live)))
        return 0
    run = str(ROOT / "run_bot.py")
    paper = f'"{run}" --mode paper' + (f" --hours {a.paper_hours}" if a.paper_hours else "")
    jobs = [("lbot-paper", paper), ("lbot-testnet", f'"{run}" --mode testnet'), ("lbot-live", f'"{run}" --mode live')]
    if a.paper_config:
        jobs = [(f"lbot-paper-{Path(a.paper_config).stem}", paper + f' --config "{a.paper_config}"')]
    if a.testnet_config:
        jobs = [(f"lbot-testnet-{Path(a.testnet_config).stem}",
                 f'"{run}" --mode testnet --config "{a.testnet_config}"')]
    for name, args in jobs:
        print("created", make(name, args, want_startup(args, a.startup, a.startup_live)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
