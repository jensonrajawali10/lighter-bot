"""Per-fill cost tool for the market maker's paper journals (streaming, read-only).

    .venv\\Scripts\\python.exe tools\\mm_costs.py FOLDER [--engines w5,w5_all_g1] [--since ISO] [--until ISO]
        [--out DIR] [--block-h 12] [--seeds 8] [--resamples 2000,10000]

For every engine (variant) in FOLDER it prints and writes (DIR/<folder name>.json) one record with:
active hours (wall hours too), fills, maker/taker volume, fees and realised fee bps against the configured
schedule, mark-out at 1 / 5 / 30 s in bps (SIGNED: negative = adverse selection), net P&L per fill after fees,
P&L per day with a moving-block bootstrap 95% CI (seed sweep, the most conservative bound is the one to use),
max inventory and the worst day.

Definitions (same as lbot/report.py and the 6 Nov verifier so the numbers are comparable):
- Active time: status lines land every ~30-50 s; a silence longer than 120 s is the laptop asleep or the bot down
  and is NOT counted (neither its time nor the P&L jump across it).
- P&L: the bot's own `pnl_net` (realised - fees + unrealised, marked to the book mid). Per-interval P&L is the
  change between two consecutive status lines inside active time.
- CI: active intervals are cut into 20-minute blocks of active time; the block P&L rates are resampled with a
  moving-block bootstrap of `--block-h` hours (default 12 h = 36 blocks). If the segment is too short for
  that (fewer than 4 such blocks) the block length shrinks to a quarter of the segment and the record says so.
  Seed sweep: seeds 1..N at every resample count; the headline is seed 1 with the largest count, `ci_lo_min`
  is the lowest lower bound over the sweep.
- Mark-out: the bot journals `markout` events without a fill id; they are matched back to fills FIFO per
  (symbol, horizon) using due time = fill time + h, which reproduces the journal's own processing order.
  The bot drops a mark-out it processes more than 5 s late, so coverage can be below 100% (reported).
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SGT = timezone(timedelta(hours=8))
GAP_S = 120.0
BLOCK_S = 1200.0
HORIZONS = (1, 5, 30)
_BID = re.compile(r'"bids": \[\[([0-9.eE+-]+),')
_ASK = re.compile(r'"asks": \[\[([0-9.eE+-]+),')
_SYM = re.compile(r'"sym": "([^"]+)"')


# ------------------------------------------------------------------ loading
def engines_in(folder: Path) -> list[str]:
    names = set()
    for f in folder.glob("*-????????.jsonl"):
        names.add(f.name.rsplit("-", 1)[0])
    names.discard("app")
    return sorted(names)


class Journal:
    """Aggregates streamed from one engine's JSONL files (never the raw events)."""

    def __init__(self, name: str, folder: Path):
        self.name, self.folder = name, folder
        self.start: dict = {}
        self.stamps: list[float] = []            # start/status/stop times (active-time clock)
        self.status: list[tuple] = []            # (t, pnl_net, gross_inv_usd, max_sym_inv_usd, day_pnl)
        self.fills: list[tuple] = []             # (t, sym, sgn, px, size, usd, fee, maker, cp, pos)
        self.markouts: list[tuple] = []          # (t, sym, h, bps)
        self.mids: dict[str, list[tuple]] = {}   # sym -> [(t, mid)] from lpp_snap (LIT run only)
        self.files = 0


def load_journal(folder: Path, engine: str) -> Journal:
    j = Journal(engine, folder)
    for fn in sorted(folder.glob(f"{engine}-????????.jsonl")):
        j.files += 1
        with open(fn, encoding="utf-8") as fh:
            for line in fh:
                i = line.find('"kind": "')
                if i < 0:
                    continue
                k = line[i + 9:line.find('"', i + 9)]
                if k == "fill":
                    e = json.loads(line)
                    j.fills.append((e["t"], e["sym"], -1 if e["side"] == "sell" else 1, e["px"], e["size"],
                                    e["usd"], e.get("fee") or 0.0, bool(e.get("maker", True)),
                                    e.get("cp"), e.get("pos")))
                elif k == "markout":
                    e = json.loads(line)
                    j.markouts.append((e["t"], e["sym"], int(e["h"]), e["bps"]))
                elif k in ("status", "stop"):
                    e = json.loads(line)
                    j.stamps.append(e["t"])
                    if "pnl_net" in e:
                        inv = [abs(v) for v in (e.get("inv_usd") or {}).values()]
                        j.status.append((e["t"], e["pnl_net"], sum(inv), max(inv) if inv else 0.0,
                                         e.get("day_pnl")))
                elif k == "start":
                    e = json.loads(line)
                    j.stamps.append(e["t"])
                    j.start = e
                elif k == "lpp_snap":
                    mb, ma, ms = _BID.search(line), _ASK.search(line), _SYM.search(line)
                    if mb and ma and ms:
                        j.mids.setdefault(ms.group(1), []).append((_t_of(line), (float(mb.group(1)) + float(ma.group(1))) / 2))
    j.stamps.sort()
    j.status.sort()
    j.fills.sort(key=lambda r: r[0])
    j.markouts.sort(key=lambda r: r[0])
    for v in j.mids.values():
        v.sort()
    return j


