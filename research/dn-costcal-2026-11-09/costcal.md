| Group | Runs | Clusters (n) | Primary volume | One-way bps (95% CI) | primary fee | hedge fee | legging | hedge delay med / max s | tx maker share |
|---|---|---|---|---|---|---|---|---|---|
| dydx+lighter/taker | 2 | 10 | $7,479 | -2.96 [-43.72, 32.35] | 5.00 | 0.00 | -7.96 | 0.5 / 0.6 | 0% |
| txflow+lighter-hl/maker_first | 1 | 0 | $0 | - [-] | - | - | - | - | - |
| txflow+lighter-rh/maker_first | 9 | 150 | $16,526 | 5.12 [4.00, 6.29] | 1.61 | 0.00 | 3.51 | 10.2 / 16.3 | 99% |
| txflow+lighter-rh/taker | 1 | 14 | $2,514 | 5.12 [4.11, 6.67] | 1.50 | 0.00 | 3.62 | 0.5 / 0.5 | 100% |

Pooled over hedge modes (the cost floor in lbot/strategies/dn_config.COST_FLOOR_BPS is its lower bound):

| Family | Runs | Clusters (n) | Primary volume | One-way bps (95% CI) |
|---|---|---|---|---|
| dydx+lighter | 2 | 10 | $7,479 | -2.96 [-42.76, 32.08] |
| txflow+lighter-rh | 10 | 164 | $19,040 | 5.12 [4.13, 6.12] |

Planner one-way cost with the code defaults: 2.65 bps.

| Run | Group | Clusters | One-way bps | Span h | Segments |
|---|---|---|---|---|---|
| dn-paper-dn-smoke2 | txflow+lighter-hl/maker_first | 0 | - | 0.1 | 1 |
| dn-paper-lit-2x-vgoff | txflow+lighter-rh/maker_first | 16 | 4.79 | 72.8 | 2 |
| dn-paper-lit-3x-vgoff | txflow+lighter-rh/maker_first | 19 | 3.81 | 72.9 | 2 |
| dn-paper-lit-3x-vgon | txflow+lighter-rh/maker_first | 22 | 3.74 | 72.9 | 2 |
| dn-paper-lit-5x-vgoff | txflow+lighter-rh/maker_first | 24 | 4.67 | 72.0 | 1 |
| dn-paper-lit-5x-vgon | txflow+lighter-rh/maker_first | 22 | 4.77 | 72.0 | 1 |
| dn-paper-rh-10x | txflow+lighter-rh/maker_first | 12 | 5.04 | 72.0 | 1 |
| dn-paper-rh-10x-floor | txflow+lighter-rh/maker_first | 11 | 8.20 | 72.0 | 1 |
| dn-paper-rh-10x-taker | txflow+lighter-rh/taker | 14 | 5.12 | 72.9 | 2 |
| dn-paper-rh-20x | txflow+lighter-rh/maker_first | 19 | 5.71 | 72.0 | 1 |
| dn-paper-rh-5x | txflow+lighter-rh/maker_first | 5 | 6.27 | 72.0 | 1 |
| dn-paper-xmr | dydx+lighter/taker | 10 | -2.97 | 315.5 | 8 |
| dn-paper-xmr-2x | dydx+lighter/taker | 0 | - | 2.1 | 2 |
