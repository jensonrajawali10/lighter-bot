"""Keyless check that the lighter-sdk native signer loads on this machine (the way lbot/signer_port.py uses it).

    .venv/bin/python tools/check_signer.py        exit 0 = the library loaded and exports every function the bot calls

Needs no key, no account and no network: it imports lbot.signer_port (which imports `lighter`), then asks the SDK to
load its shared library (`lighter.signer_client.get_signer()`, the same call SignerClient makes) and looks up the
exported functions. It creates no client and signs nothing. Used by deploy/linux/install.sh and by CI.
"""
from __future__ import annotations

import platform
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

NEEDED = ("CreateClient", "CheckClient", "SignCreateOrder", "SignModifyOrder", "SignCancelOrder",
          "SignCancelAllOrders", "SignUpdateLeverage", "CreateAuthToken")


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("lighter-sdk")
    except Exception:  # noqa: BLE001
        return "?"


def main() -> int:
    print(f"platform {platform.system()} {platform.machine()}, python {platform.python_version()}")
    try:
        import lbot.signer_port  # noqa: F401  (the bot's only module that touches the SDK)
        import lighter
        from lighter import signer_client
        signer = signer_client.get_signer()
    except Exception as e:  # noqa: BLE001
        print(f"FAIL: signer did not load: {type(e).__name__}: {str(e)[:200]}")
        return 1
    missing = [n for n in NEEDED if not hasattr(signer, n)]
    if missing:
        print(f"FAIL: signer loaded but lacks {missing}")
        return 1
    print(f"OK: lighter-sdk {_version()} signer loaded ({signer._name})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
