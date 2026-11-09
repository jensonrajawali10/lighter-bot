"""tools/mm_costs.py on a synthetic journal with known answers."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import mm_costs as mc  # noqa: E402

T0 = 1_800_000_000.0


def _w(path, rows):
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def make(tmp_path, hours=3.0, gap_at=None, gap_s=0):
    """Status every 30 s, pnl rising 0.01 per status (= $28.8/day). Buys at 100 (maker) and one taker sell.
    A sleep gap of gap_s seconds can be inserted after `gap_at` seconds."""
    rows = [{"t": T0, "kind": "start", "engine": "e", "markets": ["X"], "maker_fee_bps": 0.4, "taker_fee_bps": 2.8}]
    t, pnl, n = T0, 0.0, 0
    end = T0 + hours * 3600
    while t < end:
        t += 30
        if gap_at is not None and abs(t - (T0 + gap_at)) < 1:
            t += gap_s
            pnl += 5.0                           # a jump across the gap that must NOT count
        pnl += 0.01
        n += 1
        rows.append({"t": t, "kind": "status", "engine": "e", "pnl_net": pnl, "inv_usd": {"X": -20.0 if n % 2 else 35.0}})
    # two fills with mark-outs: buy maker $100 fee 0.4 bps, sell taker $50 fee 2.8 bps
    rows.append({"t": T0 + 100.0, "kind": "fill", "sym": "X", "side": "buy", "px": 100.0, "size": 1.0, "usd": 100.0,
                 "fee": 100.0 * 0.4e-4, "maker": True, "cp": 7, "pos": 1.0})
    rows.append({"t": T0 + 100.2, "kind": "fill", "sym": "X", "side": "sell", "px": 100.0, "size": 0.5, "usd": 50.0,
                 "fee": 50.0 * 2.8e-4, "maker": False, "cp": 8, "pos": 0.5})
    rows.append({"t": T0 + 101.1, "kind": "markout", "sym": "X", "h": 1, "bps": -2.0})      # buy, due 101.0
    rows.append({"t": T0 + 101.3, "kind": "markout", "sym": "X", "h": 1, "bps": +4.0})      # sell, due 101.2
    rows.append({"t": T0 + 105.1, "kind": "markout", "sym": "X", "h": 5, "bps": -1.0})      # buy
    # the sell's 5 s mark-out was skipped by the bot (late), 30 s mark-outs absent
    rows.append({"t": T0 + 140.0, "kind": "op", "what": "place"})
    rows.append({"t": T0 + 141.0, "kind": "lpp_snap", "sym": "X", "bids": [[99.0, 1.0]], "asks": [[101.0, 1.0]], "ours": []})
    rows.sort(key=lambda r: r["t"])
    _w(tmp_path / "e-20270101.jsonl", rows)
    return tmp_path


def test_load_and_active_time(tmp_path):
    j = mc.load_journal(make(tmp_path), "e")
    assert len(j.fills) == 2 and len(j.markouts) == 3
    assert j.mids["X"] == [(T0 + 141.0, 100.0)]
    a = mc.analyse(j, seeds=2, resamples=(200,))
    assert abs(a["active_h"] - 3.0) < 0.01 and abs(a["wall_h"] - 3.0) < 0.01
    assert a["fills"] == 2 and a["maker_fills"] == 1 and a["taker_fills"] == 1
    assert a["volume_usd"] == 150.0 and a["maker_volume_usd"] == 100.0 and a["taker_volume_usd"] == 50.0
    assert abs(a["fee_bps_maker_realised"] - 0.4) < 1e-9
    assert a["fee_bps_maker_schedule"] == 0.4 and a["fee_bps_taker_schedule"] == 2.8


def test_pnl_per_day_and_ci_collapse(tmp_path):
    j = mc.load_journal(make(tmp_path, hours=60.0), "e")
    a = mc.analyse(j, seeds=3, resamples=(300,))
    # 0.01 per 30 s = 28.8 $/day, constant -> every block identical -> the CI collapses on the mean
    assert abs(a["pnl_per_day"] - 28.8) < 0.05
    c = a["ci"]
    assert c["n_blocks"] > 100 and not c["shrunk"] and abs(c["L_hours"] - 12.0) < 1e-9
    assert abs(c["headline"]["lo"] - 28.8) < 0.1 and abs(c["lo_min"] - 28.8) < 0.1
    assert abs(a["net_usd_per_fill"] - a["pnl_usd"] / 2) < 1e-9


def test_sleep_gap_not_counted(tmp_path):
    j = mc.load_journal(make(tmp_path, hours=7.0, gap_at=7200, gap_s=3 * 3600), "e")
    a = mc.analyse(j, seeds=2, resamples=(200,))
    assert a["n_gaps"] == 1 and abs(a["gaps_over_10min_h"][0] - 3.0) < 0.02
    assert 3.9 < a["active_h"] < 4.1 and a["wall_h"] > 6.9
    assert abs(a["pnl_per_day"] - 28.8) < 0.1          # the +5 jump across the gap is excluded


def test_markouts_matched_and_signed(tmp_path):
    j = mc.load_journal(make(tmp_path), "e")
    a = mc.analyse(j, seeds=2, resamples=(200,))
    m1, m5, m30 = (a["markout"][h] for h in ("1", "5", "30"))
    assert m1["n"] == 2 and abs(m1["mean_bps"] - 1.0) < 1e-9
    assert abs(m1["usd_weighted_bps"] - (100 * -2 + 50 * 4) / 150) < 1e-9     # matched to the right fills
    assert m1["maker_mean_bps"] == -2.0 and m1["taker_mean_bps"] == 4.0
    assert m5["n"] == 1 and m5["usd_weighted_bps"] == -1.0 and abs(m5["coverage"] - 0.5) < 1e-9
    assert m30["n"] == 0 and m30["mean_bps"] is None


def test_markout_skipped_fill_does_not_shift_matching(tmp_path):
    # two fills 20 s apart; the bot dropped the first one's 1 s mark-out, so the only mark-out is the second's
    j = mc.Journal("e", tmp_path)
    j.fills = [(T0, "X", 1, 100.0, 1.0, 100.0, 0.0, True, 1, 1.0), (T0 + 20, "X", -1, 100.0, 1.0, 100.0, 0.0, True, 2, 0.0)]
    j.markouts = [(T0 + 21.1, "X", 1, 9.0)]
    got = mc.match_markouts(j, 1)
    assert len(got) == 1 and got[0][0][2] == -1 and got[0][1] == 9.0            # the sell, not the first buy


def test_inventory_worst_day_and_since(tmp_path):
    j = mc.load_journal(make(tmp_path, hours=30.0), "e")
    a = mc.analyse(j, seeds=2, resamples=(200,))
    assert a["max_inventory_gross_usd"] == 35.0
    assert a["worst_day"]["pnl_usd"] <= max(v["pnl_usd"] for v in a["days_sgt"].values())
    b = mc.analyse(j, since=T0 + 10 * 3600, seeds=2, resamples=(200,))
    assert abs(b["active_h"] - 20.0) < 0.02 and b["fills"] == 0


def test_short_run_shrinks_blocks(tmp_path):
    j = mc.load_journal(make(tmp_path, hours=3.0), "e")
    c = mc.analyse(j, seeds=2, resamples=(200,))["ci"]
    assert c["shrunk"] and c["L_hours"] < 12


def test_mbb_ci_brackets_known_mean():
    rnd = __import__("random").Random(0)
    rates = [rnd.gauss(5.0, 10.0) for _ in range(600)]
    ci = mc.mbb_ci(rates, 12.0, 2000, 1)
    assert ci["lo"] < 5.0 < ci["hi"] + 1.5 and ci["hi"] - ci["lo"] > 0
    s = mc.ci_sweep(rates, 12.0, 4, (500, 1000))
    assert s["lo_min"] <= s["headline"]["lo"] + 1e-9 or s["n_ci"] == 8
    assert s["lo_min"] <= s["lo_max"]