def _t_of(line: str) -> float:
    return float(line[6:line.index(",")])        # lines start {"t": 1793577605.333, "kind": ...


# ------------------------------------------------------------------ time
def active_intervals(j: Journal, since: float | None = None, until: float | None = None) -> list[tuple]:
    """Active status-to-status intervals inside [since, until]: (t0, t1, dpnl). Gaps > 120 s are dropped."""
    out = []
    prev = None
    for row in j.status:
        t, p = row[0], row[1]
        if prev is not None and t - prev[0] <= GAP_S:
            if (since is None or prev[0] >= since) and (until is None or t <= until):
                out.append((prev[0], t, p - prev[1]))
        prev = (t, p)
    return out


def active_seconds(j: Journal, since: float | None = None, until: float | None = None) -> tuple[float, float, list]:
    """(active s, wall s, gaps [(a, b)]) from start/status/stop stamps inside [since, until]."""
    st = [t for t in j.stamps if (since is None or t >= since) and (until is None or t <= until)]
    act, gaps = 0.0, []
    for a, b in zip(st, st[1:]):
        if b - a <= GAP_S:
            act += b - a
        else:
            gaps.append((a, b))
    return act, (st[-1] - st[0]) if len(st) > 1 else 0.0, gaps


def make_blocks(intervals: list[tuple], block_s: float = BLOCK_S) -> list[tuple]:
    """Cut active intervals into equal blocks of active time: [(t_end, rate_per_day, dpnl, secs)]."""
    out, acc_t, acc_p = [], 0.0, 0.0
    for t0, t1, dp in intervals:
        acc_t += t1 - t0
        acc_p += dp
        if acc_t >= block_s:
            out.append((t1, acc_p / acc_t * 86400.0, acc_p, acc_t))
            acc_t = acc_p = 0.0
    return out


