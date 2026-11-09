"""tools/soak_recon.py on small synthetic journals (pair bot and market maker) with known answers, including
deliberately broken ones whose residual must be flagged."""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import soak_recon as sr  # noqa: E402

SGT = timezone(timedelta(hours=8))
T0 = 1_800_000_000.0                         # arbitrary; the epoch of the ledger is T0 - 3600


def _w(path, rows):
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _log_line(t, tx, hl, basis, eq_tx, eq_hl, day=0.0):
    ts = datetime.fromtimestamp(t, SGT).strftime("%Y-%m-%d %H:%M:%S") + f",{int(round((t % 1) * 1000)):03d}"
    return (f"{ts} INFO lbot.dn: dn-paper dydx+lighter | XMR tx {tx:+.4f} hl {hl:+.4f} naked $0 tgt S$1000 carry "
            f"-0.00627%/h basis {basis:+.1f} liq 65.7/70.2% T 6.5% | eq tx {eq_tx:.2f} hl {eq_hl:.2f} day {day:+.2f} "
            f"lev tx 1.3/1.5x hl 1.3/1.5x req 0/60 | epoch pnl $+0.00")


def make_pair(tmp, basis=-50.0, ledger_fee=0.30, eq_tx_extra=0.0, ledger_legging=None, extra_events=(), gap_s=0,
              alerts=False):
    """One entry: dYdX sells 1 XMR at 600 (taker fee 5 bps = 0.30), Lighter buys at 600.6 (fee 0). Marks: hedge 601,
    primary at the logged basis. Log lines every 30 s, one ledger record at the same instant as a log line."""
    logs = tmp / "logs"
    folder = logs / "dn-test"
    folder.mkdir(parents=True)
    cap = 767.0
    mhl = 601.0
    mtx = mhl * (1 + basis / 1e4)
    rows, log = [], []
    rows.append({"t": T0, "kind": "start", "mode": "paper", "markets": ["XMR"], "capital_txflow": cap, "capital_hedge": cap,
                 "config": "config.none.yaml"})
    t_fill = T0 + 20
    rows += [
        {"t": t_fill - 1, "kind": "order", "leg": "txflow", "op": "Place", "sym": "XMR", "tag": "entry", "side": "sell",
         "px": round(600.0 / 1.001 * 0.996, 2), "sz": 1.0, "cid": 11, "ok": True},
        {"t": t_fill, "kind": "fill", "leg": "txflow", "sym": "XMR", "side": "sell", "px": 600.0, "sz": 1.0, "fee": 0.30,
         "maker": False, "cid": 11, "pos": -1.0},
        {"t": t_fill, "kind": "order", "leg": "hedge", "op": "Place", "sym": "XMR", "tag": "hedge", "side": "buy",
         "px": round(600.6 * 1.001, 3), "sz": 1.0, "cid": 12, "ok": True},
        {"t": t_fill + 0.5, "kind": "fill", "leg": "hedge", "sym": "XMR", "side": "buy", "px": 600.6, "sz": 1.0, "fee": 0.0,
         "maker": False, "cid": 12, "pos": 1.0},
        {"t": t_fill + 1, "kind": "veto", "leg": "txflow", "reason": "guard:spread-blowout"},
        {"t": t_fill + 2, "kind": "venue_down", "leg": "txflow"},
        {"t": t_fill + 4, "kind": "venue_up", "leg": "txflow", "down_s": 2.0},
    ]
    t = T0
    for i in range(0, 13):                       # log rows at T0 + 30 i (plus an optional gap after row 6)
        tt = T0 + 30 * i + (gap_s if i > 6 else 0)
        flat = tt < t_fill
        eq_tx = cap if flat else cap - 0.30 - (mtx - 600.0) + eq_tx_extra
        eq_hl = cap if flat else cap + (mhl - 600.6)
        log.append(_log_line(tt, 0 if flat else -1.0, 0 if flat else 1.0, basis, eq_tx, eq_hl))
    # ledger at the same instant as log row 8 (T0 + 240 [+ gap])
    tl = T0 + 240 + gap_s
    eq_sum = (cap - 0.30 - (mtx - 600.0) + eq_tx_extra) + (cap + (mhl - 600.6))
    fair = 600.0 / (1 + basis / 1e4)
    legging = (600.6 - fair) if ledger_legging is None else ledger_legging
    rows.append({"t": tl, "kind": "ledger", "epoch": T0 - 3600, "tx_volume": 600.0, "tx_fees": ledger_fee, "tx_fills": 1,
                 "hl_volume": 600.6, "hl_fees": 0.0, "hl_fills": 1, "funding_tx": 0.0, "funding_hl": 0.0,
                 "legging_cost": legging, "start_equity": 2 * cap, "pnl_usd": round(eq_sum - 2 * cap, 4)})
    rows += list(extra_events)
    rows.sort(key=lambda r: r["t"])
    day = datetime.fromtimestamp(T0, timezone.utc).strftime("%Y%m%d")
    _w(folder / f"dn-{day}.jsonl", rows)
    (logs / "bot-dn-test.log").write_text("\n".join(log) + "\n", encoding="utf-8")
    if alerts:
        _w(logs / "alerts-dn-test.jsonl",
           [{"ts": T0 + 60 * k, "t": "iso", "kind": "heartbeat", "ok": True} for k in range(0, 5)] +
           [{"ts": T0 + 600, "t": "iso", "kind": "heartbeat", "ok": True},
            {"ts": T0 + 100, "t": "iso", "kind": "alert", "level": "warn", "key": "venue-down", "text": "x"}])
    return folder


