r"""Create the Explorer shortcuts that start the pair bot's supervisor windowless:

    dn-paper.lnk            pythonw run_dn.py --mode paper [--hours N]
    dn-paper-<stem>.lnk     the same with --config <file>   (--paper-config; variants run side by side)
    dn-testnet.lnk          pythonw run_dn.py --mode testnet
    dn-live.lnk             pythonw run_dn.py --mode live   (harmless until config.dn.yaml has `live: true`
                                                             AND TxFlow's written bot permission)

Usage:  .venv\Scripts\python.exe tools\make_dn_shortcuts.py [--paper-hours 24] [--paper-config FILE] [--startup]
--startup also copies each PAPER shortcut (testnet/live only with --startup-live) into the user's Startup folder (start at logon; see deploy/windows/README.md).
Then:   explorer.exe dn-paper.lnk      (or double-click). Nothing is started by this script.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from make_shortcuts import ROOT, make, want_startup  # noqa: E402  (same WScript.Shell recipe as the market maker's)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--paper-hours", type=float, default=None)
    ap.add_argument("--paper-config", default=None)
    ap.add_argument("--startup", action="store_true",
                    help="also copy each PAPER shortcut into the Startup folder (testnet/live are skipped)")
    ap.add_argument("--startup-live", action="store_true", help="with --startup: include testnet and live shortcuts")
    a = ap.parse_args()
    run = str(ROOT / "run_dn.py")
    paper = f'"{run}" --mode paper' + (f" --hours {a.paper_hours}" if a.paper_hours else "")
    if a.paper_config:
        stem = Path(a.paper_config).stem.replace("config.dn-", "").replace(".", "-")
        jobs = [(f"dn-paper-{stem}", paper + f' --config "{a.paper_config}"')]
    else:
        jobs = [("dn-paper", paper), ("dn-testnet", f'"{run}" --mode testnet'), ("dn-live", f'"{run}" --mode live')]
    for name, args in jobs:
        print("created", make(name, args, want_startup(args, a.startup, a.startup_live)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
