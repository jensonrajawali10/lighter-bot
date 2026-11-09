"""tools/dn_costcal.py: deltas between ledger records, restarts and epoch rolls start from 0, a legging gain is kept."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import dn_costcal  # noqa: E402


def write(folder, rows):
    folder.mkdir(parents=True)
    (folder / "dn-20261101.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")


def led(t, vol, fees, leg, epoch=1.0):
    return {"t": t, "kind": "ledger", "epoch": epoch, "tx_volume": vol, "tx_fees": fees, "hl_volume": vol,
            "hl_fees": 0.0, "legging_cost": leg}


def test_ratio_of_sums_over_trade_clusters_with_restarts_and_gains(tmp_path):
    f = tmp_path / "dn-paper-x"
    write(f, [{"t": 0, "kind": "start", "hedge_venue": "lighter", "hedge_env": "rh", "hedge_mode": "taker"},
              led(10, 0, 0, 0), led(20, 1000, 0.15, 0.30),            # 4.5 bps
              led(30, 1000, 0.15, 0.30),                              # no volume: not a cluster
              led(40, 3000, 0.45, 0.20),                              # +2000: 0.30 fees, -0.10 legging = 1.0 bps
              {"t": 50, "kind": "start", "hedge_venue": "lighter", "hedge_env": "rh", "hedge_mode": "taker"},
              led(60, 500, 0.075, 0.05)])                             # a restart: the ledger starts from 0 again
    r = dn_costcal.run_events(f)
    assert len(r["events"]) == 3 and r["segments"] == 2
    tot = sum(e["cost"] for e in r["events"]) / sum(e["tx_volume"] for e in r["events"]) * 1e4
    assert dn_costcal.ratio(r["events"]) == tot
    assert abs(tot - (0.525 + 0.25) / 3500 * 1e4) < 1e-6
    import random
    ci = dn_costcal.boot_ci(r["events"], "cost", 500, random.Random(1))
    assert ci is not None and ci[0] <= tot <= ci[1]
