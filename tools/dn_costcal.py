"""Calibrated one-way cost of the pair bot, from its own paper journals (read-only, streams every file).

    .venv\\Scripts\\python.exe tools\\dn_costcal.py LOGS... [--out research/dn-costcal-DATE] [--boot 5000] [--seed 1]

LOGS are journal folders (logs/dn-paper-rh-10x ...) or glob patterns; nothing is written next to them.

Definition (the same unit the planner uses, lbot/strategies/delta_neutral.one_way_cost_bps): one-way cost = what
moving $1 of TxFlow (primary-leg) notional costs on BOTH legs, in bps of that notional:

    (primary fees + hedge fees + legging) / primary volume x 1e4

  fees     paid, from the ledger records (primary maker/taker fee, hedge fee)
  legging  the hedge fill's price against the primary fill it hedged, net of the basis EMA: the half-spread the
           hedge crossed plus what the market moved while the leg was naked. This is the slippage versus the
           decision-time price; the journal's `fill` records carry the venue mid at the fill only from the build
           that added it (field `mid`), so for older runs legging is the slippage measure and the tool says so.

Sample unit: one ledger interval (5 minutes) in which primary volume traded, i.e. one trade cluster (an entry or exit
plus its hedges). Each interval's cost and volume are the DELTA between two consecutive ledger records of the same run
segment and epoch (a restart starts a new segment: its ledger starts again from 0). The estimate is the ratio of sums;
the 95% CI is a percentile bootstrap over the intervals (the clusters), seeded. Runs of one configuration group
(venue pair + hedge mode) are pooled; the ten matrix runs trade the same markets at the same time, so their clusters
are correlated and the pooled CI is optimistic (the tool prints each run's own estimate too).
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import random
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FIELDS = ("tx_volume", "tx_fees", "hl_volume", "hl_fees", "legging_cost", "tx_fills", "hl_fills", "taker_hedge_usd",
          "maker_hedge_usd", "forced_flattens")


def _group_name(start: dict) -> str:
    prim = "dydx" if start.get("primary") == "dydx" else "txflow"
    hedge = start.get("hedge_venue") or "lighter"
    env = start.get("hedge_env") or ""
    return f"{prim}+{hedge}{'-' + env if env and prim == 'txflow' else ''}/{start.get('hedge_mode') or '?'}"


def run_events(folder: Path) -> dict:
    """One streaming pass over a run folder -> its group, per-interval events, hedge delays, fill samples."""
    start = None
    seg = 0
    prev: dict | None = None
    events: list[dict] = []
    delays: list[float] = []
    slips: list[float] = []                     # side-signed fill-vs-mid bps of primary fills (when `mid` is journaled)
    fees_bps: list[float] = []
    n_fill = {"tx_maker": 0, "tx_taker": 0, "hl_maker": 0, "hl_taker": 0}
    t_first = t_last = None
    for f in sorted(folder.glob("dn-*.jsonl")):
        with open(f, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                k = r.get("kind")
                t = float(r.get("t") or 0.0)
                if k == "start":
                    if start is None:
                        start = r
                    seg += 1
                    prev = None
                    continue
                t_first = t if t_first is None else t_first
                t_last = t
                if k == "hedged":
                    delays.append(float(r.get("after_s") or 0.0))
                elif k == "fill":
                    leg = "tx" if r.get("leg") == "txflow" else "hl"
                    n_fill[f"{leg}_{'maker' if r.get('maker') else 'taker'}"] += 1
                    notional = float(r.get("px") or 0.0) * float(r.get("sz") or 0.0)
                    if leg == "tx" and notional > 0:
                        fees_bps.append(float(r.get("fee") or 0.0) / notional * 1e4)
                        mid = r.get("mid")
                        if mid:
                            sgn = 1.0 if r.get("side") == "buy" else -1.0
                            slips.append(sgn * (float(r["px"]) - float(mid)) / float(mid) * 1e4)
                elif k in ("ledger", "epoch") and r.get("epoch") is not None:
                    cur = {x: float(r.get(x) or 0.0) for x in FIELDS}
                    cur["epoch"], cur["t"], cur["seg"] = r["epoch"], t, seg
                    # a ledger starts from 0 at every epoch roll and every process restart
                    base = prev if prev is not None and prev["epoch"] == cur["epoch"] and prev["seg"] == seg else None
                    d = {x: cur[x] - (base[x] if base else 0.0) for x in FIELDS}
                    # legging may be a gain (negative), so only the counters that cannot fall are checked
                    if d["tx_volume"] > 1e-9 and d["tx_fees"] > -1e-9 and d["hl_fees"] > -1e-9:
                        d["t"] = t
                        d["cost"] = d["tx_fees"] + d["hl_fees"] + d["legging_cost"]
                        events.append(d)
                    prev = cur
    return {"folder": folder.name, "start": start or {}, "events": events, "delays": delays, "slips": slips,
            "fees_bps": fees_bps, "fills": n_fill, "segments": seg, "span_h": ((t_last - t_first) / 3600.0
                                                                              if t_first and t_last else 0.0)}


def ratio(evs: list[dict], key: str = "cost") -> float | None:
    v = sum(e["tx_volume"] for e in evs)
    return sum(e[key] for e in evs) / v * 1e4 if v > 0 else None


def boot_ci(evs: list[dict], key: str, n: int, rng: random.Random) -> tuple[float, float] | None:
    if len(evs) < 2:
        return None
    est = []
    m = len(evs)
    for _ in range(n):
        s = [evs[rng.randrange(m)] for _ in range(m)]
        r = ratio(s, key)
        if r is not None:
            est.append(r)
    est.sort()
    return est[int(0.025 * len(est))], est[min(len(est) - 1, int(0.975 * len(est)))]


def describe(evs: list[dict], n: int, rng: random.Random) -> dict:
    out = {"n_events": len(evs), "volume_usd": round(sum(e["tx_volume"] for e in evs), 2)}
    for key, name in (("cost", "one_way_bps"), ("tx_fees", "primary_fee_bps"), ("hl_fees", "hedge_fee_bps"),
                      ("legging_cost", "legging_bps")):
        c = ratio(evs, key)
        ci = boot_ci(evs, key, n, rng)
        out[name] = None if c is None else round(c, 3)
        out[name + "_ci95"] = None if ci is None else [round(ci[0], 3), round(ci[1], 3)]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("logs", nargs="+")
    ap.add_argument("--out", default=None)
    ap.add_argument("--boot", type=int, default=5000)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args(argv)
    folders: list[Path] = []
    for p in a.logs:
        hits = [Path(x) for x in sorted(glob.glob(p))] or [Path(p)]
        folders += [h for h in hits if h.is_dir() and list(h.glob("dn-*.jsonl"))]
    rng = random.Random(a.seed)
    runs = [run_events(f) for f in folders]
    groups: dict[str, list[dict]] = {}
    for r in runs:
        if r["start"]:
            groups.setdefault(_group_name(r["start"]), []).append(r)
    result = {"seed": a.seed, "boot": a.boot, "groups": {}, "runs": {}}
    lines = ["| Group | Runs | Clusters (n) | Primary volume | One-way bps (95% CI) | primary fee | hedge fee | legging | "
             "hedge delay med / max s | tx maker share |", "|---|---|---|---|---|---|---|---|---|---|"]
    for g, rs in sorted(groups.items()):
        evs = [e for r in rs for e in r["events"]]
        d = describe(evs, a.boot, rng)
        delays = sorted(x for r in rs for x in r["delays"])
        fl = {k: sum(r["fills"][k] for r in rs) for k in rs[0]["fills"]}
        txf = fl["tx_maker"] + fl["tx_taker"]
        d.update({"runs": [r["folder"] for r in rs], "hedge_delay_median_s": statistics.median(delays) if delays else None,
                  "hedge_delay_max_s": max(delays) if delays else None, "fills": fl,
                  "tx_maker_share": fl["tx_maker"] / txf if txf else None,
                  "span_h": round(sum(r["span_h"] for r in rs), 1),
                  "fill_vs_mid_bps": (round(statistics.mean(x for r in rs for x in r["slips"]), 3)
                                      if any(r["slips"] for r in rs) else None)})
        result["groups"][g] = d
        ci = d["one_way_bps_ci95"]
        f = lambda k: "-" if d[k] is None else f"{d[k]:.2f}"
        lines.append(f"| {g} | {len(rs)} | {d['n_events']} | ${d['volume_usd']:,.0f} | {f('one_way_bps')} "
                     f"[{'-' if ci is None else f'{ci[0]:.2f}, {ci[1]:.2f}'}] | {f('primary_fee_bps')} | "
                     f"{f('hedge_fee_bps')} | {f('legging_bps')} | "
                     f"{'-' if not delays else f'{statistics.median(delays):.1f} / {max(delays):.1f}'} | "
                     f"{'-' if d['tx_maker_share'] is None else f'{d['tx_maker_share']:.0%}'} |")
    fam: dict[str, list[dict]] = {}
    for g, rs in groups.items():
        fam.setdefault(g.split("/")[0], []).extend(rs)
    lines += ["", "Pooled over hedge modes (the cost floor in lbot/strategies/dn_config.COST_FLOOR_BPS is its lower bound):", "",
              "| Family | Runs | Clusters (n) | Primary volume | One-way bps (95% CI) |", "|---|---|---|---|---|"]
    result["families"] = {}
    for fname, rs in sorted(fam.items()):
        evs = [e for r in rs for e in r["events"]]
        if not evs:
            continue
        d = describe(evs, a.boot, rng)
        result["families"][fname] = d
        ci = d["one_way_bps_ci95"]
        lines.append(f"| {fname} | {len(rs)} | {d['n_events']} | ${d['volume_usd']:,.0f} | {d['one_way_bps']:.2f} "
                     f"[{'-' if ci is None else f'{ci[0]:.2f}, {ci[1]:.2f}'}] |")
    per = ["", "| Run | Group | Clusters | One-way bps | Span h | Segments |", "|---|---|---|---|---|---|"]
    for r in runs:
        if not r["start"]:
            continue
        c = ratio(r["events"])
        result["runs"][r["folder"]] = {"group": _group_name(r["start"]), "n_events": len(r["events"]),
                                       "one_way_bps": None if c is None else round(c, 3),
                                       "span_h": round(r["span_h"], 1), "segments": r["segments"]}
        per.append(f"| {r['folder']} | {_group_name(r['start'])} | {len(r['events'])} | "
                   f"{'-' if c is None else f'{c:.2f}'} | {r['span_h']:.1f} | {r['segments']} |")
    try:
        from lbot.strategies import dn_config as dncfg
        from lbot.strategies.delta_neutral import one_way_cost_bps
        cfg = dncfg.default_config()
        result["model_default_bps"] = round(one_way_cost_bps(cfg), 3)
        lines += ["", f"Planner one-way cost with the code defaults: {result['model_default_bps']:.2f} bps."]
    except Exception as e:  # noqa: BLE001 - the tool must run without the package too
        lines += ["", f"(model default unavailable: {e!r})"]
    text = "\n".join(lines + per) + "\n"
    print(text)
    if a.out:
        out = Path(a.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "costcal.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
        (out / "costcal.md").write_text(text, encoding="utf-8")
        for g, rs in groups.items():
            with open(out / f"events-{g.replace('/', '_').replace('+', '_')}.csv", "w", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["run", "t", "tx_volume", "tx_fees", "hl_fees", "legging_cost"])
                for r in rs:
                    for e in r["events"]:
                        w.writerow([r["folder"], e["t"], round(e["tx_volume"], 4), round(e["tx_fees"], 6),
                                    round(e["hl_fees"], 6), round(e["legging_cost"], 6)])
    return 0


if __name__ == "__main__":
    sys.exit(main())
