# LIT/USDC spot MM, 12-day paper run: final analysis (run ended 7 Nov 2026 23:15:49 SGT)

Paper only, no investment advice. Journals: `logs/paper-mainnet-litspot12dlat` (5 variants, one shared tape, 300 ms latency model, Premium fees 0.4 / 2.8 bps, excludes LPP and the LIT holding's price P&L).

## Verdict (rule applied as written)

**NOT-WORTH.** Rule (readiness audit 6 Nov, Next checks 1): promote only if the post-28-Oct block-bootstrap 95% lower bound on P&L/day is above $0 with the top counterparties excluded.

- Primary variant `w5_all_g1`, 28 Oct 13:59:35 SGT to run end, 202.3 active h: **+$12.10, +$1.44/day**.
- Lower bound with the top-1 and top-3 counterparties by fills excluded, lowest over 16 seed/resample combinations: **-$3.56/day** (edge-only re-scoring, the meaningful one) and -$41.69/day (hold-through re-scoring, dominated by inventory price noise). Deciding number = the lower of these, -$41.69; the edge-only -$3.56 is the number to quote.
- Excluding counterparties barely moves it: with nobody excluded the lowest lower bound is -$3.52/day. The rule fails on the base interval, not on concentration.
- `w5_all_g1` is the best of 5 variants on one tape (winner's curse). The other four are worse: w3 -$8.97/day, w5 -$6.24, w8_all_g1 -$0.88, w5_all_g1_vg +$1.06 (lower bound -2.59). No variant has a lower bound above 0, with or without exclusions.

## Method

Code: `research/lit-12d-final/lit_final.py` (streams the journals via `tools/mm_costs.py`; peak RAM small, only aggregates kept). Rule, segment, bootstrap and exclusion definitions are fixed in the file header before the finished run was inspected.

- **Active time**: status gaps over 120 s dropped (time and the P&L jump across). Active 241.0 h of 288.0 h wall (full run), 202.3 h of 249.3 h (post-28-Oct). Gaps: 39.69 h (3-5 Nov, no 4 Nov file), 4.46 h, 0.77 h, 0.74 h, plus 29 short ones. Same rule as `lbot/report.py` and the 6 Nov verifier.
- **P&L**: the bot's own `pnl_net` (marked to book mid, fees as journaled: realised maker 0.40 bps, taker 2.80 bps, matching the schedule exactly).
- **CI**: active time cut into 20-min blocks; moving-block bootstrap of 12 h (36 blocks); percentile 95%; seeds 1-8 at 2,000 and 10,000 resamples (16 CIs). Headline = seed 1, 10,000. The lowest lower bound over the sweep is used for the verdict. Seed spread for w5_all_g1 base: lower bounds -3.52 to -3.06, so no seed artifact flips the sign here.
- **Counterparty exclusion** (top 1 / top 3 by fill count in the segment; also top 3 by volume and a stress removing the 3 most profitable counterparties by edge). Two re-scorings, both reported:
  - *edge-only*: bot P&L minus the removed fills' net edge (usd x 5 s mark-out / 1e4 - fee; fills with no 5 s mark-out, about 11%, take the segment mean +2.80 bps). Keeps the bot's real inventory noise.
  - *hold-through*: bot P&L minus the value change of the removed fills alone (cash + pos x mark - fees). Literal counterfactual but it removes the price exposure of the inventory those fills built, so it is far noisier (top-3 by volume: -$403/day). Marks are backed out of the bot's own status P&L (`(pnl - cash + fees)/pos`, |pos| >= 2 LIT), falling back to the interpolated book mid. Reconstruction check: rebuilding total P&L from fills gives +12.1030 vs bot +12.1017, worst 120 s interval error $0.02.
- **Mark-outs**: journal `markout` events carry no fill id; matched to fills FIFO per (symbol, horizon) using due time = fill time + h (matches cleanly: 0.1 s median delay). Coverage post-28-Oct: 1 s 98%, 5 s 89%, 30 s 45%.
- **Regimes**: SGT days; hourly realised vol terciles from the ~70 s book mids (hours with at least 30 min active and 40 returns).

Full tables: `out/lit_final_tables.md`; all numbers `out/lit_final_all.json`; per-variant `out/lit_final_*.json`.

## Post-28-Oct, all variants (active 202.3 h)

| variant | fills | P&L $ | $/day | 95% CI (seed 1, 10k) | lowest lower (16 seeds) | top-1 excl (lowest lower) | top-3 excl | top-3 by volume excl |
|---|---|---|---|---|---|---|---|---|
| w3 | 18012 | -75.62 | -8.97 | -19.01 to +0.73 | -19.46 | -8.98 (-19.47) | -9.02 (-19.52) | -8.76 (-19.24) |
| w5 | 16179 | -52.61 | -6.24 | -11.10 to -2.33 | -11.20 | -6.25 (-11.21) | -6.26 (-11.21) | -7.50 (-12.62) |
| **w5_all_g1** | 9682 | +12.10 | +1.44 | -3.16 to +5.71 | -3.52 | +1.42 (-3.55) | +1.40 (-3.56) | +1.12 (-3.85) |
| w8_all_g1 | 2635 | -7.46 | -0.88 | -5.91 to +3.39 | -6.02 | -0.89 (-6.03) | -0.89 (-6.03) | -0.81 (-6.01) |
| w5_all_g1_vg | 9736 | +8.96 | +1.06 | -2.43 to +4.46 | -2.59 | +1.05 (-2.60) | +1.03 (-2.61) | +0.79 (-3.07) |

(edge-only re-scoring; hold-through table in `out/lit_final_tables.md`.)

## Full run next to the bot's `summary.md`

| variant | active h | P&L $ mine / summary.md | $/day mine / summary.md | 95% CI (lowest lower) |
|---|---|---|---|---|
| w3 | 241.0 | -82.94 / -83.65 | -8.26 / -8.33 | -17.05 to +0.88 (-17.42) |
| w5 | 241.0 | -35.34 / -33.89 | -3.52 / -3.37 | -9.52 to +2.16 (-9.70) |
| w5_all_g1 | 241.0 | +38.63 / +39.27 | +3.85 / +3.91 | -1.66 to +8.57 (-1.78) |
| w8_all_g1 | 241.0 | +3.08 / +2.95 | +0.31 / +0.29 | -4.40 to +4.12 (-4.54) |
| w5_all_g1_vg | 241.0 | +35.07 / +35.24 | +3.49 / +3.51 | -1.11 to +8.13 (-1.27) |

Mine differs from summary.md only by the P&L jump across sleep gaps (excluded here). The 6 Nov audit figure (+1.76/day post-28-Oct, 173.4 h) became +1.44/day on the finished run: the last 29 active hours added -$0.63. Even the full-run lower bound (-1.78) is below 0.

## Counterparties (w5_all_g1, post-28-Oct)

The top counterparty is 14.1% of fills in this segment (17.5% in the earlier cut) but 0.2% of volume: fills are mostly dust (median fill $0.78, mean $19.6), so fill share says little about dollars. Top 3 by fills (705773, 3169, 765836) are 30% of fills, 0.6% of volume, +$0.28 of the segment's +$12.10 net edge. Top 3 by volume (715223, 747093, 763257) are 15% of volume, edge +$2.68. All fills' net 5 s edge is +$9.23 of the +$12.10; the rest is inventory price P&L. No counterparty carries the result, and the edge itself is small and noisy.

## Regimes (w5_all_g1, post-28-Oct)

- By day: 8 of 10 SGT days positive (+$0.9 to +$5.9/day-equivalent), 2 negative (29 Oct -$3.67, 5 Nov -$1.49). 7 Nov (+$5.90) and 28 Oct (+$5.05, 10 h) are the best.
- Volatility terciles: low +$4.59/day (iid-hour CI +1.10 to +8.08), mid +$0.68 (-6.14 to +6.82), high +$2.70 (-9.03 to +14.87). The edge is positive in the calm third and indistinguishable from zero elsewhere.

## Costs, post-28-Oct (from `tools/mm_costs.py`)

| variant | maker / taker volume $ | mark-out 1 / 5 / 30 s bps | net $/fill | net bps of volume | max inv $ | worst day (SGT) |
|---|---|---|---|---|---|---|
| w5_all_g1 | 173,205 / 16,998 | +2.55 / +2.80 / +3.13 | +0.0012 | +0.64 | 201 | -3.55 (29 Oct) |
| w5 | 296,964 / 24,180 | +1.93 / +2.11 / +2.13 | -0.0033 | -1.64 | 201 | -17.45 |
| w3 | 276,770 / 29,163 | +1.30 / +1.45 / +1.63 | -0.0042 | -2.47 | 214 | -34.22 |

LIT holding: about 73 LIT needed as a starting holding (spot cannot go short). LIT moved 3.0233 (28 Oct) to 3.2245 (7 Nov), so the holding's price P&L since the split is about +$14.6, more than the strategy's own +$12.1. Reported apart, not in the numbers above.

## Per-venue cost table (`tools/mm_costs.py` on all three folders)

| venue (run) | fills / active h | pooled net bps of volume | `w5_all_g1` net bps/fill-vol, $/day, 95% CI (lowest lower) | mark-out 5 s bps |
|---|---|---|---|---|
| Lighter-RH perps (25 Oct, 11 variants) | 1,600 / 3.0 | -0.94 | 29 fills: -1.46, -$2.94/day, -13.8 to -0.1 (-13.9) | -0.34 pooled |
| TxFlow (25 Oct, 5 variants) | 66 / 2.5 | -0.56 | 3 fills: not evidence | -0.67 pooled |
| LIT/USDC spot (post-28-Oct) | 9,682 / 202.3 | +0.64 (w5_all_g1) | +0.64, +$1.44/day, -3.16 to +5.71 (-3.52) | +2.80 |

The RH and TxFlow runs are 2.5-3 h on a few dozen fills; the tool shrinks the bootstrap block to 40 min and flags rows with under 30 fills "not evidence". Do not read them as venue economics. TxFlow's 66 fills come from the older fill model the audit already doubted. RH journals no fee schedule (fee 0).

## Caveats and data oddities

- One shared tape, five variants: they are not independent. `w5_all_g1` was picked as the best of 5 after seeing the tape.
- 300 ms latency model, no queue-position haircut, no live order path. LPP and the LIT price P&L of the holding excluded.
- The 30 s mark-out is journaled for only 45% of fills (the bot drops mark-outs processed more than 5 s late). The sample is likely biased toward calm moments.
- Fill share is dominated by dust fills (median $0.78). Counterparty "top by fills" and "top by volume" are different people.
- There were 2 status marks more than 150 bps from the nearest book snapshot (fast spikes, e.g. about 3% in 30 s on 30 Oct); real, kept.
- Nov 7 23:15 stop lines: day_pnl and equity agree with `summary.md` (w5_all_g1 equity 539.27, P&L +39.27).
- The `summary.md` header says 241.03 active h; that matches. The 6 Nov verifier's 212.1 h was a mid-run reading.
- 5 Nov order-flow test was fooled by one bootstrap seed; here the 16-combination spread for w5_all_g1 is narrow, so the verdict does not depend on a seed.

## Commands

```
PY=C:/Users/JensonRadjawali/Downloads/lighter-bot/.venv/Scripts/python.exe   # CWD = this worktree
L=C:/Users/JensonRadjawali/Downloads/lighter-bot/logs
$PY research/lit-12d-final/lit_final.py --out research/lit-12d-final/out
$PY tools/mm_costs.py $L/paper-mainnet-litspot12dlat --out research/lit-12d-final/out
$PY tools/mm_costs.py $L/paper-mainnet-litspot12dlat --since 2026-10-28T13:59:35+08:00 --out research/lit-12d-final/out/post28
$PY tools/mm_costs.py $L/paper --out research/lit-12d-final/out
$PY tools/mm_costs.py $L/paper-txflow --out research/lit-12d-final/out
$PY -m pytest tests/test_mm_costs.py
```
