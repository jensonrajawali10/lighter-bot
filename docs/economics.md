# Economics: what each bot is expected to make, honestly

> **DRAFT (9 Nov 2026 ~21:00 SGT):** the market-maker rows get their soak numbers when the soak ends.

**Not financial advice.** Claude is not a licensed advisor; this is arithmetic on this repo's paper and out-of-sample
data, after running costs. Whether to put money into any bot is Jenson's decision. "Engineering-ready" (the RUNBOOK
and the go-live checklist) does not mean "worth running".

Conventions: USD per month on the planned pilot size; 95% intervals from block bootstraps (several seeds; the most
conservative bound is quoted, since a seed artifact fooled an earlier test); running costs on the base host
(Linux 2 GB, Singapore, $11/month) unless the bot needs no host; tax not included; no fee rebates assumed.

## Summary

| Bot | Pilot size | Expected net $/month (central) | 95% interval | Data | Plain reading |
|---|---|---|---|---|---|
| XMR premium pair (short dYdX / long Lighter) | $1,000 a leg, $1,534 collateral | **+15** (own-order impact $0) / **-7** (full impact) | -2 to +32 / -24 to +10 | walk-forward OOS backtest (10.6 months, 14 trades) + 13 days of forward settled funding | **Interval includes zero.** Positive centre only if our own orders do not move dYdX's thin XMR book; negative without the backtest's top 3 trades |
| LIT/USDC spot MM (Lighter mainnet) | $500 + ~73 LIT | about +$43 before host (+$1.44/day) | lower bound -$3.5/day (about -$106/month) | 12-day paper, 202 active h, best of 5 variants | **Not worth it** by the pre-registered rule (lower bound below 0). No live spot code will be built |
| Market maker, Lighter-RH perps | $500 | <!-- soak --> negative or zero in every sample so far | <!-- soak --> | paper 3 h (25 Oct): -$2.94/day [-13.9, -0.1]; replay 160 h (other variant): about -$9/day | **Loses money** in every sample |
| Market maker, TxFlow perps | $500 | <!-- soak --> negative | <!-- soak --> | 25 Oct paper: -2.17 bps per fill after the 1.5 bps maker fee [-2.72, -1.76] | **Loses money** after fees |
| Delta-neutral points pair (TxFlow + Lighter-RH) | $250 a venue | **-8 to -29** before points | all 10 configs negative | 72 h paper matrix (10 configs) | **Loses money before points**; points value unpublished and claw-back-able |
| Trend (BTC/ETH/SOL), carry by hand | parked | | | 6 Nov audit | Not built for live: no edge distinguishable from zero / earns about what a stable deposit pays |

## XMR premium pair

Source: [research/economics-2026-11/xmr/README.md](../research/economics-2026-11/xmr/README.md) (re-run with
`--until "2026-11-12 16:00"` after the paper run is stopped).

| View | Gross after trade costs | Net, impact $0 | Net, impact -$0.73/day |
|---|---|---|---|
| Walk-forward OOS backtest (14 trades, 10.6 months) | +34.3 [11.7, 58.3] | +15.1 [-7.5, 39.1] | -7.1 [-29.7, 16.9] |
| Same without its top 3 trades | +12.9 [-0.3, 28.4] | -6.4 [-19.5, 9.2] | -28.6 [-41.7, -13.0] |
| Forward OOS (27 Oct to 9 Nov, settled funding, never used to fit) | +51.7 [35.6, 66.8] | +32.4 [16.4, 47.6] | +10.2 [-5.8, 25.4] |
| **Blended (time-pooled)** | +34.6 [17.6, 51.6] | **+15.3 [-1.6, 32.4]** | **-6.9 [-23.9, 10.1]** |

Running costs in the net columns: host $11, stable-yield opportunity cost on $1,534 $5.23 (Aave v3 USDC at the
6 Nov reading), transfers $3. Host alternatives (blended centre, impact $0): Linux 1 GB +20; Windows 2 GB +4;
Windows 4 GB -18.

What moves the sign:
- Break-even carry: about 28% APR while in the market (impact $0), about 54% APR with full impact.
- The premium fell to about 6% APR in the last 24 h before 9 Nov 18:00 SGT (51-68% over the prior 3-14 days). If
  it stays there, the bot's own rule exits about a week later; a collapse costs $19-26 ($34-48 if dYdX charges the
  short).
- Own-order impact: unmeasured (the refill speed of the ~$3k dYdX bid).
- Tail risk not in the averages: a liquidation or wick then reversal (-$150 to -$350), a venue or chain failure (up
  to $1,534).

## LIT/USDC spot market maker

Source: [research/lit-12d-final/README.md](../research/lit-12d-final/README.md). Rule fixed on 6 Nov before the run
ended: promote only if the post-28-Oct lower bound is above $0/day with the top counterparties excluded.

| Variant | $/day | Most conservative lower bound | Top-3 counterparties excluded |
|---|---|---|---|
| w5_all_g1 (best of 5, winner's curse) | +1.44 | -3.52 | -3.56 |
| w5_all_g1_vg | +1.06 | -2.59 | -2.61 |
| w8_all_g1 | -0.88 | -6.02 | -6.03 |
| w5 | -6.24 | -11.20 | -11.21 |
| w3 | -8.97 | -19.46 | -19.52 |

The LIT holding's own price change (+$14.6 since the split) was larger than the strategy's P&L and is not counted.

## Market makers (Lighter-RH, TxFlow)

<!-- soak results go here: P&L/day with CI, fills, fees, mark-outs, from tools/soak_recon.py and tools/mm_costs.py -->

## Delta-neutral points pair (TxFlow + Lighter-RH)

72 h paper matrix (30 Oct): 0 of 10 configurations net-positive before points (-$0.10 to -$1.74 over 71 h).
Calibrated one-way cost 5.1 bps [4.1, 6.1] (164 trade clusters; the old model assumed 2.65), so the bot enters only
when carry exceeds about 0.00144 %/h, which no major reached in 72 h. Points: TxFlow Season 1 has no token; value per
point unknown and reversible (points terms 3.4). Expected before points: -$8 to -$29 a month per $500.