def run(folder, *extra):
    args = sr.argparse.Namespace(config=None, fees=None, alerts=None, heartbeat_s=60.0, naked_tol_usd=10.0,
                                 tx_slip_bps=None, hedge_slip_bps=None, engines=None)
    for k, v in zip(extra[::2], extra[1::2]):
        setattr(args, k, v)
    return sr.analyse_dn(folder, args, None, None)


def test_clean_pair_has_no_residual_flags(tmp_path):
    R = run(make_pair(tmp_path))
    assert [f for f in R["flags"] if f.startswith("RESIDUAL")] == []
    r = R["runs"][0]
    assert r["worst_residual_usd"] < 0.05
    assert r["cash_mark_tie"]["n"] >= 8
    assert r["equity_tie"]["n"] == 1 and r["equity_tie"]["max_resid"] < 0.01
    # trading: one fill per venue, taker fee exactly the schedule, one veto
    tr = R["trading"]
    assert tr["fills"]["txflow/sell/taker"]["n"] == 1 and tr["fills"]["hedge/buy/taker"]["n"] == 1
    assert all(x["ok"] for x in tr["fees_vs_schedule"])
    assert tr["vetoes"] == [{"leg": "txflow", "reason": "guard:spread-blowout", "n": 1}]
    # the primary leg is 1.0 XMR short, the hedge long: no naked inventory once the hedge landed
    assert abs(tr["max_inventory_usd"]["txflow"] - 600.0) < 1e-6
    assert R["liveness"]["venue_down"] == {"txflow": 1} and R["liveness"]["venue_up"] == {"txflow": 1}


def test_costs_venue_gap_and_ledger_legging_agree_when_basis_is_zero(tmp_path):
    R = run(make_pair(tmp_path, basis=0.0))
    c = R["runs"][0]["costs"]
    assert abs(c["venue_gap_usd"] - 0.6) < 1e-9                      # bought 0.6 dearer on the hedge leg
    assert abs(c["legging_booked_usd"] - 0.6) < 1e-6
    assert abs(c["legging_replay_b0_usd"] - 0.6) < 1e-6
    assert abs(c["legging_replay_ema_usd"] - 0.6) < 1e-6
    assert abs(c["per_1000"]["executed_fees_plus_venue_gap"] - (0.30 + 0.6) / 600.0 * 1000) < 1e-6
    assert not [f for f in R["flags"] if f.startswith("COST")]