# ------------------------------------------------------------------ bootstrap
def mbb_ci(rates: list[float], block_h: float = 12.0, nres: int = 2000, seed: int = 1,
           block_s: float = BLOCK_S) -> dict:
    """Moving-block bootstrap of the mean of the 20-min block rates; percentile 95% CI."""
    n = len(rates)
    if n == 0:
        return {"n_blocks": 0}
    L = max(1, int(round(block_h * 3600 / block_s)))
    shrunk = False
    if n < 4 * L:
        L = max(1, n // 4)
        shrunk = True
    nb = max(1, n // L)
    pre = [0.0]
    for r in rates:
        pre.append(pre[-1] + r)
    rnd = random.Random(seed)
    top = n - L + 1
    ms = []
    for _ in range(nres):
        s = 0.0
        for _ in range(nb):
            i = rnd.randrange(top)
            s += pre[i + L] - pre[i]
        ms.append(s / (nb * L))
    ms.sort()
    return {"n_blocks": n, "L_blocks": L, "L_hours": L * block_s / 3600, "shrunk": shrunk, "nres": nres, "seed": seed,
            "lo": ms[int(0.025 * nres)], "hi": ms[min(nres - 1, int(round(0.975 * nres)) - 1)],
            "mean": sum(rates) / n}


def ci_sweep(rates: list[float], block_h: float = 12.0, seeds: int = 8, resamples=(2000, 10000)) -> dict:
    """Headline = seed 1 at the largest resample count; sweep = seeds 1..N at every count."""
    if not rates:
        return {"n_blocks": 0}
    sweep = [mbb_ci(rates, block_h, nres, s) for nres in resamples for s in range(1, seeds + 1)]
    head = mbb_ci(rates, block_h, max(resamples), 1)
    n = len(rates)
    mean = sum(rates) / n
    sd = math.sqrt(sum((r - mean) ** 2 for r in rates) / max(1, n - 1))
    iid = 1.96 * sd / math.sqrt(n)
    return {"n_blocks": n, "mean": mean, "L_hours": head["L_hours"], "shrunk": head["shrunk"],
            "headline": {"lo": head["lo"], "hi": head["hi"], "seed": 1, "nres": max(resamples)},
            "lo_min": min(c["lo"] for c in sweep), "lo_max": max(c["lo"] for c in sweep),
            "hi_min": min(c["hi"] for c in sweep), "hi_max": max(c["hi"] for c in sweep),
            "iid_20min": [mean - iid, mean + iid], "n_ci": len(sweep)}


# ------------------------------------------------------------------ mark-outs
def match_markouts(j: Journal, h: int) -> list[tuple]:
    """[(fill_row, bps)] for horizon h, matched FIFO per symbol (due = fill t + h, processed 0-5 s later)."""
    by_sym: dict[str, list[tuple]] = {}
    for f in j.fills:
        by_sym.setdefault(f[1], []).append(f)
    ptr = {s: 0 for s in by_sym}
    out = []
    for t, sym, hh, bps in j.markouts:
        if hh != h or sym not in by_sym:
            continue
        fl, p = by_sym[sym], ptr[sym]
        while p < len(fl) and fl[p][0] + h < t - 5.01:
            p += 1
        if p < len(fl) and fl[p][0] + h <= t + 0.05:
            out.append((fl[p], bps))
            p += 1
        ptr[sym] = p
    return out


# ------------------------------------------------------------------ analysis
def analyse(j: Journal, since: float | None = None, until: float | None = None, block_h: float = 12.0,
            seeds: int = 8, resamples=(2000, 10000)) -> dict:
    ivs = active_intervals(j, since, until)
    act_s, wall_s, gaps = active_seconds(j, since, until)
    fills = [f for f in j.fills if (since is None or f[0] >= since) and (until is None or f[0] <= until)]
    maker = [f for f in fills if f[7]]
    taker = [f for f in fills if not f[7]]
    vol = sum(f[5] for f in fills)
    vm, vt = sum(f[5] for f in maker), sum(f[5] for f in taker)
    fm, ft = sum(f[6] for f in maker), sum(f[6] for f in taker)
    sch_m, sch_t = j.start.get("maker_fee_bps"), j.start.get("taker_fee_bps")
    pnl = sum(d for _, _, d in ivs)
    iv_s = sum(b - a for a, b, _ in ivs)
    hours = act_s / 3600
    blocks = make_blocks(ivs)
    ci = ci_sweep([b[1] for b in blocks], block_h, seeds, resamples)
    # mark-outs: journal means (the bot's own) and the matched, USD-weighted version
    mo = {}
    for h in HORIZONS:
        raw = [b for t, _, hh, b in j.markouts if hh == h and (since is None or t >= since) and (until is None or t <= until)]
        mt = [(f, b) for f, b in match_markouts(j, h) if (since is None or f[0] >= since) and (until is None or f[0] <= until)]
        wsum = sum(f[5] for f, _ in mt)
        mo[str(h)] = {
            "mean_bps": (sum(raw) / len(raw)) if raw else None, "n": len(raw),
            "coverage": (len(raw) / len(fills)) if fills else None,
            "usd_weighted_bps": (sum(f[5] * b for f, b in mt) / wsum) if wsum else None,
            "maker_mean_bps": _mean([b for f, b in mt if f[7]]), "taker_mean_bps": _mean([b for f, b in mt if not f[7]]),
        }
    # inventory and worst day (SGT days, active intervals only)
    inv = [(r[2], r[3]) for r in j.status if (since is None or r[0] >= since) and (until is None or r[0] <= until)]
    days: dict[str, list[float]] = {}
    for a, b, d in ivs:
        k = datetime.fromtimestamp(b, SGT).strftime("%Y-%m-%d")
        e = days.setdefault(k, [0.0, 0.0])
        e[0] += d
        e[1] += b - a
    worst = min(days.items(), key=lambda kv: kv[1][0]) if days else None
    return {
        "engine": j.name, "files": j.files, "markets": j.start.get("markets"),
        "since": since, "until": until,
        "active_h": hours, "wall_h": wall_s / 3600, "gaps_over_10min_h": [round((b - a) / 3600, 2) for a, b in gaps if b - a > 600],
        "n_gaps": len(gaps),
        "fills": len(fills), "maker_fills": len(maker), "taker_fills": len(taker),
        "volume_usd": vol, "maker_volume_usd": vm, "taker_volume_usd": vt,
        "fees_usd": fm + ft, "fees_maker_usd": fm, "fees_taker_usd": ft,
        "fee_bps_realised_all": (fm + ft) / vol * 1e4 if vol else None,
        "fee_bps_maker_realised": fm / vm * 1e4 if vm else None, "fee_bps_taker_realised": ft / vt * 1e4 if vt else None,
        "fee_bps_maker_schedule": sch_m, "fee_bps_taker_schedule": sch_t,
        "markout": mo,
        "pnl_usd": pnl, "pnl_active_h": iv_s / 3600,
        "net_usd_per_fill": pnl / len(fills) if fills else None,
        "net_bps_of_volume": pnl / vol * 1e4 if vol else None,
        "pnl_per_day": pnl / iv_s * 86400 if iv_s else None,
        "ci": ci,
        "max_inventory_gross_usd": max((a for a, _ in inv), default=None),
        "max_inventory_single_usd": max((b for _, b in inv), default=None),
        "worst_day": None if not worst else {"day_sgt": worst[0], "pnl_usd": worst[1][0], "active_h": worst[1][1] / 3600},
        "days_sgt": {k: {"pnl_usd": v[0], "active_h": v[1] / 3600} for k, v in sorted(days.items())},
    }


def _mean(x):
    return sum(x) / len(x) if x else None


# ------------------------------------------------------------------ output
def _f(x, nd=2, plus=False):
    if x is None:
        return "-"
    return f"{x:+,.{nd}f}" if plus else f"{x:,.{nd}f}"


def render(rows: list[dict]) -> str:
    out = ["| engine | active h (wall h) | fills | volume $ (maker / taker) | fees $ | fee bps maker / taker (schedule) | "
           "mark-out 1 / 5 / 30 s bps | net $/fill | net bps of vol | P&L $/day | 95% CI headline (min lower over seeds) | max inv $ | worst day $ |",
           "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        mo = r["markout"]
        mos = " / ".join(_f(mo[str(h)]["mean_bps"], 2, True) for h in HORIZONS)
        ci = r["ci"]
        cis = "-" if not ci.get("n_blocks") else (f"{ci['headline']['lo']:+,.2f} to {ci['headline']['hi']:+,.2f} "
                                                  f"(min lo {ci['lo_min']:+,.2f}{', blocks shrunk to %gh' % ci['L_hours'] if ci['shrunk'] else ''})")
        if r["fills"] < 30:
            cis += " [under 30 fills: not evidence]"
        wd = r["worst_day"]
        out.append(f"| {r['engine']} | {_f(r['active_h'])} ({_f(r['wall_h'])}) | {r['fills']} | "
                   f"{_f(r['volume_usd'], 0)} ({_f(r['maker_volume_usd'], 0)} / {_f(r['taker_volume_usd'], 0)}) | {_f(r['fees_usd'], 2)} | "
                   f"{_f(r['fee_bps_maker_realised'])} / {_f(r['fee_bps_taker_realised'])} "
                   f"({_f(r['fee_bps_maker_schedule'], 1)} / {_f(r['fee_bps_taker_schedule'], 1)}) | {mos} | "
                   f"{_f(r['net_usd_per_fill'], 4, True)} | {_f(r['net_bps_of_volume'], 2, True)} | {_f(r['pnl_per_day'], 2, True)} | {cis} | "
                   f"{_f(r['max_inventory_gross_usd'], 0)} | {'-' if not wd else _f(wd['pnl_usd'], 2, True) + ' (' + wd['day_sgt'] + ')'} |")
    return "\n".join(out)


def parse_time(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        d = datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=SGT)
        return d.timestamp()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("folder")
    ap.add_argument("--engines", default=None, help="comma list (default: all in the folder)")
    ap.add_argument("--since", default=None, help="ISO time (naive = SGT) or epoch seconds")
    ap.add_argument("--until", default=None)
    ap.add_argument("--out", default=None, help="directory for <folder name>.json")
    ap.add_argument("--block-h", type=float, default=12.0)
    ap.add_argument("--seeds", type=int, default=8)
    ap.add_argument("--resamples", default="2000,10000")
    x = ap.parse_args(argv)
    folder = Path(x.folder)
    names = x.engines.split(",") if x.engines else engines_in(folder)
    res = tuple(int(v) for v in x.resamples.split(","))
    rows = []
    for n in names:
        j = load_journal(folder, n)
        if not j.status:
            print(f"(no status lines for {n})", file=sys.stderr)
            continue
        rows.append(analyse(j, parse_time(x.since), parse_time(x.until), x.block_h, x.seeds, res))
        del j
    print(render(rows))
    if x.out:
        outd = Path(x.out)
        outd.mkdir(parents=True, exist_ok=True)
        (outd / f"{folder.name}.json").write_text(json.dumps(rows, indent=1, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
