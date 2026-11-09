"""XMR-premium pair economics (research only, public data, paper journals read-only).

    python -B research/economics-2026-11/xmr/xmr_econ.py                       # everything up to now
    python -B research/economics-2026-11/xmr/xmr_econ.py --until "2026-11-12 16:00"   # SGT; refresh after the paper stop
    python -B research/economics-2026-11/xmr/xmr_econ.py --refetch --rerun-wf  # also re-pull funding and redo the slow walk-forward

Phases: (0) funding fetch/merge, (1) walk-forward OOS from tools/xmr_backtest.py at 1.5x/$1,000 (slow, cached),
(2) forward OOS replay of the configured carry rule on the extended series, validated against the backtest tool,
(3) paper-journal reconciliation, (4) cost stack, (5) headline.  Outputs: out/*.json, out/*.csv (README.md is hand-written
around them).  Tax is not included anywhere.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import glob
import json
import math
import random
import statistics as st
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]                      # worktree root
sys.path.insert(0, str(ROOT / "tools"))
import xmr_data as XD  # noqa: E402

SGT = dt.timezone(dt.timedelta(hours=8))
HOUR = 3_600_000
HPY = 8760.0
BT = ROOT / "backtest-data" / "xmr-premium-2026-10-27"
DATA = HERE / "data"
OUT = HERE / "out"
MAIN_REPO = Path(r"C:\Users\JensonRadjawali\Downloads\lighter-bot")     # read-only: candle cache + paper journals
JOURNALS = MAIN_REPO / "logs" / "dn-paper-xmr"
CANDLES = MAIN_REPO / "data" / "cache" / "xmr"
TOUCH = BT / "touch-20261030-0946.csv"
FWD_START_MS = 1793080800000 + HOUR         # first funding hour after the backtest CSVs end (27 Oct 2026 06:00 UTC) = 07:00 UTC
NOTIONAL = 1000.0

# ---- configured rule (config.dn-xmr.example.yaml, units %/h on the premium = dYdX minus Lighter funding)
CFG = dict(tau=84.0, seed_h=336, entry=0.0032, exit_level=0.0021, flip_h=48, budget=0.096, cooldown=12, min_hold=8, confirm=6)
# ---- the backtest tool's own thresholds (Lc = 17.5% APR, M = 10% APR) for the validation run
BTCFG = dict(tau=84.0, seed_h=168, entry=0.0, exit_level=0.0, flip_h=48, budget=0.096, cooldown=12, min_hold=0, confirm=0)

# ---- running costs ($/month) -----------------------------------------------------------------------
COLLATERAL = 1534.0
AAVE_LO, AAVE_HI = 0.0382, 0.0437          # audit 6 Nov reading (DefiLlama, Aave v3 USDC Ethereum)
TRANSFERS = 3.0                             # audit assumption
HOSTS = {"linux_1gb": (5, 7), "linux_2gb": (10, 12), "windows_2gb": (22, 22), "windows_4gb": (44, 44)}   # Singapore, read 9 Nov
IMPACT_DAY = (0.0, 0.73)                    # own-order impact, $/day (README s.8, 6 snapshots)
DAYS_M = 30.4375


def sg(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000, SGT).strftime("%Y-%m-%d %H:%M")


def parse_until(s: str | None) -> int:
    if not s:
        return 1 << 62
    d = dt.datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=SGT)
    return int(d.timestamp() * 1000)


# ======================================================================= (0) data
def rd_csv(p: Path):
    d, px = {}, {}
    with p.open(newline="") as f:
        for r in csv.DictReader(f):
            ts = int(r["ts_ms"])
            d[ts] = float(r["rate_1h"])
            if r.get("ref_price"):
                px[ts] = float(r["ref_price"])
    return d, px


def refetch() -> None:
    # dYdX: 100 rows per page back to 15 Oct; Lighter: one window (the endpoint takes any span)
    rows, before, stop = {}, None, XD.iso_ms("2026-10-15T00:00:00Z")
    while True:
        p = {"limit": 100}
        if before:
            p["effectiveBeforeOrAt"] = before
        r = XD.http("GET", XD.DYDX + "historicalFunding/XMR-USD", params=p, gap=0.3)["historicalFunding"]
        if not r:
            break
        for x in r:
            rows[XD.hour_round(XD.iso_ms(x["effectiveAt"]))] = (float(x["rate"]), float(x["price"]))
        old = min(XD.iso_ms(x["effectiveAt"]) for x in r)
        if old < stop:
            break
        before = XD.ms_iso(old - 1)
    XD.write_funding(DATA / "dydx_ext.csv", rows)
    s, end = int(dt.datetime(2026, 10, 15, tzinfo=dt.timezone.utc).timestamp()), int(time.time())
    rows = {}
    r = XD.http("GET", XD.LIGHTER + "fundings", gap=1.1, params=dict(market_id=77, resolution="1h", start_timestamp=s, end_timestamp=end, count_back=0))
    for x in r.get("fundings", []):
        v = float(x["rate"]) / 100.0
        rows[XD.hour_round(int(x["timestamp"]) * 1000)] = (-v if x["direction"] == "short" else v, None)
    XD.write_funding(DATA / "lighter_ext.csv", rows)


def load_series(until_ms: int):
    """Hourly arrays on the grid [t0, tN] (tN = last hour with BOTH venues, <= until). Returns dict."""
    dd, dpx = rd_csv(BT / "funding_dydx_XMR.csv")
    ll, _ = rd_csv(BT / "funding_lighter_XMR.csv")
    d2, p2 = rd_csv(DATA / "dydx_ext.csv")
    l2, _ = rd_csv(DATA / "lighter_ext.csv")
    dd.update(d2); dpx.update(p2); ll.update(l2)
    t0 = min(ll)
    tN = min(max(dd), max(ll), until_ms)
    n = (tN - t0) // HOUR + 1
    rdv, rlv, pxv, miss = [], [], [], 0
    ld = ll_ = lp = None
    for k in range(n):
        t = t0 + k * HOUR
        if t in dd: ld = dd[t]
        else: miss += 1
        if t in ll: ll_ = ll[t]
        if t in dpx: lp = dpx[t]
        rdv.append(ld); rlv.append(ll_); pxv.append(lp)
    return dict(t0=t0, n=n, rd=rdv, rl=rlv, px=pxv, miss=miss)


# ======================================================================= (2) rule replay (carry only)
def replay(S: dict, start_k: int, end_k: int, cfg: dict, force_hold_at: int | None = None):
    """Carry-only replay of the bot's planner on hourly settled funding. spread[k] = (dYdX - Lighter) in %/h (premium > 0).
    EMA(tau) seeded with the SMA of the `seed_h` hours before start_k. Decision at tick k uses data <= k, fill at k,
    funding credited for ticks k+1..j (an exit at j still gets j's funding). Position closed at end_k-1 if still open (flagged).
    Returns (trades, hourly_pos) where trade = dict(k_in,k_out,fund_usd,hours,open_at_end)."""
    sp = [(S["rd"][k] - S["rl"][k]) * 100.0 for k in range(S["n"])]
    a = 1.0 - math.exp(-1.0 / cfg["tau"])
    k0 = start_k - 1
    e = sum(sp[k0 - cfg["seed_h"] + 1:k0 + 1]) / cfg["seed_h"]
    ema = {}
    ema[k0] = e
    for k in range(start_k, end_k):
        e += a * (sp[k] - e)
        ema[k] = e
    trades, pos, cool = [], None, -10**9
    below_n, short = 0, 0.0
    pos_hours = [0] * S["n"]
    for k in range(start_k, end_k):
        last = k == end_k - 1
        if pos is not None:
            m = ema[k]
            if m < cfg["exit_level"]:
                below_n += 1
                short += cfg["exit_level"] - m
            else:
                below_n, short = 0, 0.0
            wants = (below_n >= cfg["flip_h"]) or (short >= cfg["budget"] > 0)
            if (wants and k - pos["k_in"] >= cfg["min_hold"]) or last:
                pos["k_out"], pos["open_at_end"] = k, (last and not wants)
                trades.append(pos); pos = None; cool = k + cfg["cooldown"]; below_n, short = 0, 0.0
        if pos is None and k >= cool and not last:
            go = ema[k] > cfg["entry"] and all(ema[j] > 0 for j in range(max(k0, k - cfg["confirm"] + 1), k + 1))
            if force_hold_at is not None:
                go = k == force_hold_at
            if go and (force_hold_at is None or k == force_hold_at):
                pos = dict(k_in=k, qty=NOTIONAL / S["px"][k])
    for tr in trades:
        q = tr["qty"]
        tr["fund_usd"] = sum(q * S["px"][j] * (S["rd"][j] - S["rl"][j]) for j in range(tr["k_in"] + 1, tr["k_out"] + 1))
        tr["hours"] = tr["k_out"] - tr["k_in"]
        for j in range(tr["k_in"] + 1, tr["k_out"] + 1):
            pos_hours[j] = 1
    return trades, pos_hours


def validate_against_tool(S_unused=None) -> dict:
    """Run the backtest tool's run_rule2 (EMA84 entry+exit, shortfall budget 0.096, Lighter hedge, 1.5x, $1,000) over the
    backtest period and compare entry/exit ticks and gross funding with this file's replay on the same thresholds."""
    import xmr_backtest as XB
    XB.CACHE = CANDLES
    XB.XD.CACHE = CANDLES
    D = XB.Data()
    P = XB.Params(hedge="lighter", N=1000.0, lev=1.5)
    env = XB.Env(D, "lighter")
    ema = XB.ema_series(env, 84.0)
    spec = dict(ent=ema, exit=ema, M=XB.EXIT_M, B=env.Lc / XB.HPY * 100.0 * 48)
    k_a = env.vf + 168
    tr, _ = XB.run_rule2(D, env, P, [(k_a, D.n, 48)], spec)
    S = dict(t0=D.t0, n=D.n, rd=D.fdA["act"], rl=D.fl, px=[D.cl[D.mk(k)] for k in range(D.n)])
    Lc_pct_h = env.Lc / HPY * 100.0
    cfg = dict(BTCFG, entry=Lc_pct_h + XB.EXIT_M / HPY * 100.0, exit_level=Lc_pct_h, seed_h=168, confirm=0, min_hold=0)
    mine, _ = replay(S, k_a, D.n, cfg)
    rows = []
    for t in tr:
        rows.append(dict(src="tool", k_in=t[0], k_out=t[1], net=round(t[2], 2), fund=round(t[6], 2), costs=round(t[7], 2)))
    for t in mine:
        rows.append(dict(src="replay", k_in=t["k_in"], k_out=t["k_out"], fund=round(t["fund_usd"], 2), open_at_end=t["open_at_end"]))
    same_in = sum(1 for t in tr if any(m["k_in"] == t[0] for m in mine))
    same_out = sum(1 for t in tr if any(m["k_in"] == t[0] and abs(m["k_out"] - t[1]) <= 1 for m in mine))
    return dict(n_tool=len(tr), n_replay=len(mine), same_entry=same_in, same_exit_within_1h=same_out,
                tool_fund=round(sum(t[6] for t in tr), 1), replay_fund=round(sum(t["fund_usd"] for t in mine), 1),
                tool_net=round(sum(t[2] for t in tr), 1), tool_costs=round(sum(t[7] for t in tr), 1), rows=rows,
                thresholds=dict(entry_pct_h=round(cfg["entry"], 5), exit_pct_h=round(cfg["exit_level"], 5)))


# ======================================================================= (1) walk-forward (tool), cached
def run_walkforward(force: bool) -> dict:
    cache = OUT / "wf_cache.json"
    if cache.exists() and not force:
        return json.loads(cache.read_text())
    import xmr_backtest as XB
    XB.CACHE = CANDLES
    XB.XD.CACHE = CANDLES
    D = XB.Data()
    res = {}
    for lev in (1.5,):
        P = XB.Params(hedge="lighter", N=1000.0, lev=lev)
        info, trades, path = XB.walk_forward(D, P)
        wins = []
        for ts, te, prm, bv in info:
            wins.append(dict(ts=D.t0 + ts * HOUR, te=D.t0 + te * HOUR, prm=prm, train=bv,
                             pnl=path[min(te, D.n) - 1 - (info[0][0])] - (path[ts - 1 - info[0][0]] if ts > info[0][0] else 0.0)))
        res[str(lev)] = dict(
            trades=[dict(t_in=D.t0 + t[0] * HOUR, t_out=D.t0 + t[1] * HOUR, net=t[2], liq=t[3], fund=t[6], costs=t[7]) for t in trades],
            windows=wins, oos_start=D.t0 + info[0][0] * HOUR, oos_end=D.t0 + (D.n - 1) * HOUR,
            months=(D.n - 1 - info[0][0]) / 24 / DAYS_M)
    cache.write_text(json.dumps(res, indent=1))
    return res


# ======================================================================= stats helpers
def q(xs, p):
    xs = sorted(xs)
    i = p * (len(xs) - 1)
    lo, hi = int(math.floor(i)), int(math.ceil(i))
    return xs[lo] + (xs[hi] - xs[lo]) * (i - lo)


def boot_ci(xs, stat, B=20000, seed=1):
    r = random.Random(seed)
    n = len(xs)
    vals = [stat([xs[r.randrange(n)] for _ in range(n)]) for _ in range(B)]
    return q(vals, 0.025), q(vals, 0.975)


def t_ci(xs):
    n = len(xs)
    m = st.mean(xs)
    if n < 2:
        return m, m, m
    tq = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228, 11: 2.201, 12: 2.179,
          13: 2.160, 14: 2.145, 15: 2.131}.get(n - 1, 1.96)
    se = st.stdev(xs) / math.sqrt(n)
    return m, m - tq * se, m + tq * se