def test_negative_legging_from_a_basis_ema_is_flagged_and_replayed(tmp_path):
    """The XMR oddity in miniature: the EMA sits at -115 bps, so the ledger credits ~$6 of 'legging gain' on a
    hedge that actually paid 0.6 over the primary fill. The replay at the rebuilt EMA reproduces the ledger."""
    R = run(make_pair(tmp_path, basis=-115.0))
    c = R["runs"][0]["costs"]
    assert c["legging_booked_usd"] < -5.0
    assert abs(c["legging_replay_ema_usd"] - c["legging_booked_usd"]) < 0.05
    assert abs(c["legging_replay_b0_usd"] - 0.6) < 1e-6
    assert any(f.startswith("COST run 1") for f in R["flags"])
    assert c["ema_basis_mean_at_hedges_bps"] < -100


def test_broken_equity_is_flagged_by_the_cash_mark_tie(tmp_path):
    R = run(make_pair(tmp_path, eq_tx_extra=0.40))                   # the bot's eq tx is $0.40 off its own fills
    r = R["runs"][0]
    assert r["cash_mark_tie"]["max_resid"] > 0.3
    assert any("cash/mark tie" in f for f in R["flags"])
    assert r["worst_residual_usd"] > 0.3


def test_broken_ledger_fee_is_flagged(tmp_path):
    R = run(make_pair(tmp_path, ledger_fee=0.10))                    # ledger booked less fee than the fills carry
    assert any("tx_fees" in f and f.startswith("RESIDUAL") for f in R["flags"])
    ep = R["runs"][0]["epochs"][0]
    assert abs(ep["tx_fees"]["resid"] - (-0.20)) < 1e-9


def test_unknown_kinds_gaps_stalls_and_alerts_are_handled(tmp_path):
    extra = [{"t": T0 + 31, "kind": "stall", "what": "loop", "s": 99},
             {"t": T0 + 32, "kind": "kill_file", "path": "STOP"},
             {"t": T0 + 33, "kind": "brand_new_kind", "x": 1}]
    folder = make_pair(tmp_path, extra_events=extra, gap_s=400, alerts=True)
    with open(next(folder.glob("dn-*.jsonl")), "a", encoding="utf-8") as fh:
        fh.write("not json\n")
    R = run(folder)
    assert R["trading"]["bad_lines"] == 1
    assert R["trading"]["unknown_kinds"] == {"brand_new_kind": 1}      # stall / kill_file are recognised, counted apart
    assert R["time"]["n_stall_events"] == 1
    assert R["liveness"]["stop_flatten_journal"] == {"kill_file": 1}
    assert R["time"]["n_gaps"] == 1 and abs(R["time"]["gaps"][0]["len_s"] - 430.0) < 1.0
    a = R["liveness"]["alerts"]
    assert a["found"] and a["heartbeats"] == 6 and a["gaps_over_3_periods"] == 1 and a["longest_gap_s"] == 360
    assert a["alerts"] == [{"level": "warn", "key": "venue-down", "n": 1}]
    assert any("stall" in f for f in R["flags"]) and any("unknown journal kinds" in f for f in R["flags"])
    md = sr.render(R)
    assert "## Flags" in md and "Heartbeats" in md


def test_window_filters_by_sgt_time(tmp_path):
    folder = make_pair(tmp_path)
    since = T0 + 100
    R = run(folder)
    assert R["trading"]["fills"]
    args = sr.argparse.Namespace(config=None, fees=None, alerts=None, heartbeat_s=60.0, naked_tol_usd=10.0,
                                 tx_slip_bps=None, hedge_slip_bps=None, engines=None)
    R2 = sr.analyse_dn(folder, args, since, None)                   # after the fills: no fills, no starts
    assert R2["trading"]["fills"] == {} and R2["runs"] == []
    assert sr.parse_time("2026-11-09 18:00") == datetime(2026, 11, 9, 18, 0, tzinfo=SGT).timestamp()


