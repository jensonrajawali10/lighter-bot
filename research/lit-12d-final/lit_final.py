"""LIT/USDC spot 12-day paper run: final analysis with the pre-registered rule (read-only on the journals).

    .venv\\Scripts\\python.exe research\\lit-12d-final\\lit_final.py [--folder DIR] [--engines a,b] [--out DIR]

Pre-registered rule (readiness audit 6 Nov 2026, Next checks 1): PROMOTE LIT spot only if the post-28-Oct
block-bootstrap 95% lower bound on P&L/day is above $0/day with the top counterparties excluded. Otherwise
NOT-WORTH. Fixed in this file BEFORE the finished run was looked at:
  - segment: 28 Oct 13:59:35 SGT -> run end, ACTIVE time only (status gaps > 120 s dropped);
  - bootstrap: moving-block, 12 h blocks of 20-min active-time block rates, 95% percentile CI, seeds 1-8 at
    2,000 and 10,000 resamples; the most conservative (lowest) lower bound over those 16 is the one used;
  - exclusion: the top 1 and the top 3 counterparties by share of fills (in the segment) have their fills removed
    and the P&L is re-scored; the verdict number is the lower of the two lower bounds;
  - the primary variant is w5_all_g1 (the 6 Nov audit's best of 5, so a winner's-curse pick on one tape).

Re-scoring without a counterparty R: segment P&L (the bot's own `pnl_net` deltas over active intervals) minus the
value change of R's fills alone, V_R(t) = cash_R(t) + pos_R(t) x mid(t) - fees_R(t), with mid(t) interpolated
from the 1-per-~70 s `lpp_snap` book mids (the bot marks to the book mid). Check: with R = all fills V_R should
reproduce the bot's own P&L; the residual is reported per variant as `recon_check`.
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import random
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import mm_costs as mc  # noqa: E402

DEFAULT_FOLDER = Path("C:/Users/JensonRadjawali/Downloads/lighter-bot/logs/paper-mainnet-litspot12dlat")
SPLIT = 1793167175.0                      # 28 Oct 2026 13:59:35 SGT (the 6 Nov audit's split)
PRIMARY = "w5_all_g1"
VARIANTS = ["w3", "w5", "w5_all_g1", "w8_all_g1", "w5_all_g1_vg"]
SEEDS, RES = 8, (2000, 10000)


# ------------------------------------------------------------------ mids and fill value
class Mid:
    def __init__(self, snaps):
        self.t = [a for a, _ in snaps]
        self.m = [b for _, b in snaps]

    def at(self, t):
        i = bisect.bisect_right(self.t, t)
        if i == 0:
            return self.m[0]
        if i == len(self.t):
            return self.m[-1]
        t0, t1 = self.t[i - 1], self.t[i]
        if t1 - t0 > 300:
            return self.m[i - 1]
        w = (t - t0) / (t1 - t0)
        return self.m[i - 1] * (1 - w) + self.m[i] * w


class Marks:
    """The bot's own mark at status times, backed out of its P&L: pnl = cash + pos x mark - fees over ALL fills,
    so mark = (pnl - cash + fees) / pos wherever |pos| >= 2 LIT (pnl_net has 4 decimals). Elsewhere the interpolated
    lpp_snap mid is used. (`n_glitch` counts marks more than 150 bps from the interpolated snapshot mid: fast
    spikes between two snapshots, kept because the bot's own P&L moved with them.)"""

    def __init__(self, j, mid: Mid):
        self.mid, self.d, self.n_fallback, self.n_glitch = mid, {}, 0, 0
        cash = pos = fees = 0.0
        p, fl = 0, j.fills
        for row in j.status:
            t, pnl = row[0], row[1]
            while p < len(fl) and fl[p][0] <= t:
                f = fl[p]
                cash -= f[2] * f[5]
                pos += f[2] * f[4]
                fees += f[6]
                p += 1
            if abs(pos) >= 2.0:
                m, mi = (pnl - cash + fees) / pos, mid.at(t)
                self.d[t] = m
                if abs(m - mi) / mi * 1e4 > 150:        # fast spikes the ~70 s book snapshots miss: real, kept
                    self.n_glitch += 1
            else:
                self.n_fallback += 1

    def at(self, t):
        v = self.d.get(t)
        return v if v is not None else self.mid.at(t)


def value_series(fills, mid, times):
    """V(t) = cash + pos*mid(t) - fees for the given fills alone, at ascending `times`."""
    out, cash, pos, fees, p = [], 0.0, 0.0, 0.0, 0
    for t in times:
        while p < len(fills) and fills[p][0] <= t:
            f = fills[p]
            cash -= f[2] * f[5]                 # buy (+1) pays usd, sell receives
            pos += f[2] * f[4]
            fees += f[6]
            p += 1
        out.append(cash + pos * mid.at(t) - fees)
    return out


def interval_value_changes(ivs, fills, mid):
    ts = sorted({x for a, b, _ in ivs for x in (a, b)})
    v = dict(zip(ts, value_series(fills, mid, ts)))
    return [v[b] - v[a] for a, b, _ in ivs]


def rescored(ivs, dv):
    return [(a, b, d - x) for (a, b, d), x in zip(ivs, dv)]


def summarise_ivs(ivs):
    blocks = mc.make_blocks(ivs)
    ci = mc.ci_sweep([b[1] for b in blocks], 12.0, SEEDS, RES)
    secs = sum(b - a for a, b, _ in ivs)
    pnl = sum(d for _, _, d in ivs)
    return {"pnl_usd": pnl, "active_h": secs / 3600, "per_day": pnl / secs * 86400 if secs else None, "ci": ci}


# ------------------------------------------------------------------ regimes
def hourly_vol(snaps):
    """{utc_hour: (realised vol bps over the hour, n returns)} from consecutive snaps <= 150 s apart."""
    ss = defaultdict(float)
    n = defaultdict(int)
    for (t0, m0), (t1, m1) in zip(snaps, snaps[1:]):
        if t1 - t0 <= 150 and m0 > 0:
            r = math.log(m1 / m0) * 1e4
            h = int(t1 // 3600)
            ss[h] += r * r
            n[h] += 1
    return {h: (math.sqrt(ss[h]), n[h]) for h in ss}


def tercile_split(ivs, snaps):
    vols = {h: v for h, (v, n) in hourly_vol(snaps).items() if n >= 40}
    hp, hs = defaultdict(float), defaultdict(float)
    for a, b, d in ivs:
        h = int(b // 3600)
        hp[h] += d
        hs[h] += b - a
    hours = [h for h in hp if h in vols and hs[h] >= 1800]
    if len(hours) < 9:
        return None
    order = sorted(hours, key=lambda h: vols[h])
    k = len(order) // 3
    groups = {"low": order[:k], "mid": order[k:2 * k], "high": order[2 * k:]}
    out = {}
    for name, hs_ in groups.items():
        sec = sum(hs[h] for h in hs_)
        pnl = sum(hp[h] for h in hs_)
        rates = [hp[h] / hs[h] * 86400 for h in hs_]
        rnd = random.Random(1)
        bs = sorted(sum(rnd.choice(rates) for _ in rates) / len(rates) for _ in range(10000))
        out[name] = {"hours": len(hs_), "active_h": sec / 3600, "pnl_usd": pnl, "per_day": pnl / sec * 86400,
                     "vol_bps_range": [min(vols[h] for h in hs_), max(vols[h] for h in hs_)],
                     "ci_iid_hours": [bs[250], bs[9749]]}
    return out


# ------------------------------------------------------------------ per variant
def lit_variant(folder: Path, eng: str) -> dict:
    j = mc.load_journal(folder, eng)
    snaps = j.mids.get("LIT/USDC") or next(iter(j.mids.values()))
    snapmid = Mid(snaps)
    mid = Marks(j, snapmid)
    t_end = j.stamps[-1]
    full = mc.analyse(j, None, None, 12.0, SEEDS, RES)
    post = mc.analyse(j, SPLIT, None, 12.0, SEEDS, RES)
    ivs = mc.active_intervals(j, SPLIT)
    base = summarise_ivs(ivs)
    seg_fills = [f for f in j.fills if f[0] >= SPLIT]
    cps = Counter(f[8] for f in seg_fills if f[8] not in (None, -1))
    n_fill = len(seg_fills)

    # per-counterparty economics in the segment, two ways
    #  hold-through: value change of that counterparty's fills alone (cash + pos x mark - fees). Includes the price
    #                exposure of the inventory those fills build, which the bot would have managed differently.
    #  edge-only:    sum over its fills of usd x 5 s mark-out / 1e4 - fee (spread capture net of fee and 5 s adverse
    #                selection). A fill with no 5 s mark-out (about 11%) gets the segment's mean 5 s mark-out.
    mo5 = {id(f): bps for f, bps in mc.match_markouts(j, 5)}
    seg_mo = [b_ for f, b_ in ((f, mo5.get(id(f))) for f in seg_fills) if b_ is not None]
    mo_default = sum(seg_mo) / len(seg_mo) if seg_mo else 0.0
    starts = [a_ for a_, _, _ in ivs]

    def edge_by_interval(fills_):
        out_ = [0.0] * len(ivs)
        for f in fills_:
            i = bisect.bisect_right(starts, f[0]) - 1
            if 0 <= i < len(ivs) and f[0] <= ivs[i][1]:
                out_[i] += f[5] * mo5.get(id(f), mo_default) / 1e4 - f[6]
        return out_

    by_cp = defaultdict(list)
    for f in j.fills:
        if f[8] in cps:
            by_cp[f[8]].append(f)
    vol_by_cp = {c: sum(f[5] for f in fl if f[0] >= SPLIT) for c, fl in by_cp.items()}
    top_ids = [c for c, _ in cps.most_common(12)]
    vol_ids = sorted(vol_by_cp, key=lambda c: -vol_by_cp[c])[:3]
    edge_by_cp = {c: sum(f[5] * mo5.get(id(f), mo_default) / 1e4 - f[6] for f in fl if f[0] >= SPLIT) for c, fl in by_cp.items()}
    edge_ids = sorted(edge_by_cp, key=lambda c: -edge_by_cp[c])[:3]
    cp_rows = []
    for c in sorted(set(top_ids) | set(vol_ids) | set(edge_ids), key=lambda c: -cps[c]):
        dv = interval_value_changes(ivs, by_cp[c], mid)
        ed = edge_by_interval(by_cp[c])
        seg_c = [f for f in by_cp[c] if f[0] >= SPLIT]
        cp_rows.append({"cp": c, "fills": len(seg_c), "fill_share": len(seg_c) / n_fill, "volume_usd": vol_by_cp[c],
                        "volume_share": vol_by_cp[c] / sum(f[5] for f in seg_fills),
                        "hold_through_pnl_usd": sum(dv), "hold_through_share": sum(dv) / base["pnl_usd"] if base["pnl_usd"] else None,
                        "edge_only_usd": sum(ed), "edge_only_share": sum(ed) / base["pnl_usd"] if base["pnl_usd"] else None})
    # exclusions: top 1 and top 3 by fill share (the pre-registered ones), top 3 by volume, and a stress: the 3
    # most profitable (edge-only) counterparties of all
    excl = {}
    plan = [("top1_by_fills", top_ids[:1]), ("top3_by_fills", top_ids[:3]), ("top3_by_volume", vol_ids)]
    plan.append(("stress_top3_most_profitable_by_edge", edge_ids))
    for label, ids in plan:
        r = sorted((f for c in ids for f in by_cp[c]), key=lambda f: f[0])
        ed = edge_by_interval(r)
        e = {"cp_ids": ids, "fills_removed_share": sum(cps[c] for c in ids) / n_fill,
             "volume_removed_share": sum(vol_by_cp[c] for c in ids) / sum(f[5] for f in seg_fills),
             "edge_only": summarise_ivs([(a_, b_, d - x_) for (a_, b_, d), x_ in zip(ivs, ed)]),
             "hold_through": summarise_ivs(rescored(ivs, interval_value_changes(ivs, r, mid)))}
        e["edge_removed_usd"] = sum(ed)
        excl[label] = e
    seg_edge_all = sum(edge_by_interval(seg_fills))

    # reconstruction check (R = all fills)
    allfills = sorted(j.fills, key=lambda f: f[0])
    dv_all = interval_value_changes(ivs, allfills, mid)
    recon = {"bot_pnl_usd": base["pnl_usd"], "rebuilt_pnl_usd": sum(dv_all),
             "max_abs_interval_err_usd": max((abs(d - x) for (a, b, d), x in zip(ivs, dv_all)), default=None),
             "marks_from_status": len(mid.d), "marks_fallback_small_pos": mid.n_fallback, "marks_over_150bps_from_snapshot_mid": mid.n_glitch}

    # regimes
    days = post["days_sgt"]
    terc = tercile_split(ivs, [s_ for s_ in snaps if s_[0] >= SPLIT])

    # LIT holding (lit_report.spot_holding definition) and price path
    pos = [f[9] for f in j.fills if f[9] is not None]
    need = -min(0.0, min(pos)) if pos else 0.0
    p0, p_split, p1 = snaps[0][1], snapmid.at(SPLIT), snaps[-1][1]
    hold = {"need_lit": need, "p_start": p0, "p_split": p_split, "p_end": p1,
            "holding_pnl_full_run_usd": need * (p1 - p0), "holding_pnl_post_split_usd": need * (p1 - p_split),
            "max_long_lit": max(0.0, max(pos)) if pos else 0.0}
    out = {"engine": eng, "t_end": t_end, "full_run": full, "post_split": post, "post_base": base,
           "counterparties_top": cp_rows, "exclusions": excl, "recon_check": recon, "days_sgt": days,
           "vol_terciles": terc, "holding": hold, "n_seg_fills": n_fill,
           "n_cp_known_fills": sum(cps.values()), "edge_only_all_fills_usd": seg_edge_all,
           "markout5_default_bps": mo_default}
    del j
    return out


def verdict(res: dict) -> dict:
    p = res[PRIMARY]
    ex = p["exclusions"]
    lo = {f"{k}/{d}": ex[k][d]["ci"]["lo_min"] for k in ("top1_by_fills", "top3_by_fills") for d in ("edge_only", "hold_through")}
    deciding = min(lo.values())
    return {"rule": "PROMOTE only if the post-28-Oct lower bound on P&L/day is > 0 with the top counterparties excluded, "
                    "under BOTH re-scoring definitions (edge-only and hold-through), top-1 and top-3 by fills, "
                    "using the lowest lower bound over 16 seed/resample combinations",
            "primary": PRIMARY, "lower_bounds": lo, "deciding_lower_bound_per_day": deciding,
            "deciding_edge_only": min(v for k, v in lo.items() if k.endswith("edge_only")),
            "deciding_hold_through": min(v for k, v in lo.items() if k.endswith("hold_through")),
            "base_lo_min": p["post_base"]["ci"]["lo_min"],
            "verdict": "PROMOTE" if deciding > 0 else "NOT-WORTH"}


# ------------------------------------------------------------------ render
def f(x, nd=2, plus=False):
    if x is None:
        return "-"
    return f"{x:+,.{nd}f}" if plus else f"{x:,.{nd}f}"


def fci(ci, key="headline"):
    h = ci[key]
    return f"{h['lo']:+.2f} to {h['hi']:+.2f}"


def render(res: dict, v: dict, summ: dict) -> str:
    L = []
    L.append("### Verdict\n")
    L.append(f"**{v['verdict']}**. Deciding number: lower bound {v['deciding_lower_bound_per_day']:+.2f} $/day ({PRIMARY}, "
             f"post-28-Oct, top counterparties excluded, lowest over 16 seed/resample combinations). "
             f"Edge-only re-scoring: {v['deciding_edge_only']:+.2f}; hold-through re-scoring: {v['deciding_hold_through']:+.2f}; "
             f"nobody excluded: {v['base_lo_min']:+.2f}. Detail: {', '.join(f'{k} {x:+.2f}' for k, x in v['lower_bounds'].items())}.\n")
    L.append("### Post-28-Oct 13:59 SGT, all five variants (active time, 12 h block bootstrap)\n")
    L.append("P&L/day with the top counterparties excluded, edge-only re-scoring (bot P&L minus the removed fills' net 5 s edge); "
             "lowest lower bound over 16 seeds in brackets:\n")
    L.append("| variant | active h | fills | P&L $ | P&L $/day | 95% CI seed 1 / 10k | lowest lower over 16 seeds | top-1 excl | top-3 excl | top-3 by volume excl | stress: 3 most profitable excl |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for e in VARIANTS:
        if e not in res:
            continue
        r = res[e]
        b = r["post_base"]
        cells = []
        for k in ("top1_by_fills", "top3_by_fills", "top3_by_volume", "stress_top3_most_profitable_by_edge"):
            x = r["exclusions"][k]["edge_only"]
            cells.append(f"{f(x['per_day'], 2, True)} ({x['ci']['lo_min']:+.2f})")
        L.append(f"| {e} | {f(b['active_h'], 1)} | {r['post_split']['fills']} | {f(b['pnl_usd'], 2, True)} | {f(b['per_day'], 2, True)} | "
                 f"{fci(b['ci'])} | {b['ci']['lo_min']:+.2f} | " + " | ".join(cells) + " |")
    L.append("\nSame, hold-through re-scoring (the value change of the removed fills alone is subtracted, so their inventory price exposure leaves too; much noisier):\n")
    L.append("| variant | top-1 excl | top-3 excl | top-3 by volume excl | stress: 3 most profitable excl |")
    L.append("|---|---|---|---|---|")
    for e in VARIANTS:
        if e not in res:
            continue
        cells = []
        for k in ("top1_by_fills", "top3_by_fills", "top3_by_volume", "stress_top3_most_profitable_by_edge"):
            x = res[e]["exclusions"][k]["hold_through"]
            cells.append(f"{f(x['per_day'], 2, True)} ({x['ci']['lo_min']:+.2f})")
        L.append(f"| {e} | " + " | ".join(cells) + " |")
    L.append("\n### Full run (26 Oct 15:35 SGT - 7 Nov 23:15 SGT), active time, next to the bot's own summary.md\n")
    L.append("| variant | active h (wall h) | fills | P&L $ (mine, active intervals) | P&L $ (summary.md) | P&L $/day mine | $/day summary.md | 95% CI seed 1 / 10k | lowest lower | mark-out 5 s bps | net bps of volume |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for e in VARIANTS:
        if e not in res:
            continue
        a = res[e]["full_run"]
        s = summ.get(e, {})
        L.append(f"| {e} | {f(a['active_h'], 1)} ({f(a['wall_h'], 1)}) | {a['fills']} | {f(a['pnl_usd'], 2, True)} | {f(s.get('pnl_net'), 2, True)} | "
                 f"{f(a['pnl_per_day'], 2, True)} | {f(s.get('pnl_per_day'), 2, True)} | {fci(a['ci'])} | {a['ci']['lo_min']:+.2f} | "
                 f"{f(a['markout']['5']['mean_bps'], 2, True)} | {f(a['net_bps_of_volume'], 2, True)} |")
    p = res[PRIMARY]
    L.append(f"\n### Counterparties, {PRIMARY}, post-28-Oct (share of {p['n_seg_fills']} fills; {p['n_cp_known_fills']} have a counterparty id)\n")
    L.append("| counterparty | fills | share of fills | volume $ | share of volume | edge-only $ (net 5 s edge after fee) | share of segment P&L | hold-through $ | share |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    pc = lambda x: "-" if x is None else f"{100 * x:.0f}%"  # noqa: E731
    for c in p["counterparties_top"]:
        L.append(f"| {c['cp']} | {c['fills']} | {100 * c['fill_share']:.1f}% | {f(c['volume_usd'], 0)} | {100 * c['volume_share']:.1f}% | "
                 f"{f(c['edge_only_usd'], 2, True)} | {pc(c['edge_only_share'])} | {f(c['hold_through_pnl_usd'], 2, True)} | {pc(c['hold_through_share'])} |")
    rc = p["recon_check"]
    L.append(f"\nAll fills' net 5 s edge in the segment: {f(p['edge_only_all_fills_usd'], 2, True)} $ against bot P&L {f(p['post_base']['pnl_usd'], 2, True)} $ "
             f"(the difference is inventory price P&L). Fills without a 5 s mark-out use {p['markout5_default_bps']:+.2f} bps. "
             f"Top-1 id {p['exclusions']['top1_by_fills']['cp_ids']}, top-3 {p['exclusions']['top3_by_fills']['cp_ids']}, top-3 by volume {p['exclusions']['top3_by_volume']['cp_ids']}. "
             f"Reconstruction check (rebuilt vs bot P&L, post-split): {f(rc['rebuilt_pnl_usd'], 2, True)} vs {f(rc['bot_pnl_usd'], 2, True)}, "
             f"worst interval error {f(rc['max_abs_interval_err_usd'], 3)} $; marks backed out of status: {rc['marks_from_status']}, "
             f"fallback to book mid (|pos| < 2 LIT): {rc['marks_fallback_small_pos']}.")
    L.append(f"\n### Regimes, {PRIMARY}, post-28-Oct\n")
    L.append("By SGT day (active hours in the day):\n")
    L.append("| day | active h | P&L $ | $/day-equivalent |")
    L.append("|---|---|---|---|")
    for d, x in p["days_sgt"].items():
        L.append(f"| {d} | {x['active_h']:.1f} | {f(x['pnl_usd'], 2, True)} | {f(x['pnl_usd'] / x['active_h'] * 24 if x['active_h'] > 0.5 else None, 2, True)} |")
    t = p["vol_terciles"]
    if t:
        L.append("\nBy hourly realised-vol tercile of the LIT mid (hours with at least 30 min active; 95% CI is an iid bootstrap over hours):\n")
        L.append("| tercile | hours | active h | vol bps/h range | P&L $ | $/day-equivalent | 95% CI |")
        L.append("|---|---|---|---|---|---|---|")
        for k in ("low", "mid", "high"):
            x = t[k]
            L.append(f"| {k} | {x['hours']} | {x['active_h']:.1f} | {x['vol_bps_range'][0]:.1f}-{x['vol_bps_range'][1]:.1f} | {f(x['pnl_usd'], 2, True)} | "
                     f"{f(x['per_day'], 2, True)} | {x['ci_iid_hours'][0]:+.2f} to {x['ci_iid_hours'][1]:+.2f} |")
    L.append("\n### Costs and holding, post-28-Oct\n")
    L.append("| variant | maker / taker volume $ | fee bps maker / taker (schedule 0.4 / 2.8) | mark-out 1 / 5 / 30 s bps | mark-out coverage 1 / 5 / 30 s | net $/fill | net bps of volume | max inv $ | worst day (SGT) | LIT holding needed | LIT price start / split / end | holding price P&L post-split $ |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for e in VARIANTS:
        if e not in res:
            continue
        r = res[e]
        a = r["post_split"]
        h = r["holding"]
        mo = a["markout"]
        wd = a["worst_day"]
        L.append(f"| {e} | {f(a['maker_volume_usd'], 0)} / {f(a['taker_volume_usd'], 0)} | {f(a['fee_bps_maker_realised'])} / {f(a['fee_bps_taker_realised'])} | "
                 f"{' / '.join(f(mo[k]['mean_bps'], 2, True) for k in ('1', '5', '30'))} | "
                 f"{' / '.join(f'{100 * mo[k]['coverage']:.0f}%' for k in ('1', '5', '30'))} | {f(a['net_usd_per_fill'], 4, True)} | {f(a['net_bps_of_volume'], 2, True)} | "
                 f"{f(a['max_inventory_gross_usd'], 0)} | {wd['pnl_usd']:+.2f} ({wd['day_sgt']}) | {f(h['need_lit'], 1)} LIT | "
                 f"{h['p_start']:.4f} / {h['p_split']:.4f} / {h['p_end']:.4f} | {f(h['holding_pnl_post_split_usd'], 2, True)} |")
    return "\n".join(L) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--folder", default=str(DEFAULT_FOLDER))
    ap.add_argument("--engines", default=",".join(VARIANTS))
    ap.add_argument("--out", default=str(Path(__file__).parent / "out"))
    x = ap.parse_args(argv)
    folder, out = Path(x.folder), Path(x.out)
    out.mkdir(parents=True, exist_ok=True)
    summ = {}
    sj = folder / "summary.json"
    if sj.exists():
        for k, s in json.loads(sj.read_text(encoding="utf-8")).items():
            summ[k] = {"pnl_net": s.get("pnl_net"), "pnl_per_day": s.get("pnl_per_day"), "hours": s.get("hours"),
                       "fills": s.get("fills")}
    res = {}
    for e in x.engines.split(","):
        print(f"[{datetime.now():%H:%M:%S}] {e} ...", file=sys.stderr, flush=True)
        res[e] = lit_variant(folder, e)
        (out / f"lit_final_{e}.json").write_text(json.dumps(res[e], indent=1, default=str), encoding="utf-8")
    v = verdict(res) if PRIMARY in res else {}
    (out / "lit_final_all.json").write_text(json.dumps({"verdict": v, "summary_md_json": summ, "variants": res}, indent=1, default=str),
                                            encoding="utf-8")
    md = render(res, v, summ) if v else ""
    (out / "lit_final_tables.md").write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