def block_boot_mean(xs, block, B, seed):
    """circular block bootstrap of the mean of an hourly series; returns (lo, hi) 95%."""
    r = random.Random(seed)
    n = len(xs)
    nb = math.ceil(n / block)
    vals = []
    for _ in range(B):
        tot = 0.0
        cnt = 0
        for _ in range(nb):
            s = r.randrange(n)
            for j in range(block):
                if cnt < n:
                    tot += xs[(s + j) % n]
                    cnt += 1
        vals.append(tot / n)
    return q(vals, 0.025), q(vals, 0.975)


# ======================================================================= (3) paper reconciliation
def paper_recon(S: dict, until_ms: int) -> dict:
    ev = []
    for f in sorted(glob.glob(str(JOURNALS / "dn-*.jsonl"))):
        for line in open(f, encoding="utf-8"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e["t"] * 1000 <= until_ms:
                ev.append(e)
    ev.sort(key=lambda e: e["t"])
    idx = {S["t0"] + k * HOUR: k for k in range(S["n"])}
    paper = {}      # hour ms -> {leg: (units, usd, estimate)}
    runs, cur = [], None
    for e in ev:
        k = e["kind"]
        if k == "start":
            cur = dict(start=e["t"], fills=[], last=None, epochs=[], fund_hours=set())
            runs.append(cur)
        elif cur is None:
            continue
        elif k == "fill": cur["fills"].append(e)
        elif k == "ledger": cur["last"] = e; cur.setdefault("ledgers", []).append(e)
        elif k == "epoch": cur["epochs"].append(e)
        elif k == "funding" and e["t"] >= 1793107657:           # run 3 on (runs 1-2 pre-audit-9 code)
            h = int(round(e["t"] / 3600)) * HOUR * 1000 // 1000
            hm = int(round(e["t"] / 3600)) * 3600 * 1000
            paper.setdefault(hm, {})[e["leg"]] = (e["units"], e["usd"], e.get("estimate"))
            cur["fund_hours"].add(hm)
    # daily table (SGT days), paper-booked vs settled on the same hours, per venue
    days = {}
    for hm, legs in sorted(paper.items()):
        if hm not in idx:
            continue
        k = idx[hm]
        px = S["px"][k]
        dday = dt.datetime.fromtimestamp(hm / 1000, SGT).strftime("%Y-%m-%d")
        row = days.setdefault(dday, dict(hours=0, p_dydx=0.0, s_dydx=0.0, p_lig=0.0, s_lig=0.0, n_d=0, n_l=0))
        if "txflow" in legs:
            u, usd, _ = legs["txflow"]
            row["p_dydx"] += usd; row["s_dydx"] += -u * px * S["rd"][k]; row["n_d"] += 1
        if "hedge" in legs:
            u, usd, _ = legs["hedge"]
            row["p_lig"] += usd; row["s_lig"] += -u * px * S["rl"][k]; row["n_l"] += 1
        row["hours"] += 1
    tot = {kk: sum(r[kk] for r in days.values()) for kk in ("p_dydx", "s_dydx", "p_lig", "s_lig", "n_d", "n_l")}
    # hours in market / awake / entries
    wall_start = runs[2]["start"] if len(runs) > 2 else runs[0]["start"]      # run 3
    last_t = max(e["t"] for e in ev)
    runs_out = []
    for i, r in enumerate(runs, 1):
        L = r["last"]
        if not L:
            continue
        segs = r["epochs"] + [L]
        awake = sum(s["hours"] for s in segs)
        inm = sum(s["hours_in_market"] for s in segs)
        tx = [f for f in r["fills"] if f["leg"] == "txflow"]
        hl = [f for f in r["fills"] if f["leg"] != "txflow"]
        vw = lambda fs: sum(f["px"] * f["sz"] for f in fs) / sum(f["sz"] for f in fs) if fs else float("nan")
        gap = (vw(hl) - vw(tx)) / vw(tx) * 1e4 if tx and hl else float("nan")
        fees = sum(f["fee"] for f in r["fills"])
        vol = sum(f["px"] * f["sz"] for f in tx)
        leg = sum(s["legging_cost"] for s in segs)
        # mark-based entry cost: ledger pnl - funding at the first ledger after the last fill
        mark = None
        if r["fills"]:
            tl = r["fills"][-1]["t"]
            aft = [x for x in r.get("ledgers", []) if x["t"] > tl]
            if aft:
                mark = aft[0]["pnl_usd"] - aft[0]["funding_usd"]
        runs_out.append(dict(run=i, start=sg(int(r["start"] * 1000)), awake_h=round(awake, 2), in_market_h=round(inm, 2),
                             fills=len(r["fills"]), fees_usd=round(fees, 3), vol_dydx_usd=round(vol, 1),
                             hl_minus_dydx_vwap_bps=round(gap, 1), legging_ledger_usd=round(leg, 3),
                             fees_plus_legging_per_1000=round((fees + leg) / (vol / 1000), 2) if vol else None,
                             mark_pnl_minus_funding_first_ledger=None if mark is None else round(mark, 2)))
    # hours: wall vs awake vs in market vs hours with settled data
    first_hour = int(math.ceil(wall_start / 3600)) * 3600 * 1000
    last_hour = min(S["t0"] + (S["n"] - 1) * HOUR, int(last_t // 3600) * 3600 * 1000)
    wall_h = (last_hour - first_hour) // HOUR + 1
    booked_hours = len(paper)
    miss_hours = [hm for hm in range(first_hour, last_hour + 1, HOUR) if hm not in paper and hm in idx]
    units = 1.68
    miss_net = sum(units * S["px"][idx[hm]] * (S["rd"][idx[hm]] - S["rl"][idx[hm]]) for hm in miss_hours)
    all_net = sum(units * S["px"][idx[hm]] * (S["rd"][idx[hm]] - S["rl"][idx[hm]]) for hm in range(first_hour, last_hour + 1, HOUR) if hm in idx)
    return dict(days=days, totals=tot, runs=runs_out, wall_hours=wall_h, booked_hours=booked_hours,
                missed_hours=len(miss_hours), settled_net_missed_hours_usd=round(miss_net, 2),
                settled_net_continuous_1p68_usd=round(all_net, 2),
                first_hour=sg(first_hour), last_hour=sg(last_hour), n_entries_run3_on=sum(1 for r in runs_out if r["run"] >= 3))


# ======================================================================= (4) executable cost from the 4 h touch capture
def touch_costs() -> dict:
    ent, ext = [], []
    with TOUCH.open(newline="") as f:
        for r in csv.DictReader(f):
            db, da, lb, la = float(r["d_bid"]), float(r["d_ask"]), float(r["l_bid"]), float(r["l_ask"])
            ds, dbuy, ls, lbuy = float(r["d_sell"]), float(r["d_buy"]), float(r["l_sell"]), float(r["l_buy"])
            dm, lm = (db + da) / 2, (lb + la) / 2
            ent.append(((dm - ds) / dm + (lbuy - lm) / lm) * 1e4)      # sell dYdX, buy Lighter, vs each mid
            ext.append(((dbuy - dm) / dm + (lm - ls) / lm) * 1e4)      # buy dYdX, sell Lighter
    out = {}
    for name, xs in (("entry", ent), ("exit", ext)):
        m = st.mean(xs)
        # 300 s blocks (seconds are autocorrelated); decimate by 60 s then bootstrap blocks of 5
        dec = xs[::60]
        lo, hi = block_boot_mean(dec, 5, 4000, 7)
        out[name] = dict(mean_bps=round(m, 2), median_bps=round(st.median(xs), 2), ci95_bps=[round(lo, 2), round(hi, 2)], n_sec=len(xs), n_dec=len(dec))
    return out


# ======================================================================= main
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--until", default=None, help='SGT cut-off, "YYYY-MM-DD HH:MM"')
    ap.add_argument("--refetch", action="store_true")
    ap.add_argument("--rerun-wf", action="store_true")
    ap.add_argument("--skip-validate", action="store_true")
    ap.add_argument("--no-fetch", action="store_true")
    a = ap.parse_args()
    OUT.mkdir(exist_ok=True); DATA.mkdir(exist_ok=True)
    until = parse_until(a.until)
    d_end = rd_csv(DATA / "dydx_ext.csv")[0]
    want = min(until, int(time.time() * 1000) - 2 * HOUR)
    if a.refetch or (max(d_end) < want and not a.no_fetch):
        print("fetching funding ...", flush=True)
        refetch()
    S = load_series(until)
    res = dict(asof=sg(S["t0"] + (S["n"] - 1) * HOUR), until=a.until, data_miss_dydx_hours=S["miss"])
    print("series", sg(S["t0"]), "->", res["asof"], "n", S["n"], flush=True)

    # ---- (2a) validation of the replay against the tool
    if not a.skip_validate:
        vp = OUT / "validation.json"
        if vp.exists() and not a.rerun_wf:
            val = json.loads(vp.read_text())
        else:
            val = validate_against_tool()
            vp.write_text(json.dumps(val, indent=1))
        res["validation"] = {k: v for k, v in val.items() if k != "rows"}
        print("validation", res["validation"], flush=True)

    # ---- (1) walk-forward OOS
    wf = run_walkforward(a.rerun_wf)["1.5"]
    months = wf["months"]
    nets = [t["net"] for t in wf["trades"]]
    funds = [t["fund"] for t in wf["trades"]]
    costs_model = [t["costs"] for t in wf["trades"]]
    top3 = sorted(nets, reverse=True)[:3]
    rest = sorted(nets)[:-3]
    wf_pm = sum(nets) / months
    lo_t, hi_t = boot_ci(nets, lambda x: sum(x) / months, 20000, 11)
    lo_t2, hi_t2 = boot_ci(nets, lambda x: sum(x) / months, 20000, 12)
    wpn = [w["pnl"] for w in wf["windows"]]
    wm, wl, wh = t_ci(wpn)
    lo_m, hi_m = boot_ci(wpn, lambda x: sum(x) / len(x), 20000, 13)
    lo_m2, hi_m2 = boot_ci(wpn, lambda x: sum(x) / len(x), 20000, 14)
    scale = DAYS_M / 30.0          # windows are 30 days (the last is shorter: treated as a month, as the tool's per-window table does)
    res["walkforward"] = dict(
        n_trades=len(nets), months=round(months, 2), oos_start=sg(wf["oos_start"]), oos_end=sg(wf["oos_end"]),
        total_net=round(sum(nets), 1), per_month=round(wf_pm, 2),
        trade_bootstrap_ci=[round(min(lo_t, lo_t2), 1), round(max(hi_t, hi_t2), 1)],
        n_windows=len(wpn), window_pnl=[round(x, 1) for x in wpn], window_mean=round(wm, 2),
        window_t_ci=[round(wl, 1), round(wh, 1)], window_bootstrap_ci=[round(min(lo_m, lo_m2), 1), round(max(hi_m, hi_m2), 1)],
        positive_windows=sum(1 for x in wpn if x > 0), window_min=round(min(wpn), 1), window_median=round(st.median(wpn), 1), window_max=round(max(wpn), 1),
        top3=[round(x, 1) for x in top3], top3_share=round(sum(top3) / sum(nets), 3),
        per_month_ex_top3=round(sum(rest) / months, 2),
        ex_top3_trade_bootstrap_ci=[round(x, 1) for x in boot_ci(rest, lambda x: sum(x) / months, 20000, 15)],
        fund_total=round(sum(funds), 1), model_costs_total=round(sum(costs_model), 1),
        model_cost_per_roundtrip=round(sum(costs_model) / len(costs_model), 2), liq=sum(1 for t in wf["trades"] if t["liq"]))

    # ---- costs per round trip
    tc = touch_costs()
    fee_bps = 5.0
    touch_entry = (tc["entry"]["mean_bps"] + fee_bps) / 10.0
    touch_exit = (tc["exit"]["mean_bps"] + fee_bps) / 10.0
    pr = paper_recon(S, until)
    entries_3_6 = [r for r in pr["runs"] if r["run"] in (3, 4, 5, 6)]
    paper_entry = st.mean(r["fees_plus_legging_per_1000"] for r in entries_3_6 if r["fees_plus_legging_per_1000"] is not None)
    paper_exit_model = 3.46
    rt = dict(
        paper=round(paper_entry + paper_exit_model, 2),                 # audit: mean paper entry runs 3-6 + modelled exit
        touch=round(touch_entry + touch_exit, 2),                       # 4 h executable capture at 0.42 XMR, +5 bps dYdX fee each way
        backtest_model=res["walkforward"]["model_cost_per_roundtrip"],
    )
    res["roundtrip_cost_per_1000"] = rt
    res["touch_costs"] = tc
    res["paper_entry_per_1000_runs3to6"] = round(paper_entry, 2)
    RT = rt["paper"]

    # ---- trade frequency of the configured rule on the whole extended series (in + out of sample), per month
    k_a = 1000                      # warm-up, then the whole history with the configured thresholds
    trades_all, _ = replay(S, max(k_a, CFG["seed_h"] + 1), S["n"], CFG)
    first_k = max(k_a, CFG["seed_h"] + 1)
    months_all = (S["n"] - first_k) / 24 / DAYS_M
    freq_full = len([t for t in trades_all if not t["open_at_end"]]) / months_all
    complete = [t for t in trades_all if not t["open_at_end"]]
    res["rule_full_history"] = dict(start=sg(S["t0"] + first_k * HOUR), months=round(months_all, 2), n_trades=len(trades_all),
                                    round_trips_per_month=round(freq_full, 3),
                                    mean_hold_h=round(st.mean(t["hours"] for t in trades_all), 0) if trades_all else None,
                                    gross_fund_per_month=round(sum(t["fund_usd"] for t in trades_all) / months_all, 2),
                                    net_per_month_paper_cost=round((sum(t["fund_usd"] for t in trades_all) - RT * len(complete)) / months_all, 2))
    freq = [0.7, freq_full if freq_full > 0 else 0.7, 1.3]

    # ---- (2) forward OOS
    fk = (FWD_START_MS - S["t0"]) // HOUR
    nF = S["n"] - fk
    res["forward"] = dict(start=sg(FWD_START_MS), end=res["asof"], hours=nF, days=round(nF / 24, 2))
    if nF > 30:
        # rule replay, fresh start (EMA seeded from the 336 h before, as the bot does)
        trades_f, pos_f = replay(S, fk, S["n"], CFG)
        # continuous hold from the start (what the rule does if it enters at once and never exits)
        hold_f, pos_h = replay(S, fk, S["n"], CFG, force_hold_at=fk)
        for name, tr, ph in (("rule", trades_f, pos_f), ("hold", hold_f, pos_h)):
            # hourly carry $ in market (qty of the trade holding that hour)
            hr = [0.0] * (S["n"] - fk)
            for t in tr:
                for j in range(t["k_in"] + 1, t["k_out"] + 1):
                    hr[j - fk] = t["qty"] * S["px"][j] * (S["rd"][j] - S["rl"][j])
            res["forward_" + name] = dict(trades=[dict(in_=sg(S["t0"] + t["k_in"] * HOUR), out=sg(S["t0"] + t["k_out"] * HOUR), hours=t["hours"],
                                                       fund=round(t["fund_usd"], 2), open_at_end=t["open_at_end"]) for t in tr],
                                          in_market_hours=sum(ph[fk:]), gross_total=round(sum(hr), 2))
            res["forward_" + name]["_hr"] = hr
        # daily gross carry on the continuous hold = the settled carry series the README's n=9 mean refers to
        hr = res["forward_hold"]["_hr"]
        # daily series aligned to SGT days, full days only
        def sgt_day(k): return dt.datetime.fromtimestamp((S["t0"] + k * HOUR) / 1000, SGT).strftime("%Y-%m-%d")
        dayv = {}
        for i, v in enumerate(hr):
            dayv.setdefault(sgt_day(fk + i), []).append(v)
        daily = {d: sum(v) for d, v in dayv.items() if len(v) == 24}
        dvals = list(daily.values())
        m, l_, h_ = t_ci(dvals)
        res["forward_daily"] = dict(n_days=len(dvals), mean=round(m, 3), sd=round(st.stdev(dvals), 3) if len(dvals) > 1 else None,
                                    t_ci=[round(l_, 2), round(h_, 2)], days={d: round(v, 2) for d, v in daily.items()},
                                    share_negative_hours=round(sum(1 for v in hr if v < 0) / len(hr), 3))
        # block bootstrap on the hourly series: several seeds, block lengths, resample counts; keep the most conservative lower bound
        boots = []
        for block in (12, 24):
            for B in (2000, 5000):
                for seed in (1, 2, 3, 4):
                    lo, hi = block_boot_mean(hr, block, B, seed)
                    boots.append(dict(block=block, B=B, seed=seed, lo_day=round(lo * 24, 3), hi_day=round(hi * 24, 3)))
        lo_min = min(b["lo_day"] for b in boots)
        hi_max = max(b["hi_day"] for b in boots)
        res["forward_bootstrap"] = dict(runs=boots, conservative_lo_day=lo_min, conservative_hi_day=hi_max,
                                        mean_day=round(sum(hr) / len(hr) * 24, 3))
        # last 7 days
        h7 = hr[-168:]
        lo7 = min(block_boot_mean(h7, b, 2000, s)[0] for b in (12, 24) for s in (1, 2, 3)) * 24
        hi7 = max(block_boot_mean(h7, b, 2000, s)[1] for b in (12, 24) for s in (1, 2, 3)) * 24
        d7 = [sum(h7[i:i + 24]) for i in range(0, 168, 24)]
        res["forward_last7"] = dict(mean_day=round(sum(h7) / 168 * 24, 3), ci_day=[round(lo7, 2), round(hi7, 2)], daily=[round(x, 2) for x in d7],
                                    n_hours=len(h7))
        h3 = hr[-72:]
        res["forward_last3"] = dict(mean_day=round(sum(h3) / 72 * 24, 3))
        # where the bot's 84 h EMA stands at the end of the data, against the 18.4% APR exit level
        sp_all = [(S["rd"][k] - S["rl"][k]) * 100.0 for k in range(S["n"])]
        al = 1.0 - math.exp(-1.0 / CFG["tau"])
        e_ = sum(sp_all[fk - 1 - CFG["seed_h"] + 1:fk]) / CFG["seed_h"]
        run_below, short_ = 0, 0.0
        for k in range(fk, S["n"]):
            e_ += al * (sp_all[k] - e_)
            if e_ < CFG["exit_level"]:
                run_below += 1; short_ += CFG["exit_level"] - e_
            else:
                run_below, short_ = 0, 0.0
        res["ema_end"] = dict(ema84_apr=round(e_ * HPY, 1), exit_level_apr=round(CFG["exit_level"] * HPY, 1), entry_level_apr=round(CFG["entry"] * HPY, 1),
                              hours_below_exit_level=run_below, shortfall_pct_h=round(short_, 4))
        # the premium itself, %/h and APR, last windows
        spp = [(S["rd"][k] - S["rl"][k]) * 100 for k in range(S["n"])]
        res["premium_apr"] = {f"last{d}d": round(st.mean(spp[-24 * d:]) * HPY, 1) for d in (1, 3, 7, 14)}
        # net $/month: gross daily carry in market * 30.44 * in-market fraction of the rule, minus round-trip cost at three frequencies
        in_frac_rule = res["forward_rule"]["in_market_hours"] / nF
        gross_m = (sum(hr) / len(hr)) * 24 * DAYS_M
        lo_m_f = lo_min * DAYS_M
        hi_m_f = hi_max * DAYS_M
        res["forward_month"] = dict(in_market_fraction_rule=round(in_frac_rule, 3),
                                    gross_per_month=round(gross_m, 2), gross_ci=[round(lo_m_f, 1), round(hi_m_f, 1)],
                                    rt_cost_per_month_at_freq={f"{f:.2f}/mo": round(f * RT, 2) for f in freq},
                                    net_per_month={f"{f:.2f}/mo": round(gross_m - f * RT, 2) for f in freq},
                                    net_ci={f"{f:.2f}/mo": [round(lo_m_f - f * RT, 1), round(hi_m_f - f * RT, 1)] for f in freq})
        for nm in ("forward_rule", "forward_hold"):
            res[nm].pop("_hr", None)

    # ---- (3) paper
    res["paper"] = {k: v for k, v in pr.items()}
    # ---- (4) cost stack ($/month)
    opp_lo, opp_hi = COLLATERAL * AAVE_LO / 12, COLLATERAL * AAVE_HI / 12
    host_base = sum(HOSTS["linux_2gb"]) / 2
    stack = dict(opportunity=[round(opp_lo, 2), round(opp_hi, 2)], opportunity_mid=round((opp_lo + opp_hi) / 2, 2), transfers=TRANSFERS,
                 hosts={k: v for k, v in HOSTS.items()}, host_base=host_base,
                 impact_per_month=[round(IMPACT_DAY[0] * DAYS_M, 1), round(IMPACT_DAY[1] * DAYS_M, 1)])
    fixed = stack["opportunity_mid"] + TRANSFERS + host_base
    stack["fixed_running_base_linux2gb"] = round(fixed, 2)
    res["cost_stack"] = stack

    # ---- (5) headline
    def line(name, c, lo, hi, host=host_base):
        fx = stack["opportunity_mid"] + TRANSFERS + host
        return dict(name=name, gross_after_trade_costs=round(c, 1), ci=[round(lo, 1), round(hi, 1)],
                    net_impact0=round(c - fx, 1), net_ci_impact0=[round(lo - fx, 1), round(hi - fx, 1)],
                    net_impact_max=round(c - fx - IMPACT_DAY[1] * DAYS_M, 1), net_ci_impact_max=[round(lo - fx - IMPACT_DAY[1] * DAYS_M, 1), round(hi - fx - IMPACT_DAY[1] * DAYS_M, 1)])
    H = []
    # backtest OOS: tool net (modelled trade costs, drawdown-free); CI = widest of trade-bootstrap and window-bootstrap
    wfw = res["walkforward"]
    lo_b = min(wfw["trade_bootstrap_ci"][0], wfw["window_bootstrap_ci"][0], wfw["window_t_ci"][0])
    hi_b = max(wfw["trade_bootstrap_ci"][1], wfw["window_bootstrap_ci"][1], wfw["window_t_ci"][1])
    H.append(line("backtest OOS (walk-forward, tool costs)", wf_pm, lo_b, hi_b))
    # same with measured paper RT cost instead of the model's
    alt = [t["fund"] - RT for t in wf["trades"]]
    alt_pm = sum(alt) / months
    lo_a, hi_a = boot_ci(alt, lambda x: sum(x) / months, 20000, 21)
    H.append(line("backtest OOS (walk-forward, paper RT cost)", alt_pm, lo_a, hi_a))
    H.append(line("backtest OOS without top 3 trades", sum(rest) / months, *res["walkforward"]["ex_top3_trade_bootstrap_ci"]))
    if "forward_month" in res:
        fm = res["forward_month"]
        c = fm["net_per_month"][f"{freq[1]:.2f}/mo"]
        lo, hi = fm["net_ci"][f"{freq[1]:.2f}/mo"]
        H.append(line("forward OOS (settled funding, rule freq)", c, lo, hi))
        # blended: precision-weighted (weights from CI half-widths) and plain mean of the two
        b1 = (H[1]["gross_after_trade_costs"], (H[1]["ci"][1] - H[1]["ci"][0]) / 3.92)
        b2 = (c, (hi - lo) / 3.92)
        w1, w2 = 1 / b1[1] ** 2, 1 / b2[1] ** 2
        bm = (b1[0] * w1 + b2[0] * w2) / (w1 + w2)
        bse = math.sqrt(1 / (w1 + w2))
        res["blend"] = dict(weights=dict(backtest=round(w1 / (w1 + w2), 3), forward=round(w2 / (w1 + w2), 3)))
        H.append(line("naive blend (inverse-variance; lets 13 days dominate)", bm, bm - 1.96 * bse, bm + 1.96 * bse))
        # time-pooled: 11 walk-forward windows (30 d each, own P&L) + the 13-day forward leg (gross carry of the held trade minus one
        # round trip at paper cost), ratio estimator sum(P&L)/sum(days), bootstrap over the 12 periods. Weights follow elapsed time.
        fwd_days = nF / 24.0
        fwd_pnl = res["forward_hold"]["gross_total"] - RT
        units = [(w, 30.0) for w in wpn[:-1]] + [(wpn[-1], 24.0)] + [(fwd_pnl, fwd_days)]
        def ratio(u): return sum(x for x, _ in u) / sum(d for _, d in u) * DAYS_M
        rr = random.Random(31)
        vals = [ratio([units[rr.randrange(len(units))] for _ in units]) for _ in range(20000)]
        pooled = ratio(units)
        res["pooled"] = dict(per_month=round(pooled, 2), ci=[round(q(vals, .025), 1), round(q(vals, .975), 1)], days_total=round(sum(d for _, d in units), 1),
                             forward_share_of_days=round(fwd_days / sum(d for _, d in units), 3))
        H.append(line("blended: time-pooled OOS (WF windows + forward)", pooled, q(vals, .025), q(vals, .975)))
    be = {}
    for nm, extra in (("impact0", 0.0), ("impact_max", IMPACT_DAY[1] * DAYS_M)):
        need_m = fixed + extra + freq[1] * RT
        be[nm] = dict(gross_carry_needed_per_month=round(need_m, 1), per_day=round(need_m / DAYS_M, 2), premium_apr_on_1000=round(need_m * 12 / NOTIONAL * 100, 1))
    res["breakeven"] = be
    res["headline"] = H
    # host alternatives on the blended central / forward central
    alts = {}
    for hk, (a_, b_) in HOSTS.items():
        host = (a_ + b_) / 2
        alts[hk] = {h["name"]: round(h["gross_after_trade_costs"] - stack["opportunity_mid"] - TRANSFERS - host, 1) for h in H}
    res["host_alternatives_net_impact0"] = alts
    for k in list(res):
        if k.startswith("forward_") and isinstance(res[k], dict):
            pass
    (OUT / "results.json").write_text(json.dumps(res, indent=1, default=str))
    print(json.dumps({k: res[k] for k in ("headline", "forward_daily", "forward_bootstrap", "forward_last7", "walkforward") if k in res}, indent=1, default=str)[:6000])


if __name__ == "__main__":
    main()