# ------------------------------------------------------------------ market maker
def make_mm(tmp_path, pnl_off=0.0, extra=()):
    folder = tmp_path / "logs" / "paper-test"
    folder.mkdir(parents=True)
    rows = [{"t": T0, "kind": "start", "engine": "e", "markets": ["X"], "maker_fee_bps": 0.4, "taker_fee_bps": 2.8}]
    # buy 2 @ 100 (maker), sell 1 @ 101 (taker): realised +1.0 (avg cost 100), fees below; mark 102 -> unrealised +2
    f1 = {"t": T0 + 10, "kind": "fill", "sym": "X", "side": "buy", "px": 100.0, "size": 2.0, "usd": 200.0,
          "fee": 200.0 * 0.4e-4, "maker": True, "pos": 2.0}
    f2 = {"t": T0 + 20, "kind": "fill", "sym": "X", "side": "sell", "px": 101.0, "size": 1.0, "usd": 101.0,
          "fee": 101.0 * 2.8e-4, "maker": False, "pos": 1.0}
    fees = f1["fee"] + f2["fee"]
    rows += [f1, f2]
    for i in range(1, 8):
        t = T0 + 30 * i
        n = 0 if t < T0 + 10 else (1 if t < T0 + 20 else 2)
        real = 1.0 if n == 2 else 0.0
        fe = f1["fee"] if n == 1 else (fees if n == 2 else 0.0)
        pos = 0.0 if n == 0 else (2.0 if n == 1 else 1.0)
        avg = 100.0
        mark = 102.0
        unreal = pos * (mark - avg)
        vol = 0.0 if n == 0 else (200.0 if n == 1 else 301.0)
        rows.append({"t": t, "kind": "status", "engine": "e", "equity": 500.0, "inv_usd": {"X": pos * mark},
                     "fills": n, "volume_usd": vol, "realized": real, "fees": fe,
                     "pnl_net": real - fe + unreal + (pnl_off if i >= 4 else 0.0)})
    rows += list(extra)
    rows.sort(key=lambda r: r["t"])
    day = datetime.fromtimestamp(T0, timezone.utc).strftime("%Y%m%d")
    _w(folder / f"e-{day}.jsonl", rows)
    return folder


def run_mm(folder):
    args = sr.argparse.Namespace(config=None, fees=None, alerts=None, heartbeat_s=60.0, naked_tol_usd=10.0,
                                 tx_slip_bps=None, hedge_slip_bps=None, engines=None)
    return sr.analyse_mm(folder, args, None, None)


def test_mm_clean_run_reconciles(tmp_path):
    R = run_mm(make_mm(tmp_path))
    assert [f for f in R["flags"] if f.startswith("RESIDUAL")] == []
    r = R["engines"][0]["runs"][0]
    assert r["n_fills"] == 2 and r["worst"]["pnl"] < 1e-6 and r["worst"]["volume"] < 1e-6
    assert all(x["ok"] for x in R["engines"][0]["trading"]["fees_vs_schedule"])
    assert "Engine e" in sr.render(R)


def test_mm_broken_pnl_is_flagged_and_unknown_kind_counted(tmp_path):
    R = run_mm(make_mm(tmp_path, pnl_off=1.5, extra=[{"t": T0 + 5, "kind": "stall", "s": 3},
                                                      {"t": T0 + 6, "kind": "mystery"}]))
    assert any(f.startswith("RESIDUAL e run 1: pnl_net") for f in R["flags"])
    assert R["engines"][0]["runs"][0]["worst"]["pnl"] > 1.4
    assert R["engines"][0]["time"]["n_stall_events"] == 1
    assert R["engines"][0]["trading"]["unknown_kinds"] == {"mystery": 1}


def test_cli_writes_markdown_and_json(tmp_path, capsys):
    folder = make_pair(tmp_path)
    out = tmp_path / "out"
    assert sr.main(["--run", str(folder), "--out", str(out)]) == 0
    assert (out / "soak-recon-dn-test.md").read_text(encoding="utf-8").startswith("# Soak reconciliation")
    j = json.loads((out / "soak-recon-dn-test.json").read_text(encoding="utf-8"))
    assert j["bot"] == "dn" and j["runs"][0]["fills"] == 2
    mmf = make_mm(tmp_path / "m")
    assert sr.main(["--run", str(mmf), "--bot", "mm"]) == 0
    assert "Engine e" in capsys.readouterr().out
