### Verdict

**NOT-WORTH**. Deciding number: lower bound -41.69 $/day (w5_all_g1, post-28-Oct, top counterparties excluded, lowest over 16 seed/resample combinations). Edge-only re-scoring: -3.56; hold-through re-scoring: -41.69; nobody excluded: -3.52. Detail: top1_by_fills/edge_only -3.55, top1_by_fills/hold_through -41.69, top3_by_fills/edge_only -3.56, top3_by_fills/hold_through -29.78.

### Post-28-Oct 13:59 SGT, all five variants (active time, 12 h block bootstrap)

P&L/day with the top counterparties excluded, edge-only re-scoring (bot P&L minus the removed fills' net 5 s edge); lowest lower bound over 16 seeds in brackets:

| variant | active h | fills | P&L $ | P&L $/day | 95% CI seed 1 / 10k | lowest lower over 16 seeds | top-1 excl | top-3 excl | top-3 by volume excl | stress: 3 most profitable excl |
|---|---|---|---|---|---|---|---|---|---|---|
| w3 | 202.3 | 18012 | -75.62 | -8.97 | -19.01 to +0.73 | -19.46 | -8.98 (-19.47) | -9.02 (-19.52) | -8.76 (-19.24) | -9.83 (-20.52) |
| w5 | 202.3 | 16179 | -52.61 | -6.24 | -11.10 to -2.33 | -11.20 | -6.25 (-11.21) | -6.26 (-11.21) | -7.50 (-12.62) | -7.69 (-12.75) |
| w5_all_g1 | 202.3 | 9682 | +12.10 | +1.44 | -3.16 to +5.71 | -3.52 | +1.42 (-3.55) | +1.40 (-3.56) | +1.12 (-3.85) | +0.47 (-4.68) |
| w8_all_g1 | 202.3 | 2635 | -7.46 | -0.88 | -5.91 to +3.39 | -6.02 | -0.89 (-6.03) | -0.89 (-6.03) | -0.81 (-6.01) | -1.22 (-6.33) |
| w5_all_g1_vg | 202.3 | 9736 | +8.96 | +1.06 | -2.43 to +4.46 | -2.59 | +1.05 (-2.60) | +1.03 (-2.61) | +0.79 (-3.07) | +0.16 (-3.88) |

Same, hold-through re-scoring (the value change of the removed fills alone is subtracted, so their inventory price exposure leaves too; much noisier):

| variant | top-1 excl | top-3 excl | top-3 by volume excl | stress: 3 most profitable excl |
|---|---|---|---|---|
| w3 | -17.09 (-96.79) | -18.63 (-76.48) | -71.12 (-749.86) | -51.66 (-549.63) |
| w5 | -12.33 (-55.11) | -10.72 (-47.80) | -317.66 (-2043.91) | -139.52 (-948.67) |
| w5_all_g1 | -3.75 (-41.69) | -2.18 (-29.78) | -403.21 (-2317.44) | -75.50 (-559.98) |
| w8_all_g1 | -1.70 (-11.12) | -1.42 (-10.10) | -114.61 (-628.83) | -63.08 (-308.89) |
| w5_all_g1_vg | -3.42 (-38.86) | -2.41 (-28.26) | -372.82 (-2300.50) | -68.14 (-550.26) |

### Full run (26 Oct 15:35 SGT - 7 Nov 23:15 SGT), active time, next to the bot's own summary.md

| variant | active h (wall h) | fills | P&L $ (mine, active intervals) | P&L $ (summary.md) | P&L $/day mine | $/day summary.md | 95% CI seed 1 / 10k | lowest lower | mark-out 5 s bps | net bps of volume |
|---|---|---|---|---|---|---|---|---|---|---|
| w3 | 241.0 (288.0) | 24959 | -82.94 | -83.65 | -8.26 | -8.33 | -17.05 to +0.88 | -17.42 | +1.31 | -1.33 |
| w5 | 241.0 (288.0) | 20693 | -35.34 | -33.89 | -3.52 | -3.37 | -9.52 to +2.16 | -9.70 | +2.04 | -0.65 |
| w5_all_g1 | 241.0 (288.0) | 12639 | +38.63 | +39.27 | +3.85 | +3.91 | -1.66 to +8.57 | -1.78 | +2.79 | +1.17 |
| w8_all_g1 | 241.0 (288.0) | 3395 | +3.08 | +2.95 | +0.31 | +0.29 | -4.40 to +4.12 | -4.54 | +2.77 | +0.27 |
| w5_all_g1_vg | 241.0 (288.0) | 12698 | +35.07 | +35.24 | +3.49 | +3.51 | -1.11 to +8.13 | -1.27 | +2.76 | +1.07 |

### Counterparties, w5_all_g1, post-28-Oct (share of 9682 fills; 9476 have a counterparty id)

| counterparty | fills | share of fills | volume $ | share of volume | edge-only $ (net 5 s edge after fee) | share of segment P&L | hold-through $ | share |
|---|---|---|---|---|---|---|---|---|
| 705773 | 1369 | 14.1% | 396 | 0.2% | +0.11 | 1% | +43.73 | 361% |
| 3169 | 929 | 9.6% | 28 | 0.0% | +0.01 | 0% | -1.96 | -16% |
| 765836 | 616 | 6.4% | 748 | 0.4% | +0.16 | 1% | -11.30 | -93% |
| 765086 | 566 | 5.8% | 436 | 0.2% | +0.13 | 1% | -51.05 | -422% |
| 646039 | 557 | 5.8% | 68 | 0.0% | +0.03 | 0% | -6.86 | -57% |
| 760275 | 494 | 5.1% | 4,535 | 2.4% | +1.38 | 11% | -135.99 | -1124% |
| 127314 | 325 | 3.4% | 50 | 0.0% | +0.01 | 0% | -8.00 | -66% |
| 2373 | 278 | 2.9% | 695 | 0.4% | +0.24 | 2% | -18.83 | -156% |
| 3703 | 276 | 2.9% | 2,142 | 1.1% | +0.67 | 6% | -82.74 | -684% |
| 730789 | 269 | 2.8% | 31 | 0.0% | +0.01 | 0% | -1.26 | -10% |
| 162 | 207 | 2.1% | 30 | 0.0% | +0.01 | 0% | +1.40 | 12% |
| 758791 | 190 | 2.0% | 160 | 0.1% | +0.05 | 0% | +7.27 | 60% |
| 763257 | 158 | 1.6% | 8,721 | 4.6% | -1.95 | -16% | +919.23 | 7596% |
| 715223 | 134 | 1.4% | 10,744 | 5.6% | +2.57 | 21% | +1,717.85 | 14195% |
| 747093 | 109 | 1.1% | 8,784 | 4.6% | +2.06 | 17% | +773.71 | 6393% |
| 8117 | 92 | 1.0% | 7,664 | 4.0% | +2.93 | 24% | -996.65 | -8236% |
| 765781 | 85 | 0.9% | 6,596 | 3.5% | +2.65 | 22% | -72.74 | -601% |

All fills' net 5 s edge in the segment: +9.23 $ against bot P&L +12.10 $ (the difference is inventory price P&L). Fills without a 5 s mark-out use +2.80 bps. Top-1 id [705773], top-3 [705773, 3169, 765836], top-3 by volume [715223, 747093, 763257]. Reconstruction check (rebuilt vs bot P&L, post-split): +12.10 vs +12.10, worst interval error 0.020 $; marks backed out of status: 18731, fallback to book mid (|pos| < 2 LIT): 1026.

### Regimes, w5_all_g1, post-28-Oct

By SGT day (active hours in the day):

| day | active h | P&L $ | $/day-equivalent |
|---|---|---|---|
| 2026-10-28 | 10.0 | +2.10 | +5.05 |
| 2026-10-29 | 23.2 | -3.55 | -3.67 |
| 2026-10-30 | 19.5 | +0.73 | +0.91 |
| 2026-10-31 | 24.0 | +3.04 | +3.04 |
| 2026-11-01 | 24.0 | +1.77 | +1.77 |
| 2026-11-02 | 24.0 | +0.88 | +0.88 |
| 2026-11-03 | 20.8 | +1.43 | +1.64 |
| 2026-11-05 | 11.4 | -0.71 | -1.49 |
| 2026-11-06 | 22.9 | +0.87 | +0.91 |
| 2026-11-07 | 22.5 | +5.54 | +5.90 |

By hourly realised-vol tercile of the LIT mid (hours with at least 30 min active; 95% CI is an iid bootstrap over hours):

| tercile | hours | active h | vol bps/h range | P&L $ | $/day-equivalent | 95% CI |
|---|---|---|---|---|---|---|
| low | 65 | 65.0 | 50.9-104.3 | +12.41 | +4.59 | +1.10 to +8.08 |
| mid | 65 | 64.9 | 104.9-157.3 | +1.84 | +0.68 | -6.14 to +6.82 |
| high | 66 | 65.6 | 161.0-677.0 | +7.38 | +2.70 | -9.03 to +14.87 |

### Costs and holding, post-28-Oct

| variant | maker / taker volume $ | fee bps maker / taker (schedule 0.4 / 2.8) | mark-out 1 / 5 / 30 s bps | mark-out coverage 1 / 5 / 30 s | net $/fill | net bps of volume | max inv $ | worst day (SGT) | LIT holding needed | LIT price start / split / end | holding price P&L post-split $ |
|---|---|---|---|---|---|---|---|---|---|---|---|
| w3 | 276,770 / 29,163 | 0.40 / 2.80 | +1.30 / +1.45 / +1.63 | 98% / 89% / 41% | -0.0042 | -2.47 | 214 | -34.22 (2026-10-29) | 70.6 LIT | 3.1193 / 3.0233 / 3.2245 | +14.20 |
| w5 | 296,964 / 24,180 | 0.40 / 2.80 | +1.93 / +2.11 / +2.13 | 98% / 89% / 42% | -0.0033 | -1.64 | 201 | -17.45 (2026-10-29) | 72.8 LIT | 3.1193 / 3.0233 / 3.2245 | +14.66 |
| w5_all_g1 | 173,205 / 16,998 | 0.40 / 2.80 | +2.55 / +2.80 / +3.13 | 98% / 89% / 45% | +0.0012 | +0.64 | 201 | -3.55 (2026-10-29) | 72.6 LIT | 3.1193 / 3.0233 / 3.2245 | +14.62 |
| w8_all_g1 | 62,739 / 6,820 | 0.40 / 2.80 | +2.64 / +2.81 / +2.87 | 97% / 90% / 46% | -0.0028 | -1.07 | 201 | -11.82 (2026-11-05) | 68.1 LIT | 3.1193 / 3.0233 / 3.2245 | +13.71 |
| w5_all_g1_vg | 172,993 / 15,020 | 0.40 / 2.80 | +2.54 / +2.76 / +2.93 | 98% / 90% / 45% | +0.0009 | +0.48 | 201 | -6.76 (2026-10-30) | 72.8 LIT | 3.1193 / 3.0233 / 3.2245 | +14.65 |
