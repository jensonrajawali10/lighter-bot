r"""Soak-run evidence and P&L / cost reconciliation for the paper bots (streaming, read-only).

    .venv\Scripts\python.exe tools\soak_recon.py --run LOGS_FOLDER [--bot mm|dn] [--from "YYYY-MM-DD HH:MM"]
        [--to "YYYY-MM-DD HH:MM"] [--out DIR] [--alerts FILE] [--config FILE] [--heartbeat-s 60]
        [--naked-tol-usd 10] [--engines w3,w5]

Times are SGT. LOGS_FOLDER is a journal folder (logs/dn-paper-xmr for the pair bot, logs/paper-mainnet-... for the
market maker). Writes DIR/soak-recon-<folder>.md and .json (or prints the markdown without --out). Exit 0 always;
the verdict is the list of FLAGS at the top of the report.

Sections (per run): 1 time, 2 liveness, 3 trading, 4 P&L reconciliation, 5 costs vs the model.

Definitions
- Active time: stamps (pair: the bot log's 30 s status lines, else journal ledger records; MM: start/status/stop);
  a silence over 120 s is the machine asleep or the bot down, listed as a gap and not counted.
- Pair P&L reconciliation (per process run, per epoch). Everything is recomputed from the journal: average-cost
  positions per leg from `fill` records (fees inside), `funding` records, the leg's collateral from `start`.
  (a) Ledger tie: the bot's epoch ledger (volume, fees, fills, funding) against the same sums from fills/funding.
  (b) Equity tie: the bot's reported pair P&L (ledger `pnl_usd`) against eq tx + eq hl on the log status line.
  (c) Cash/mark tie: from each log status line (eq per leg to 0.01, basis to 0.1 bp) the mark of each leg is solved
      out of the independent cash + fees + funding; the two marks must then reproduce the basis the bot reports on the
      same line. Residual = pos x (mark_tx - mark_hl x (1 + basis)) in USD. A wrong fee, fill, funding or sign makes it
      non-zero; it does NOT test whether the book mid is a price one could trade at (that is the MARK check in 5).
  Flag: any residual above $0.05 or above 1% of the gross P&L (|realised| + |unrealised| + fees + |funding|).
- Costs vs model (pair): fees + slippage against the decision-time touch (derived from each IOC limit and the
  configured slip) + the venue VWAP gap (hedge fill vs primary fill), per $ of primary volume, next to dn.costs_bps.
  The ledger's `legging_cost` is replayed (FIFO pieces, hedge price vs primary price at the basis EMA) with basis = 0
  and with an EMA rebuilt from the logged basis, so a legging figure that comes from the EMA and not from the prices paid
  shows up (COST flag). MARK flag: unrealised pair P&L that a constant entry basis would not produce.
- MM: realised / fees / volume / fills / pnl_net from `status` lines against an independent average-cost replay of the
  fills with marks implied by inv_usd; mark-outs and costs via tools/mm_costs.py.
Unknown journal kinds (other lanes add `stall`, kill-file events, ...) are counted, never fatal.
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

SGT = timezone(timedelta(hours=8))
GAP_S = 120.0
TOL_ABS = 0.05
TOL_REL = 0.01
NOISE_FLOOR = 0.02     # eq on the log line is printed to $0.01: below this a residual is rounding, not a finding
LAG_S = 3.0           # MM status counters can trail fills journaled in the last few seconds
SYNC_S = 0.25          # a ledger record and a log status line are the same instant only inside this (the dYdX mid moves in 1 s)
OUTAGE_GRACE_S = 40.0  # BasisEMA.observe is skipped while a venue is down: the logged basis is frozen around an outage

DN_HANDLED = {"start", "fill", "order", "hedge", "hedged", "funding", "funding-skip", "ledger", "epoch", "veto",
              "venue_down", "venue_up", "plan", "carry-seed", "collateral_alert", "collateral_ok", "cancel_all",
              "leg_flatten"}
MM_HANDLED = {"start", "status", "stop", "fill", "markout", "op", "guard", "lpp_snap", "veto", "volguard"}
FLAT_KINDS = ("stop", "flatten", "kill", "halt")          # journal kinds whose name marks a stop / flatten


# ------------------------------------------------------------------ small helpers
def parse_time(s):
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        d = datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=SGT)
        return d.timestamp()


def fmt_t(t):
    return "-" if t is None else datetime.fromtimestamp(t, SGT).strftime("%Y-%m-%d %H:%M:%S")


def fmt_d(s):
    if s is None:
        return "-"
    if s < 120:
        return f"{s:.0f} s"
    if s < 7200:
        return f"{s / 60:.1f} min"
    return f"{s / 3600:.2f} h"


def num(x, nd=2, plus=False):
    if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
        return "-"
    return f"{x:+,.{nd}f}" if plus else f"{x:,.{nd}f}"


def in_win(t, since, until):
    return (since is None or t >= since) and (until is None or t <= until)


def jsonl_lines(files, since=None, until=None, stats=None):
    """Yield parsed dicts with a numeric `t` inside [since, until]; bad lines are counted, never raised."""
    for fn in files:
        with open(fn, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    if stats is not None:
                        stats["bad_lines"] = stats.get("bad_lines", 0) + 1
                    continue
                if not isinstance(e, dict):
                    continue
                t = e.get("t")
                if not isinstance(t, (int, float)):
                    t = e.get("ts")                       # the alerts journal: `ts` epoch, `t` an ISO string
                    if not isinstance(t, (int, float)):
                        if stats is not None:
                            stats["bad_lines"] = stats.get("bad_lines", 0) + 1
                        continue
                    e["t"] = t
                if in_win(t, since, until):
                    yield e


def time_section(stamps, gap_s=GAP_S):
    """Wall and active hours and the gaps over gap_s, from stamps."""
    st = sorted(stamps)
    act, gaps = 0.0, []
    for a, b in zip(st, st[1:]):
        if b - a <= gap_s:
            act += b - a
        else:
            gaps.append({"start": a, "len_s": b - a})
    return {"first": st[0] if st else None, "last": st[-1] if st else None,
            "wall_h": (st[-1] - st[0]) / 3600 if len(st) > 1 else 0.0, "active_h": act / 3600,
            "gap_threshold_s": gap_s, "n_gaps": len(gaps), "gap_total_h": sum(g["len_s"] for g in gaps) / 3600,
            "gaps": gaps}


class AvgCost:
    """Average-cost position, the arithmetic of lbot/positions.py written independently."""

    def __init__(self):
        self.pos = self.avg = self.realized = self.fees = self.volume = self.funding = 0.0
        self.n = 0

    def apply(self, sgn, px, sz, fee):
        self.fees += fee
        self.volume += px * sz
        self.n += 1
        s = sgn * sz
        if self.pos == 0 or (self.pos > 0) == (s > 0):
            new = self.pos + s
            self.avg = (self.avg * abs(self.pos) + px * abs(s)) / abs(new)
            self.pos = new
            return
        c = min(abs(s), abs(self.pos))
        self.realized += c * (px - self.avg) * (1 if self.pos > 0 else -1)
        new = self.pos + s
        if abs(new) < 1e-12:
            self.pos = self.avg = 0.0
        elif (new > 0) == (self.pos > 0):
            self.pos = new
        else:
            self.pos, self.avg = new, px

    def cash_equity(self, capital):
        """capital + realised - fees + funding: everything but the unrealised leg."""
        return capital + self.realized - self.fees + self.funding


# ------------------------------------------------------------------ log files
LOG_TS = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),(\d{3}) (\w+) ")
DN_STATUS = re.compile(r"\| eq tx ([\d.]+) hl ([\d.]+) day ([-+]?[\d.]+)")
DN_MKT = re.compile(r"(\w+) tx ([+-][\d.]+) hl ([+-][\d.]+) naked \$(\d+) .*?basis ([+-]?[\d.]*) liq")


def log_t(m):
    d = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SGT)
    return d.timestamp() + int(m.group(2)) / 1000.0


def read_log(path, since, until, dn=True):
    """(status rows, lines by level, FATAL lines, stop/flatten lines). dn status row: t, eq_tx, eq_hl, day, mkts."""
    rows, levels, fatal, stops = [], Counter(), [], []
    if not path or not Path(path).exists():
        return rows, levels, fatal, stops
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = LOG_TS.match(line)
            if not m:
                continue
            t = log_t(m)
            if not in_win(t, since, until):
                continue
            levels[m.group(3)] += 1
            if "FATAL" in line:
                fatal.append((t, line[m.end():].strip()[:200]))
            if re.search(r"\bSTOP\b|FLATTEN|flattened|flattening", line):
                stops.append((t, line[m.end():].strip()[:200]))
            if dn:
                s = DN_STATUS.search(line)
                if s:
                    mk = {}
                    for g in DN_MKT.finditer(line):
                        b = g.group(5)
                        mk[g.group(1)] = {"tx": float(g.group(2)), "hl": float(g.group(3)), "naked": float(g.group(4)),
                                          "basis": float(b) if b not in ("", "+", "-") else None}
                    rows.append({"t": t, "eq_tx": float(s.group(1)), "eq_hl": float(s.group(2)),
                                 "day": float(s.group(3)), "mkts": mk})
    return rows, levels, fatal, stops


def supervisor_events(path, since, until):
    out = []
    if not path or not Path(path).exists():
        return out
    for line in open(path, encoding="utf-8", errors="replace"):
        m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d) (.*)", line)
        if not m:
            continue
        t = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=SGT).timestamp()
        if in_win(t, since, until):
            out.append((t, m.group(2).strip()[:160]))
    return out


def alerts_section(path, since, until, hb_s, sleep_gaps):
    """Heartbeat count / longest gap / gaps over 3 periods, alerts by level and key."""
    if not path or not Path(path).exists():
        return {"found": False}
    hb, alerts, other = [], Counter(), Counter()
    for e in jsonl_lines([path], since, until):
        k = e.get("kind")
        if k == "heartbeat":
            hb.append(e["t"])
        elif k in ("alert", "journal"):
            alerts[(e.get("level", "?"), e.get("key", "?"))] += 1
        else:
            other[str(k)] += 1
    hb.sort()
    gaps = [(a, b - a) for a, b in zip(hb, hb[1:])]
    long = [g for g in gaps if g[1] > 3 * hb_s]
    in_sleep = sum(1 for a, _ in long if any(s["start"] - 1 <= a <= s["start"] + s["len_s"] for s in sleep_gaps))
    return {"found": True, "path": str(path), "heartbeats": len(hb), "period_s": hb_s,
            "longest_gap_s": max((g[1] for g in gaps), default=None),
            "gaps_over_3_periods": len(long), "of_which_inside_sleep_gaps": in_sleep,
            "alerts": [{"level": l, "key": k, "n": n} for (l, k), n in sorted(alerts.items())],
            "other_kinds": dict(other), "first": hb[0] if hb else None, "last": hb[-1] if hb else None}


def find_alerts(logs_dir, folder, explicit):
    if explicit:
        return Path(explicit)
    for name in (folder.name, folder.name.replace("-paper", ""), folder.name.replace("dn-paper-", "dn-")):
        p = logs_dir / f"alerts-{name}.jsonl"
        if p.exists():
            return p
    for p in sorted(logs_dir.glob("alerts-*.jsonl")):
        ch = p.stem[len("alerts-"):]
        if folder.name.endswith(ch) or ch.endswith(folder.name):
            return p
    return None


# ------------------------------------------------------------------ pair bot
def load_dn_cfg(path):
    try:
        from lbot.strategies import dn_config as dc
        if path and Path(path).exists():
            return dc.load_dn_config(path, root=Path(path).parent)
        return dc.default_config()
    except Exception as ex:  # noqa: BLE001 - a config that no longer validates must not stop the report
        try:
            import yaml
            from lbot import config as core
            from lbot.strategies import dn_config as dc
            user = yaml.safe_load(Path(path).read_text(encoding="utf-8")) if path and Path(path).exists() else {}
            cfg = core._merge(dc.default_config(), user or {})
            cfg["_cfg_error"] = repr(ex)[:160]
            return cfg
        except Exception:  # noqa: BLE001
            return None


def fee_schedule(cfg, args):
    """{(leg, maker): bps}; leg 'txflow' = the primary venue. From the venue tables, overridable with --fees."""
    sch = {("txflow", True): 1.0, ("txflow", False): 5.0, ("hedge", True): 0.0, ("hedge", False): 0.0}
    src = "defaults (dYdX tier 1: 1 / 5 bps, Lighter 0 / 0)"
    try:
        from lbot.strategies import dn_config as dc
        if cfg:
            mk, tk = dc.hedge_fees(cfg)
            sch[("hedge", True)], sch[("hedge", False)] = float(mk), float(tk)
            pe = cfg["dn"].get("primary_env")
            if str(pe).startswith("dydx"):
                from lbot.dydx import get_dydx_env
                e = get_dydx_env(pe)
            else:
                from lbot.envs import ENVS
                e = ENVS[pe]
            sch[("txflow", True)], sch[("txflow", False)] = e.maker_fee_bps, e.taker_fee_bps
            src = "venue tables via the config"
    except Exception:  # noqa: BLE001
        pass
    if args.fees:
        for part in args.fees.split(","):
            k, v = part.split("=")
            leg, role = k.split(":")
            sch[(leg, role == "maker")] = float(v)
        src += " + --fees"
    return sch, src


def legging_replay(fills, basis_at):
    """Replay delta_neutral._hedged on journal fills: FIFO primary pieces covered by hedge fills of the other sign.
    basis_at(t) -> basis in bps. Returns (cost USD, matched notional)."""
    q = deque()
    cost = notional = 0.0
    for f in fills:
        sg = 1 if f["side"] == "buy" else -1
        units = sg * f["sz"]
        if f["leg"] == "txflow":
            p = {"u": units, "px": f["px"]}
            while q and (q[0]["u"] > 0) != (p["u"] > 0) and abs(p["u"]) > 1e-12:     # nets with older opposite fills
                take = min(abs(q[0]["u"]), abs(p["u"]))
                q[0]["u"] -= math.copysign(take, q[0]["u"])
                p["u"] -= math.copysign(take, p["u"])
                if abs(q[0]["u"]) < 1e-12:
                    q.popleft()
            if abs(p["u"]) > 1e-12:
                q.append(p)
        else:
            left = f["sz"]
            b = basis_at(f["t"])
            while q and left > 1e-12 and (q[0]["u"] > 0) != (units > 0):
                head = q[0]
                take = min(abs(head["u"]), left)
                fair = head["px"] / (1 + b / 1e4)
                cost += take * (fair - f["px"]) if sg < 0 else take * (f["px"] - fair)
                notional += take * f["px"]
                head["u"] -= math.copysign(take, head["u"])
                left -= take
                if abs(head["u"]) < 1e-12:
                    q.popleft()
    return cost, notional


def ema_basis_fn(rows, mkt, tau_s, t0):
    """EMA(tau) of the logged basis, seeded with the first sample of the run (as BasisEMA does)."""
    ts, ev = [], []
    ema = last_t = None
    for r in rows:
        if r["t"] < t0:
            continue
        b = (r["mkts"].get(mkt) or {}).get("basis")
        if b is None:
            continue
        if ema is None:
            ema = b
        else:
            ema += (1 - math.exp(-max(0.0, r["t"] - last_t) / tau_s)) * (b - ema)
        last_t = r["t"]
        ts.append(r["t"])
        ev.append(ema)

    def f(t):
        i = bisect.bisect_right(ts, t) - 1
        return ev[i] if i >= 0 else 0.0
    return f


def analyse_dn(folder, args, since, until):
    stats = {}
    files = sorted(folder.glob("dn-*.jsonl"))
    kinds, unknown, unknown_ex = Counter(), Counter(), {}
    starts, fills, orders, funding, ledgers, vetoes = [], [], [], [], [], Counter()
    venue, stalls, flat_kinds, hedges, collat = [], [], Counter(), 0, Counter()
    first_t = last_t = None
    for e in jsonl_lines(files, since, until, stats):
        k = str(e.get("kind"))
        kinds[k] += 1
        first_t = e["t"] if first_t is None else first_t
        last_t = e["t"]
        if k == "start":
            starts.append(e)
        elif k == "fill":
            fills.append(e)
        elif k == "order":
            orders.append(e)
        elif k == "funding":
            funding.append(e)
        elif k in ("ledger", "epoch"):
            ledgers.append(e)                       # an `epoch` record is the final ledger of the epoch it closes
        elif k == "veto":
            vetoes[(e.get("leg"), e.get("reason"))] += 1
        elif k in ("venue_down", "venue_up"):
            venue.append(e)
        elif k == "hedge":
            hedges += 1
        elif k in ("collateral_alert", "collateral_ok"):
            collat[k] += 1
        if "stall" in k:
            stalls.append(e)
        if any(w in k for w in FLAT_KINDS) or k == "leg_flatten":
            flat_kinds[k] += 1
        if k not in DN_HANDLED and "stall" not in k and not any(w in k for w in FLAT_KINDS):
            unknown[k] += 1
            unknown_ex.setdefault(k, {kk: vv for kk, vv in e.items() if kk != "t"})
    starts.sort(key=lambda e: e["t"])
    cfgname = (starts[0].get("config") if starts else None) or "config.dn.yaml"
    cfg_path = args.config or (folder.parent.parent / cfgname)
    cfg = load_dn_cfg(cfg_path)
    sch, sch_src = fee_schedule(cfg, args)
    logs_dir = folder.parent
    rows, levels, fatal, log_stops = read_log(logs_dir / f"bot-{folder.name}.log", since, until, dn=True)
    sup = supervisor_events(logs_dir / f"supervisor-{folder.name}.log", since, until)

    # ---- 1 time
    stamps = [r["t"] for r in rows] or [e["t"] for e in ledgers] or ([first_t] if first_t else [])
    ts_ = time_section(stamps, GAP_S if rows else max(GAP_S, 2.5 * 300))
    ts_["stamp_source"] = "bot log status lines" if rows else "journal ledger records (5 min cadence)"
    ts_["process_starts"] = [{"t": s["t"], "config": s.get("config"), "mode": s.get("mode")} for s in starts]
    ts_["restarts"] = max(0, len(starts) - 1)
    ts_["supervisor_events"] = [{"t": t, "text": x} for t, x in sup if "started" in x or "exited" in x][:60]
    ts_["fatal_lines"] = [{"t": t, "text": x} for t, x in fatal]
    ts_["stall_events"] = stalls[:50]
    ts_["n_stall_events"] = len(stalls)

    # ---- 2 liveness
    downs = [e for e in venue if e["kind"] == "venue_down"]
    ups = [e for e in venue if e["kind"] == "venue_up"]
    live = {"venue_down": dict(Counter(e.get("leg") for e in downs)), "venue_up": dict(Counter(e.get("leg") for e in ups)),
            "down_seconds": {}, "longest_down_s": max((e.get("down_s", 0) for e in ups), default=0)}
    for e in ups:
        live["down_seconds"][e.get("leg")] = live["down_seconds"].get(e.get("leg"), 0.0) + e.get("down_s", 0.0)
    live["alerts"] = alerts_section(find_alerts(logs_dir, folder, args.alerts), since, until, args.heartbeat_s, ts_["gaps"])
    live["stop_flatten_journal"] = dict(flat_kinds)
    live["stop_flatten_log_lines"] = [{"t": t, "text": x} for t, x in log_stops[:40]]
    live["n_stop_flatten_log_lines"] = len(log_stops)
    live["log_lines_by_level"] = dict(levels)
    live["collateral"] = dict(collat)

    # ---- 3 trading
    fills.sort(key=lambda e: e["t"])
    orc = Counter((o.get("leg"), o.get("side"), o.get("tag"), "ok" if o.get("ok") else "refused") for o in orders)
    agg = defaultdict(lambda: {"n": 0, "usd": 0.0, "fee": 0.0})
    for f in fills:
        a = agg[(f.get("leg"), f.get("side"), bool(f.get("maker", False)))]
        a["n"] += 1
        a["usd"] += f["px"] * f["sz"]
        a["fee"] += f.get("fee") or 0.0
    fee_rows = []
    for leg in ("txflow", "hedge"):
        for mk in (True, False):
            u = sum(a["usd"] for (l, s, m), a in agg.items() if l == leg and m == mk)
            fe = sum(a["fee"] for (l, s, m), a in agg.items() if l == leg and m == mk)
            if u:
                real = fe / u * 1e4
                fee_rows.append({"leg": leg, "role": "maker" if mk else "taker", "usd": u, "fee": fe, "realised_bps": real,
                                 "schedule_bps": sch[(leg, mk)], "ok": abs(real - sch[(leg, mk)]) <= 0.25})
    pos = defaultdict(lambda: {"txflow": 0.0, "hedge": 0.0})
    max_inv = {"txflow": 0.0, "hedge": 0.0}
    max_naked, naked_s, prev, last_px = 0.0, 0.0, None, {}
    for f in fills:
        sym = f.get("sym")
        if prev is not None and prev[0] > args.naked_tol_usd:
            naked_s += f["t"] - prev[1]
        pos[sym][f["leg"]] = f.get("pos", pos[sym][f["leg"]])
        last_px[sym] = f["px"]
        max_inv[f["leg"]] = max(max_inv[f["leg"]], abs(pos[sym][f["leg"]]) * f["px"])
        net = sum(abs(pos[s]["txflow"] + pos[s]["hedge"]) * last_px.get(s, 0.0) for s in pos)
        max_naked = max(max_naked, net)
        prev = (net, f["t"])
    log_naked = [m["naked"] for r in rows for m in r["mkts"].values()]
    trade = {"orders": [{"leg": k[0], "side": k[1], "tag": k[2], "result": k[3], "n": n} for k, n in sorted(orc.items(), key=str)],
             "fills": {f"{l}/{s}/{'maker' if m else 'taker'}": a for (l, s, m), a in sorted(agg.items(), key=str)},
             "fees_vs_schedule": fee_rows, "fee_schedule_source": sch_src,
             "vetoes": [{"leg": l, "reason": r, "n": n} for (l, r), n in sorted(vetoes.items(), key=str)],
             "hedge_orders": hedges, "unknown_kinds": dict(unknown), "unknown_examples": unknown_ex,
             "kind_counts": dict(kinds), "bad_lines": stats.get("bad_lines", 0),
             "max_inventory_usd": max_inv, "max_naked_usd_fills": max_naked, "naked_seconds_fills": naked_s,
             "naked_tol_usd": args.naked_tol_usd, "max_naked_usd_log": max(log_naked, default=None),
             "log_rows_naked_over_tol": sum(1 for x in log_naked if x > args.naked_tol_usd)}

    # ---- 4 + 5 per process run
    outages = [(e["t"] - e.get("down_s", 0.0) - OUTAGE_GRACE_S, e["t"] + OUTAGE_GRACE_S) for e in ups]
    runs = []
    for i, s in enumerate(starts):
        t1 = starts[i + 1]["t"] if i + 1 < len(starts) else float("inf")
        runs.append(dn_run(i + 1, s, s["t"], t1, fills, funding, ledgers, orders, rows, cfg, sch, args, outages))
    flags = [f for r in runs for f in r["flags"]]
    for x in fee_rows:
        if not x["ok"]:
            flags.append(f"FEE {x['leg']} {x['role']}: realised {x['realised_bps']:.2f} bps vs schedule {x['schedule_bps']}")
    if unknown:
        flags.append(f"INFO unknown journal kinds counted, not analysed: {dict(unknown)}")
    if fatal:
        flags.append(f"INFO {len(fatal)} FATAL log lines (safety loop silent: the machine slept or the loop hung)")
    if stalls:
        flags.append(f"INFO {len(stalls)} journaled stall events")
    return {"bot": "dn", "run_folder": str(folder), "window": {"from": since, "to": until, "first": first_t, "last": last_t},
            "time": ts_, "liveness": live, "trading": trade, "runs": runs, "flags": flags,
            "config": {"path": str(cfg_path), "costs_bps": ((cfg or {}).get("dn") or {}).get("costs_bps"),
                       "error": (cfg or {}).get("_cfg_error")}}


def dn_run(idx, start, t0, t1, fills_all, funding_all, ledgers_all, orders_all, rows_all, cfg, sch, args, outages=()):
    capt = float(start.get("capital_txflow") or 0.0)
    caph = float(start.get("capital_hedge") or 0.0)
    mkts = start.get("markets") or []
    fl = [f for f in fills_all if t0 <= f["t"] < t1]
    fu = [f for f in funding_all if t0 <= f["t"] < t1]
    led = sorted([e for e in ledgers_all if t0 <= e["t"] < t1], key=lambda e: e["t"])
    rows = [r for r in rows_all if t0 <= r["t"] < t1]
    ords = {o.get("cid"): o for o in orders_all if t0 <= o["t"] < t1}
    flags = []
    out = {"run": idx, "start": t0, "end": None if t1 == float("inf") else t1, "markets": mkts, "fills": len(fl)}

    # (a) ledger tie: sums since max(run start, ledger epoch) up to each snapshot
    led_checks = []
    pnl_checks = []
    for e in led:
        w0 = max(t0, e.get("epoch", t0))
        ff = [f for f in fl if w0 <= f["t"] <= e["t"]]
        uu = [f for f in fu if w0 <= f["t"] <= e["t"]]
        mine = {
            "tx_volume": sum(f["px"] * f["sz"] for f in ff if f["leg"] == "txflow"),
            "tx_fees": sum(f.get("fee") or 0.0 for f in ff if f["leg"] == "txflow"),
            "tx_fills": sum(1 for f in ff if f["leg"] == "txflow"),
            "hl_volume": sum(f["px"] * f["sz"] for f in ff if f["leg"] == "hedge"),
            "hl_fees": sum(f.get("fee") or 0.0 for f in ff if f["leg"] == "hedge"),
            "hl_fills": sum(1 for f in ff if f["leg"] == "hedge"),
            "funding_tx": sum(f["usd"] for f in uu if f["leg"] == "txflow"),
            "funding_hl": sum(f["usd"] for f in uu if f["leg"] == "hedge")}
        led_checks.append({"t": e["t"], "epoch": e.get("epoch"), "kind": e["kind"], "legging_cost": e.get("legging_cost", 0.0),
                           **{k: (e.get(k, 0.0), v) for k, v in mine.items()}})
        near = [r for r in rows if abs(r["t"] - e["t"]) <= SYNC_S]
        if near and e.get("start_equity") is not None and e.get("pnl_usd") is not None and e["kind"] == "ledger":
            r = min(near, key=lambda r: abs(r["t"] - e["t"]))
            pnl_checks.append({"t": e["t"], "reported": e["pnl_usd"], "from_log": r["eq_tx"] + r["eq_hl"] - e["start_equity"]})
    by_ep = {}
    for c in led_checks:
        by_ep[c["epoch"]] = c                                  # the last snapshot of each epoch in this run
    ep_rows, worst = [], {"abs": 0.0, "what": None, "t": None}
    for ep, c in by_ep.items():
        d = {"epoch": ep, "t": c["t"], "kind": c["kind"]}
        for k_, v in c.items():
            if not isinstance(v, tuple):
                continue
            rep, mine_ = v
            d[k_] = {"reported": rep, "recomputed": mine_, "resid": rep - mine_}
            tol = 1e-6 if k_.endswith("fills") else (TOL_ABS if ("fees" in k_ or "funding" in k_) else 0.5)
            if abs(rep - mine_) > tol:
                flags.append(f"RESIDUAL run {idx} epoch {fmt_t(ep)[:10]} {k_}: ledger {rep:.4f} vs journal sum {mine_:.4f}")
            if not k_.endswith("volume") and not k_.endswith("fills") and abs(rep - mine_) > worst["abs"]:
                worst = {"abs": abs(rep - mine_), "what": k_, "t": c["t"]}
        ep_rows.append(d)
    out["epochs"] = ep_rows
    pr = [abs(p["reported"] - p["from_log"]) for p in pnl_checks]
    out["equity_tie"] = {"n": len(pnl_checks), "max_resid": max(pr, default=None),
                         "mean_resid": sum(pr) / len(pr) if pr else None, "ledger_records": len(led),
                         "last_reported_pnl": pnl_checks[-1]["reported"] if pnl_checks else None}
    if pr and max(pr) > TOL_ABS:
        flags.append(f"RESIDUAL run {idx}: ledger pnl_usd vs eq tx + eq hl on the log line: max ${max(pr):.3f}")

    # (c) cash / mark tie from the log status lines
    legs = {"txflow": defaultdict(AvgCost), "hedge": defaultdict(AvgCost)}
    ev = sorted([("f", f["t"], f) for f in fl] + [("u", f["t"], f) for f in fu] + [("r", r["t"], r) for r in rows],
                key=lambda x: (x[1], {"f": 0, "u": 1, "r": 2}[x[0]]))
    fill_mismatch = pos_mismatch = skipped = in_outage = 0
    cash, drift_rows, worst_t = [], [], None
    unreal_last = None
    for kind, t, e in ev:
        if kind == "f":
            a = legs[e["leg"]][e["sym"]]
            a.apply(1 if e["side"] == "buy" else -1, e["px"], e["sz"], e.get("fee") or 0.0)
            if e.get("pos") is not None and abs(a.pos - e["pos"]) > 1e-6:
                fill_mismatch += 1
        elif kind == "u":
            legs[e["leg"]][e["sym"]].funding += e["usd"]
        else:
            if len(mkts) != 1:
                skipped += 1
                continue
            m = mkts[0]
            a, h = legs["txflow"][m], legs["hedge"][m]
            lr = e["mkts"].get(m)
            if lr is None:
                continue
            if any(o0 <= e["t"] <= o1 for o0, o1 in outages):
                in_outage += 1                              # basis frozen while a venue is down: not comparable
                continue
            if abs(lr["tx"] - a.pos) > 5e-4 or abs(lr["hl"] - h.pos) > 5e-4:
                pos_mismatch += 1
            ctx, chl = a.cash_equity(capt), h.cash_equity(caph)
            if not a.pos and not h.pos:
                res = max(abs(e["eq_tx"] - ctx), abs(e["eq_hl"] - chl))
                unreal_last = 0.0
            elif a.pos and h.pos and lr["basis"] is not None:
                mtx = a.avg + (e["eq_tx"] - ctx) / a.pos
                mhl = h.avg + (e["eq_hl"] - chl) / h.pos
                res = abs(a.pos * (mtx - mhl * (1 + lr["basis"] / 1e4)))
                unreal_last = (e["eq_tx"] - ctx) + (e["eq_hl"] - chl)
                drift_rows.append({"t": e["t"], "unreal": unreal_last, "q": min(abs(a.pos), abs(h.pos)), "mtx": mtx, "mhl": mhl,
                                   "pair": e["eq_tx"] + e["eq_hl"] - capt - caph})
            else:
                skipped += 1
                continue
            cash.append(res)
            if worst_t is None or res >= max(cash):
                worst_t = e["t"]
    out["cash_mark_tie"] = {"n": len(cash), "max_resid": max(cash, default=None),
                            "median_resid": sorted(cash)[len(cash) // 2] if cash else None, "worst_t": worst_t,
                            "rows_skipped": skipped, "rows_in_outage_windows": in_outage, "multi_market": len(mkts) != 1,
                            "log_position_mismatches": pos_mismatch, "journal_pos_mismatches": fill_mismatch}
    if cash and max(cash) > TOL_ABS:
        flags.append(f"RESIDUAL run {idx} cash/mark tie: max ${max(cash):.3f} at {fmt_t(worst_t)}")
    if pos_mismatch or fill_mismatch:
        flags.append(f"RESIDUAL run {idx}: position on the log line / journal fill disagrees with the fill replay "
                     f"({pos_mismatch} log rows, {fill_mismatch} fills)")
    out["realized"] = sum(x.realized for d in legs.values() for x in d.values())
    out["fees"] = sum(x.fees for d in legs.values() for x in d.values())
    out["funding"] = sum(x.funding for d in legs.values() for x in d.values())
    out["unrealized"] = unreal_last
    gross = abs(out["realized"]) + out["fees"] + abs(out["funding"]) + abs(unreal_last or 0.0)
    worst_all = max(worst["abs"], out["equity_tie"]["max_resid"] or 0.0, out["cash_mark_tie"]["max_resid"] or 0.0)
    out["gross_usd"] = gross
    out["worst_residual_usd"] = worst_all
    out["worst_residual"] = worst
    out["reported_pnl_last"] = out["equity_tie"]["last_reported_pnl"]
    if gross and worst_all > TOL_REL * gross and worst_all > NOISE_FLOOR:
        flags.append(f"RESIDUAL run {idx}: {worst_all:.3f} is over 1% of gross {gross:.2f}")
    out["costs"] = dn_costs(fl, ords, by_ep, rows, mkts, cfg, args, t0, drift_rows, flags, idx, out["funding"])
    out["flags"] = flags
    return out


def dn_costs(fl, ords, by_ep, rows, mkts, cfg, args, t0, drift_rows, flags, idx, funding_usd=0.0):
    d = ((cfg or {}).get("dn") or {})
    tx_slip = args.tx_slip_bps if args.tx_slip_bps is not None else float(d.get("entry", {}).get("taker_slip_bps", 40.0))
    hl_slip = args.hedge_slip_bps if args.hedge_slip_bps is not None else float(d.get("hedge", {}).get("slip_bps", 10.0))
    tau = float(d.get("entry", {}).get("basis_tau_s", 3600.0))
    model = d.get("costs_bps") or {}
    out = {"tx_slip_bps_cfg": tx_slip, "hedge_slip_bps_cfg": hl_slip, "basis_tau_s": tau, "model_costs_bps": model}
    tx = [f for f in fl if f["leg"] == "txflow"]
    hl = [f for f in fl if f["leg"] == "hedge"]
    txn = sum(f["px"] * f["sz"] for f in tx)
    hln = sum(f["px"] * f["sz"] for f in hl)
    fees = sum(f.get("fee") or 0.0 for f in fl)
    out["funding_usd"] = funding_usd
    out.update({"tx_notional": txn, "hedge_notional": hln, "fees_usd": fees, "fees_bps": fees / txn * 1e4 if txn else None})

    def slip(group, slp):
        num_ = den = 0.0
        for f in group:
            o = ords.get(f.get("cid"))
            if not o or not o.get("px"):
                continue
            sell = f["side"] == "sell"
            touch = o["px"] / (1 - slp / 1e4) if sell else o["px"] / (1 + slp / 1e4)   # IOC limit = touch -/+ slip
            n = f["px"] * f["sz"]
            num_ += ((touch - f["px"]) if sell else (f["px"] - touch)) / touch * 1e4 * n
            den += n
        return num_ / den if den else None
    out["tx_slip_bps"], out["hedge_slip_bps"] = slip(tx, tx_slip), slip(hl, hl_slip)
    # venue VWAP gap on the hedged volume: + = paid (bought dearer on the hedge leg than the primary leg sold, or the reverse)
    gap_usd, q = 0.0, deque()
    for f in fl:
        u = (1 if f["side"] == "buy" else -1) * f["sz"]
        if f["leg"] == "txflow":
            q.append({"u": u, "px": f["px"]})
            continue
        left = f["sz"]
        while q and left > 1e-12 and (q[0]["u"] > 0) != (u > 0):
            take = min(abs(q[0]["u"]), left)
            gap_usd += take * (f["px"] - q[0]["px"]) * (1 if u > 0 else -1)
            q[0]["u"] -= math.copysign(take, q[0]["u"])
            left -= take
            if abs(q[0]["u"]) < 1e-12:
                q.popleft()
    out["venue_gap_usd"] = gap_usd
    out["venue_gap_bps"] = gap_usd / hln * 1e4 if hln else None
    booked = sum(c["legging_cost"] for c in by_ep.values())
    out["legging_booked_usd"] = booked if by_ep else None
    out["legging_replay_b0_usd"] = legging_replay(fl, lambda t: 0.0)[0]
    out["legging_replay_ema_usd"] = None
    if len(mkts) == 1 and rows and by_ep:
        bfn = ema_basis_fn(rows, mkts[0], tau, t0)
        out["legging_replay_ema_usd"] = legging_replay(fl, bfn)[0]
        hts = [f["t"] for f in hl]
        out["ema_basis_mean_at_hedges_bps"] = sum(bfn(t) for t in hts) / len(hts) if hts else None
        out["legging_replay_resid_usd"] = booked - out["legging_replay_ema_usd"]
    if txn:
        k = 1000.0 / txn
        out["per_1000"] = {"fees": fees * k, "venue_gap": gap_usd * k, "ledger_legging": (booked or 0.0) * k,
                           "executed_fees_plus_venue_gap": (fees + gap_usd) * k,
                           "booked_fees_plus_ledger_legging": (fees + (booked or 0.0)) * k}
        out["realised_one_way_bps_executed"] = (fees + gap_usd) / txn * 1e4
        out["realised_one_way_bps_booked"] = (fees + (booked or 0.0)) / txn * 1e4
        if by_ep and abs(booked - gap_usd) > max(TOL_ABS, 0.002 * txn):
            flags.append(f"COST run {idx}: ledger legging {booked:+.2f} vs venue gap actually paid {gap_usd:+.2f} "
                         f"(${(booked - gap_usd) * k:+.2f} per $1,000 of entry)")
    try:
        out["model_one_way_bps"] = float(model.get("primary") or 0.0) + float(model.get("hedge_slip") or 0.0) * \
            float(model.get("hedge_taker_share", 1.0)) + float(model.get("legging") or 0.0)
    except (TypeError, ValueError):
        out["model_one_way_bps"] = None
    # mark-to-mid vs the prices paid: unrealised pair P&L + the venue gap on the held quantity (a constant entry basis
    # would leave exactly -gap), so the remainder is the book mid sitting off the prices paid
    out["entry_markout"], out["mark_vs_executable"] = {}, None
    hl_units = sum(f["sz"] for f in hl)
    if drift_rows and hl_units:
        gpu = gap_usd / hl_units

        def drift(r):
            return r["unreal"] + r["q"] * gpu
        last_fill_t = max(f["t"] for f in tx) if tx else None
        for h_ in (60, 300, 1800):
            near = [r for r in drift_rows if last_fill_t is not None and r["t"] >= last_fill_t + h_]
            if near:
                out["entry_markout"][str(h_)] = {"unrealized_usd": near[0]["unreal"], "drift_usd": drift(near[0]),
                                                  "t": near[0]["t"], "mark_tx": near[0]["mtx"], "mark_hl": near[0]["mhl"]}
        mx = max(drift_rows, key=lambda r: abs(drift(r)))
        ds = [drift(r) for r in drift_rows]
        out["mark_vs_executable"] = {"n": len(ds), "last_usd": ds[-1], "max_abs_usd": abs(drift(mx)), "max_t": mx["t"],
                                     "max_signed_usd": drift(mx), "mean_usd": sum(ds) / len(ds),
                                     "pair_pnl_last_usd": drift_rows[-1]["pair"], "pair_pnl_last_t": drift_rows[-1]["t"],
                                     "pnl_at_entry_basis_usd": -drift_rows[-1]["q"] * gpu - fees + out.get("funding_usd", 0.0),
                                     "mark_share_of_last_pnl_usd": drift(drift_rows[-1])}
        thr = max(0.25, 3 * (out.get("model_one_way_bps") or 35) / 1e4 * txn)
        if abs(drift(mx)) > thr:
            flags.append(f"MARK run {idx}: unrealised sits ${drift(mx):+.2f} away from what the prices paid imply at "
                         f"{fmt_t(mx['t'])} (mark-to-mid is not an executable value; threshold ${thr:.2f})")
    return out


# ------------------------------------------------------------------ market maker
def analyse_mm(folder, args, since, until):
    import mm_costs as mc
    names = args.engines.split(",") if args.engines else mc.engines_in(folder)
    logs_dir = folder.parent
    _, levels, fatal, log_stops = read_log(logs_dir / f"bot-{folder.name}.log", since, until, dn=False)
    sup = supervisor_events(logs_dir / f"supervisor-{folder.name}.log", since, until)
    engines, flags, all_unknown = [], [], Counter()
    for name in names:
        files = sorted(folder.glob(f"{name}-????????.jsonl"))
        stats = {}
        kinds, unknown, unknown_ex = Counter(), Counter(), {}
        starts, status, fills, vet, guards, ops, stops, stalls, stamps = [], [], [], Counter(), Counter(), Counter(), [], [], []
        for e in jsonl_lines(files, since, until, stats):
            k = str(e.get("kind"))
            kinds[k] += 1
            if k == "start":
                starts.append(e)
                stamps.append(e["t"])
            elif k == "status":
                status.append(e)
                stamps.append(e["t"])

            elif k == "stop":
                stops.append(e)
                stamps.append(e["t"])
            elif k == "fill":
                fills.append(e)
            elif k == "op":
                ops[(e.get("what"), e.get("side"), "ok" if e.get("ok") else "refused")] += 1
            elif k == "guard":
                for r in e.get("reasons") or []:
                    guards[r] += 1
            elif k == "veto":
                vet["veto:" + str(e.get("reason"))] += 1
            if "stall" in k:
                stalls.append(e)
            if k not in MM_HANDLED and "stall" not in k:
                unknown[k] += 1
                unknown_ex.setdefault(k, {kk: vv for kk, vv in e.items() if kk != "t"})
        all_unknown.update(unknown)
        starts.sort(key=lambda e: e["t"])
        ts_ = time_section(stamps)
        ts_.update({"process_starts": [{"t": s["t"]} for s in starts], "restarts": max(0, len(starts) - 1),
                    "n_stall_events": len(stalls), "stall_events": stalls[:50], "fatal_lines": []})
        runs = mm_runs(starts, status, fills, flags, name)
        by = defaultdict(lambda: {"n": 0, "usd": 0.0, "fee": 0.0})
        for f in fills:
            a = by[(f.get("sym"), f.get("side"), bool(f.get("maker", True)))]
            a["n"] += 1
            a["usd"] += f.get("usd", f["px"] * f["size"])
            a["fee"] += f.get("fee") or 0.0
        sch = {True: starts[0].get("maker_fee_bps") if starts else None, False: starts[0].get("taker_fee_bps") if starts else None}
        fee_rows = []
        for mk in (True, False):
            u = sum(a["usd"] for (s, sd, m), a in by.items() if m == mk)
            fe = sum(a["fee"] for (s, sd, m), a in by.items() if m == mk)
            if u:
                real = fe / u * 1e4
                ok = sch[mk] is None or abs(real - sch[mk]) <= 0.1
                fee_rows.append({"role": "maker" if mk else "taker", "usd": u, "fee": fe, "realised_bps": real,
                                 "schedule_bps": sch[mk], "ok": ok})
                if not ok:
                    flags.append(f"FEE {name} {'maker' if mk else 'taker'}: realised {real:.2f} bps vs schedule {sch[mk]}")
        inv = [max(abs(v) for v in (s.get("inv_usd") or {"x": 0}).values()) for s in status]
        trade = {"fills": len(fills), "volume_usd": sum(a["usd"] for a in by.values()),
                 "by": {f"{s}/{sd}/{'maker' if m else 'taker'}": a for (s, sd, m), a in sorted(by.items(), key=str)},
                 "fees_vs_schedule": fee_rows,
                 "ops": [{"what": k[0], "side": k[1], "result": k[2], "n": n} for k, n in sorted(ops.items(), key=str)],
                 "vetoes": dict(vet), "guard_reasons": dict(guards), "max_inventory_usd": max(inv, default=None),
                 "unknown_kinds": dict(unknown), "unknown_examples": unknown_ex, "kind_counts": dict(kinds),
                 "bad_lines": stats.get("bad_lines", 0)}
        j = mc.load_journal(folder, name)
        costs = mc.analyse(j, since, until, seeds=2, resamples=(2000,)) if j.status else None
        del j
        if costs:
            costs = {k: v for k, v in costs.items() if k not in ("days_sgt", "ci")}
        engines.append({"engine": name, "time": ts_, "trading": trade, "runs": runs, "costs": costs,
                        "stops": stops[:20]})
    live = {"alerts": alerts_section(find_alerts(logs_dir, folder, args.alerts), since, until, args.heartbeat_s,
                                     engines[0]["time"]["gaps"] if engines else []),
            "log_lines_by_level": dict(levels), "n_stop_flatten_log_lines": len(log_stops),
            "stop_flatten_log_lines": [{"t": t, "text": x} for t, x in log_stops[:40]],
            "fatal_lines": [{"t": t, "text": x} for t, x in fatal],
            "supervisor_events": [{"t": t, "text": x} for t, x in sup][:60]}
    if fatal:
        flags.append(f"INFO {len(fatal)} FATAL log lines")
    if all_unknown:
        flags.append(f"INFO unknown journal kinds counted, not analysed: {dict(all_unknown)}")
    return {"bot": "mm", "run_folder": str(folder), "window": {"from": since, "to": until}, "engines": engines,
            "liveness": live, "flags": flags}


def mm_runs(starts, status, fills, flags, name):
    """Per process run (start .. next start): replay the fills and compare with the bot's own status lines.
    A status line's counters can trail fills journaled in the last LAG_S (the two are written by different tasks), so
    the replay takes the fill prefix, within that lag, whose fill count equals the status' `fills` (else all fills up
    to the status time)."""
    bounds = [s["t"] for s in starts] + [float("inf")]
    out = []
    for i in range(len(starts)):
        t0, t1 = bounds[i], bounds[i + 1]
        st = [x for x in status if t0 <= x["t"] < t1 and "pnl_net" in x]
        fl = sorted([f for f in fills if t0 <= f["t"] < t1], key=lambda f: f["t"])
        books = defaultdict(AvgCost)
        snaps = [(0.0, 0.0, 0.0, 0, {})]                # state after k fills: realised, fees, volume, n, {sym: (pos, avg)}
        n_pos_mis = 0
        for f in fl:
            a = books[f["sym"]]
            a.apply(1 if f["side"] == "buy" else -1, f["px"], f["size"], f.get("fee") or 0.0)
            if f.get("pos") is not None and abs(a.pos - f["pos"]) > 1e-6 * max(1.0, abs(f["pos"])):
                n_pos_mis += 1
            snaps.append((sum(b.realized for b in books.values()), sum(b.fees for b in books.values()),
                          sum(b.volume for b in books.values()), sum(b.n for b in books.values()),
                          {k: (b.pos, b.avg) for k, b in books.items()}))
        ft = [f["t"] for f in fl]
        worst = {"pnl": 0.0, "realized": 0.0, "fees": 0.0, "volume": 0.0, "fills": 0}
        wt = None
        for x in st:
            hi = bisect.bisect_right(ft, x["t"])
            lo = bisect.bisect_left(ft, x["t"] - LAG_S)
            k = hi
            if "fills" in x:
                for kk in range(hi, lo - 1, -1):
                    if snaps[kk][3] == x["fills"]:
                        k = kk
                        break
            real, fees, vol, n, ps = snaps[k]
            unreal, ok = 0.0, True
            for sym, (pos, avg) in ps.items():
                if not pos:
                    continue
                iv = (x.get("inv_usd") or {}).get(sym)
                if iv is None or abs(iv) < 1e-9:
                    ok = False
                    continue
                unreal += pos * (iv / pos - avg)             # mark implied by inv_usd = pos x mid
            d = {"realized": abs(real - x.get("realized", real)), "fees": abs(fees - x.get("fees", fees)),
                 "volume": abs(vol - x["volume_usd"]) if "volume_usd" in x else 0.0,
                 "fills": abs(n - x["fills"]) if "fills" in x else 0,
                 "pnl": abs(real - fees + unreal - x["pnl_net"]) if ok else 0.0}
            for kx, v in d.items():
                if v > worst[kx]:
                    worst[kx] = v
                    wt = x["t"] if kx == "pnl" else wt
        gross = sum(abs(b.realized) + b.fees for b in books.values())
        r = {"run": i + 1, "start": t0, "n_status": len(st), "n_fills": len(fl), "worst": worst, "worst_pnl_t": wt,
             "journal_pos_mismatches": n_pos_mis, "reported_pnl_last": st[-1]["pnl_net"] if st else None, "gross_usd": gross}
        if worst["pnl"] > TOL_ABS or (gross and worst["pnl"] > TOL_REL * gross and worst["pnl"] > NOISE_FLOOR):
            flags.append(f"RESIDUAL {name} run {i + 1}: pnl_net vs fills replay ${worst['pnl']:.3f} at {fmt_t(wt)}")
        for kx, tol in (("realized", TOL_ABS), ("fees", 0.005), ("volume", 0.5), ("fills", 0)):
            if worst[kx] > tol:
                flags.append(f"RESIDUAL {name} run {i + 1} {kx}: status vs fills replay differ by {worst[kx]:.4f}")
        if n_pos_mis:
            flags.append(f"RESIDUAL {name} run {i + 1}: {n_pos_mis} fills whose journaled pos disagrees with the replay")
        out.append(r)
    return out


# ------------------------------------------------------------------ rendering
def table(head, rows):
    out = ["| " + " | ".join(head) + " |", "|" + "|".join("---" for _ in head) + "|"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def render_time(t):
    L = ["### 1. Time", "",
         f"Stamps: {t.get('stamp_source', 'start/status/stop lines')}. Wall {t['wall_h']:.2f} h, active {t['active_h']:.2f} h "
         f"(gaps over {t['gap_threshold_s']:.0f} s not counted): {t['n_gaps']} gaps, {t['gap_total_h']:.2f} h in total. "
         f"Process starts {len(t.get('process_starts', []))} ({t.get('restarts', 0)} restarts); FATAL log lines "
         f"{len(t.get('fatal_lines', []))}; journaled stall events {t.get('n_stall_events', 0)}.", ""]
    if t["gaps"]:
        g = sorted(t["gaps"], key=lambda g: -g["len_s"])[:12]
        L += ["Longest gaps:", "", table(["start (SGT)", "length"], [(fmt_t(x["start"]), fmt_d(x["len_s"])) for x in g]), ""]
    if t.get("process_starts"):
        L += ["Process starts:", "", table(["#", "start (SGT)"], [(i + 1, fmt_t(s["t"])) for i, s in enumerate(t["process_starts"])]), ""]
    if t.get("fatal_lines"):
        L += ["FATAL lines:", "", table(["time (SGT)", "line"], [(fmt_t(x["t"]), x["text"]) for x in t["fatal_lines"]]), ""]
    if t.get("stall_events"):
        L += ["Stall events (first 10):", "", "```", *[json.dumps(x, default=str)[:200] for x in t["stall_events"][:10]], "```", ""]
    return L


def render_live(lv):
    L = ["### 2. Liveness", ""]
    if "venue_down" in lv:
        L.append(f"Venue down events {lv['venue_down'] or 'none'}, up events {lv['venue_up'] or 'none'}; total down seconds "
                 f"{ {k: round(v, 1) for k, v in lv['down_seconds'].items()} or 'none'}, longest {lv['longest_down_s']} s.")
    a = lv["alerts"]
    if a.get("found"):
        L.append(f"Heartbeats ({a['path']}): {a['heartbeats']} between {fmt_t(a['first'])} and {fmt_t(a['last'])}; configured "
                 f"period {a['period_s']:.0f} s; longest gap {fmt_d(a['longest_gap_s'])}; {a['gaps_over_3_periods']} gaps over "
                 f"3 periods ({a['of_which_inside_sleep_gaps']} inside sleep gaps). Other record kinds: {a['other_kinds'] or 'none'}.")
        L += ["", "Alerts by level and key:", "",
              table(["level", "key", "n"], [(x["level"], x["key"], x["n"]) for x in a["alerts"]] or [("-", "-", 0)])]
    else:
        L.append("Heartbeats / alerts: no alerts journal found for this run (expected logs/alerts-<channel>.jsonl; "
                 "`--alerts FILE` points at one).")
    L.append("")
    if "stop_flatten_journal" in lv:
        L.append(f"STOP / FLATTEN: journal kinds {lv['stop_flatten_journal'] or 'none'}; log lines matching STOP/FLATTEN/flattened: "
                 f"{lv['n_stop_flatten_log_lines']}.")
    else:
        L.append(f"STOP / FLATTEN log lines: {lv['n_stop_flatten_log_lines']}.")
    L += [f"- {fmt_t(x['t'])} {x['text']}" for x in lv["stop_flatten_log_lines"][:6]]
    L.append(f"Log lines by level: {lv['log_lines_by_level']}.")
    if lv.get("collateral"):
        L.append(f"Collateral records: {lv['collateral']}.")
    L.append("")
    return L


def render_dn(R):
    L = [f"## Pair bot: {Path(R['run_folder']).name}", "",
         f"Window {fmt_t(R['window']['first'])} to {fmt_t(R['window']['last'])} SGT. Config {R['config']['path']}; model costs_bps "
         f"{R['config']['costs_bps']}.", ""]
    L += render_time(R["time"]) + render_live(R["liveness"])
    tr = R["trading"]
    L += ["### 3. Trading", "",
          table(["leg/side/role", "fills", "volume $", "fees $"], [(k, v["n"], num(v["usd"]), num(v["fee"], 4)) for k, v in tr["fills"].items()]), "",
          f"Fees against the schedule ({tr['fee_schedule_source']}):", "",
          table(["leg", "role", "volume $", "fees $", "realised bps", "schedule bps", "ok"],
                [(x["leg"], x["role"], num(x["usd"]), num(x["fee"], 4), num(x["realised_bps"], 3), x["schedule_bps"],
                  "yes" if x["ok"] else "NO") for x in tr["fees_vs_schedule"]] or [("-",) * 7]), "",
          "Orders:", "", table(["leg", "side", "tag", "result", "n"], [(o["leg"], o["side"], o["tag"], o["result"], o["n"]) for o in tr["orders"]] or [("-",) * 5]), "",
          "Vetoes by reason:", "", table(["leg", "reason", "n"], [(v["leg"], v["reason"], v["n"]) for v in tr["vetoes"]] or [("-", "-", 0)]), "",
          f"Max inventory $ per leg {{{', '.join(f'{k}: {num(v)}' for k, v in tr['max_inventory_usd'].items())}}}; max naked $ (fills) "
          f"{num(tr['max_naked_usd_fills'])}, naked seconds over ${tr['naked_tol_usd']:.0f}: {tr['naked_seconds_fills']:.0f}; "
          f"log max naked ${num(tr['max_naked_usd_log'], 0)} ({tr['log_rows_naked_over_tol']} status rows over tolerance). "
          f"Unknown kinds: {tr['unknown_kinds'] or 'none'}. Bad lines: {tr['bad_lines']}.", "",
          "### 4. P&L reconciliation (per process run)", "",
          "Residual = reported minus recomputed from fills, fees, funding records and marks implied by the bot's own equity "
          "(definitions in the tool's docstring). Flag above $0.05 or 1% of gross.", ""]
    rows = []
    for r in R["runs"]:
        et, cm = r["equity_tie"], r["cash_mark_tie"]
        rows.append((r["run"], fmt_t(r["start"]), r["fills"], num(r["fees"], 3), num(r["funding"], 3), num(r["realized"], 3),
                     num(r["unrealized"], 3), num(r["reported_pnl_last"], 3), num(et["max_resid"], 3), num(cm["max_resid"], 3),
                     f"{r['worst_residual_usd']:.3f}"))
    L += [table(["run", "start", "fills", "fees $", "funding $", "realised $", "unrealised (last) $", "reported P&L at last ledger record $",
                 "ledger vs log eq, max $", "cash/mark tie, max $", "worst residual $"], rows), ""]
    ep = []
    for r in R["runs"]:
        for e in r["epochs"]:
            ep.append((r["run"], fmt_t(e["epoch"])[:10], e["kind"], *[num(e[k]["resid"], 4) for k in ("tx_fees", "hl_fees", "funding_tx", "funding_hl")],
                       num(e["tx_volume"]["resid"], 2), f"{int(e['tx_fills']['resid'])}/{int(e['hl_fills']['resid'])}"))
    L += ["Per epoch ledger tie (last ledger record of each run x epoch; residual = ledger minus journal sum):", "",
          table(["run", "epoch (UTC Mon)", "record", "tx fees", "hl fees", "funding tx", "funding hl", "tx volume", "fills tx/hl"], ep or [("-",) * 9]), "",
          "Cash/mark tie rows: " + "; ".join(f"run {r['run']}: {r['cash_mark_tie']['n']} rows, median ${num(r['cash_mark_tie']['median_resid'], 4)}, "
                                              f"skipped {r['cash_mark_tie']['rows_skipped']}" for r in R["runs"]) + ".", "",
          "### 5. Costs versus model", ""]
    crow = []
    for r in R["runs"]:
        c = r["costs"]
        if not c.get("tx_notional"):
            crow.append((r["run"], "no fills") + ("",) * 7)
            continue
        p = c["per_1000"]
        crow.append((r["run"], num(c["tx_notional"], 0), num(p["fees"], 2), num(p["venue_gap"], 2), num(p["ledger_legging"], 2),
                     num(p["executed_fees_plus_venue_gap"], 2), num(p["booked_fees_plus_ledger_legging"], 2),
                     num(c["tx_slip_bps"], 1), num(c["hedge_slip_bps"], 1)))
    L += [table(["run", "primary notional $", "fees /$1k", "venue VWAP gap /$1k", "ledger legging /$1k", "executed (fees+gap) /$1k",
                 "booked (fees+ledger legging) /$1k", "primary slip vs touch bps", "hedge slip vs touch bps"], crow), ""]
    ow = [r["costs"]["model_one_way_bps"] for r in R["runs"] if r["costs"].get("model_one_way_bps") is not None]
    if ow and R["runs"]:
        c0 = R["runs"][0]["costs"]
        L.append(f"Model one-way cost (primary + hedge_slip x share + legging) = {ow[0]:.1f} bps = ${ow[0] / 10:.2f} per $1,000. "
                 f"Slippage reference = the touch implied by each IOC limit and the configured slip (primary {c0['tx_slip_bps_cfg']} bps, "
                 f"hedge {c0['hedge_slip_bps_cfg']} bps); the journal holds no decision-time mid, so the half spread sits inside the venue gap.")
    L += ["", "Legging replay (ledger `legging_cost` = hedge price vs primary price at the basis EMA):", ""]
    lr = [(r["run"], num(c["legging_booked_usd"], 2), num(c["legging_replay_b0_usd"], 2), num(c["legging_replay_ema_usd"], 2),
           num(c.get("legging_replay_resid_usd"), 2), num(c.get("ema_basis_mean_at_hedges_bps"), 1))
          for r in R["runs"] for c in [r["costs"]] if c.get("legging_booked_usd") is not None]
    L += [table(["run", "ledger legging $", "replay at basis = 0 $", "replay at rebuilt EMA $", "ledger - rebuilt $", "mean EMA basis at hedges bps"], lr or [("-",) * 6]), ""]
    mk = []
    for r in R["runs"]:
        m, em = r["costs"].get("mark_vs_executable"), r["costs"].get("entry_markout") or {}
        if m:
            mk.append((r["run"], num(m["pair_pnl_last_usd"], 2), num(m["pnl_at_entry_basis_usd"], 2), num(m["last_usd"], 2),
                       num(m["max_signed_usd"], 2), fmt_t(m["max_t"]),
                       num(em["60"]["drift_usd"], 2) if "60" in em else "-", num(em["300"]["drift_usd"], 2) if "300" in em else "-"))
    L += ["Mark-to-mid versus the prices paid. Mark drift = unrealised pair P&L + the venue gap paid on the held quantity "
          "(0 if the pair were marked at its entry basis). Pair P&L at last log row is the bot's own equity; at entry basis = "
          "-fees - gap paid on the held quantity + funding:", "",
          table(["run", "bot pair P&L, last log row $", "P&L at entry basis $", "mark drift, last $", "worst drift $", "at (SGT)",
                 "drift +1 min after last entry fill $", "+5 min $"], mk or [("-",) * 8]), ""]
    return L


def render_mm(R):
    L = [f"## Market maker: {Path(R['run_folder']).name}", ""] + render_live(R["liveness"])
    for E in R["engines"]:
        tr = E["trading"]
        L += [f"## Engine {E['engine']}", ""] + render_time(E["time"])
        L += ["### 3. Trading", "", f"Fills {tr['fills']}, volume ${num(tr['volume_usd'], 0)}, max inventory ${num(tr['max_inventory_usd'])}.", "",
              table(["role", "volume $", "fees $", "realised bps", "schedule bps", "ok"],
                    [(x["role"], num(x["usd"]), num(x["fee"], 4), num(x["realised_bps"], 3), x["schedule_bps"], "yes" if x["ok"] else "NO")
                     for x in tr["fees_vs_schedule"]] or [("-",) * 6]), "",
              f"Ops: {[(o['what'], o['side'], o['result'], o['n']) for o in tr['ops']]}. Vetoes (journaled): "
              f"{tr['vetoes'] or 'none'}. Guard reasons: {tr['guard_reasons'] or 'none'}. Unknown kinds: "
              f"{tr['unknown_kinds'] or 'none'}.", "",
              "### 4. P&L reconciliation (per process run)", "",
              table(["run", "start", "status rows", "fills", "reported pnl_net (last) $", "pnl resid max $", "realised resid", "fees resid", "volume resid", "fills resid"],
                    [(r["run"], fmt_t(r["start"]), r["n_status"], r["n_fills"], num(r["reported_pnl_last"], 3), f"{r['worst']['pnl']:.4f}",
                      f"{r['worst']['realized']:.4f}", f"{r['worst']['fees']:.5f}", f"{r['worst']['volume']:.3f}", int(r["worst"]["fills"]))
                     for r in E["runs"]] or [("-",) * 10]), "", "### 5. Costs", ""]
        c = E["costs"]
        if c:
            L.append(f"Net ${num(c['pnl_usd'], 2)} over {c['pnl_active_h']:.1f} active h; {num(c['net_bps_of_volume'], 2)} bps of volume; fee bps maker "
                     f"{num(c['fee_bps_maker_realised'], 3)} (schedule {c['fee_bps_maker_schedule']}), taker {num(c['fee_bps_taker_realised'], 3)} "
                     f"(schedule {c['fee_bps_taker_schedule']}). Mark-outs (USD-weighted bps, negative = adverse): "
                     + ", ".join(f"{h}s {num(v['usd_weighted_bps'], 2)} (coverage {num(v['coverage'], 2)})" for h, v in c["markout"].items()) + ".")
        L.append("")
    return L


def render(R):
    L = [f"# Soak reconciliation: {Path(R['run_folder']).name}", "",
         f"Generated {fmt_t(datetime.now(SGT).timestamp())} SGT by tools/soak_recon.py. Residual rule: flag above ${TOL_ABS} or "
         f"{TOL_REL:.0%} of gross.", "", "## Flags", ""]
    L += [f"- {f}" for f in R["flags"]] or ["- none"]
    L.append("")
    L += render_dn(R) if R["bot"] == "dn" else render_mm(R)
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------ main
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--run", required=True, help="journal folder (logs/dn-paper-xmr, logs/paper-mainnet-...)")
    ap.add_argument("--bot", choices=("mm", "dn"), default=None)
    ap.add_argument("--from", dest="since", default=None, help='SGT "YYYY-MM-DD HH:MM" (or epoch)')
    ap.add_argument("--to", dest="until", default=None)
    ap.add_argument("--out", default=None, help="directory for soak-recon-<folder>.md/.json")
    ap.add_argument("--alerts", default=None, help="alerts journal (default logs/alerts-<folder>.jsonl)")
    ap.add_argument("--config", default=None, help="pair config yaml (default: the `config` named in the start record)")
    ap.add_argument("--heartbeat-s", type=float, default=float(os.environ.get("ALERT_HEARTBEAT_EVERY_S", 60)))
    ap.add_argument("--naked-tol-usd", type=float, default=10.0)
    ap.add_argument("--engines", default=None, help="MM: comma list of engines (default all)")
    ap.add_argument("--fees", default=None, help="pair fee override, e.g. txflow:taker=5,hedge:taker=0")
    ap.add_argument("--tx-slip-bps", type=float, default=None)
    ap.add_argument("--hedge-slip-bps", type=float, default=None)
    a = ap.parse_args(argv)
    folder = Path(a.run)
    if not folder.is_dir():
        print(f"no such folder: {folder}", file=sys.stderr)
        return 2
    since, until = parse_time(a.since), parse_time(a.until)
    bot = a.bot or ("dn" if any(folder.glob("dn-*.jsonl")) else "mm")
    R = analyse_dn(folder, a, since, until) if bot == "dn" else analyse_mm(folder, a, since, until)
    md = render(R)
    if a.out:
        out = Path(a.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"soak-recon-{folder.name}.md").write_text(md, encoding="utf-8")
        (out / f"soak-recon-{folder.name}.json").write_text(json.dumps(R, indent=1, default=str), encoding="utf-8")
    else:
        sys.stdout.buffer.write(md.encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
