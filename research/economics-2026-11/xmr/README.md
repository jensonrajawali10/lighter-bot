# XMR premium pair: expected net $/month, from out-of-sample and paper data (9 Nov 2026, data to 18:00 SGT)

Short XMR-USD perp on dYdX v4, long XMR perp on Lighter mainnet (market 77). $1,000 a leg, 1.5x, $1,534 collateral, `config.dn-xmr.example.yaml`. Paper only. Not investment advice. **Tax is not included. No dYdX fee rebate assumed.**

## Headline ($/month, 95% CI; base host = Linux 2 GB Singapore, $11)

Fixed running cost on the base host: opportunity cost $5.23 + transfers $3.00 + host $11.00 = **$19.23/month**. Own-order impact is unmeasured, so it is shown as two columns.

| View | n | Gross after trade costs | Net, impact $0 | Net, impact -$0.73/day (-$22.2/mo) |
|---|---|---|---|---|
| Backtest OOS (walk-forward, tool's costs $6.78/round trip) | 14 trades, 11 windows, 10.6 mo | +34.3 [11.7, 58.3] | **+15.1 [-7.5, 39.1]** | -7.1 [-29.7, 16.9] |
| Backtest OOS without its top 3 trades | 11 trades | +12.9 [-0.3, 28.4] | -6.4 [-19.5, 9.2] | -28.6 [-41.7, -13.0] |
| Forward OOS (settled funding 27 Oct 15:00 to 9 Nov 18:00, rule frequency 0.63 round trips/mo) | 13.2 days, 1 held trade | +51.7 [35.6, 66.8] | +32.4 [16.4, 47.6] | +10.2 [-5.8, 25.4] |
| **Blended, time-pooled (11 WF windows + the forward leg)** | 337 days | +34.6 [17.6, 51.6] | **+15.3 [-1.6, 32.4]** | **-6.9 [-23.9, 10.1]** |
| Naive inverse-variance blend (lets 13 days carry 69% of the weight; not recommended) | | +46.6 | +27.4 [14.4, 40.4] | +5.2 [-7.8, 18.1] |

**Reading it.** Blended central is about +$15/month with impact $0 and about -$7 with the full impact; both intervals include zero (impact $0: -1.6 to +32.4). Without the top 3 trades the central is negative. The forward figure looks better only because 13 days in one high-premium regime are extrapolated to a month; its CI is statistical and contains no regime-change risk.

Host alternatives (blended central, impact $0 / impact max): Linux 1 GB ($6) +20.3 / -1.9; Linux 2 GB +15.3 / -6.9; Windows 2 GB ($22) +4.3 / -17.9; Windows 4 GB ($44) -17.7 / -39.9. The dYdX client needs grpc, so Linux 2 GB is the base case.

## What would change the sign

| Item | Effect |
|---|---|
| Break-even gross carry (impact $0) | $23.1/month = $0.76/day = about 28% APR realised on $1,000 while in market |
| Break-even with full impact | $45.3/month = $1.49/day = about 54% APR |
| Premium level now | settled spread: last 14 d 68% APR, 7 d 51%, 3 d 59%, **last 1 d 6%**. The bot's 84 h EMA is 55.8% (exit level 18.4%, entry 28%). Flat at 6%, the EMA would reach 18.4% in about 116 h (my arithmetic) and the rule would exit about 48 h later (the shortfall budget may exit sooner). A collapse costs $19-26 in forgone carry and fees, $34-48 if dYdX charges the short (README s.6b, `exit_collapse.csv`) |
| Top 3 trades (62.6% of OOS profit) | removing them: -$21/month |
| Impact | $0 to -$22.2/month; refill speed of the ~$3k dYdX bid never measured |
| Host | Windows 4 GB alone costs $33 more than Linux 2 GB |
| Not counted | tax; liquidation or venue failure (worst case $150-350 / up to $1,534, readiness doc); exits in a thin book (no exit was ever executed in paper) |

## 1. Walk-forward OOS backtest (`tools/xmr_backtest.py walk_forward`, Lighter hedge, 1.5x, $1,000, rerun here)

Train 90 d, choose W/M/N on net $, apply to the next 30 d; OOS from 7 Dec 2025 to 27 Oct 2026 12:00 SGT. Reproduces the backtest README: +$365.0 total, 14 trades, +$34.33/month, no liquidations. Costs inside it: $95.0 over 14 round trips = $6.78 each (modelled).

| Statistic | Value |
|---|---|
| Per month | +34.3 |
| CI, bootstrap over 14 trades (20,000 resamples, 2 seeds, wider kept) | 11.7 to 58.3 |
| CI, over the 11 monthly windows: t / bootstrap | 13.1 to 53.2 / 16.6 to 50.3 |
| Window P&L ($, cash basis) | 86.1, -8.1, 18.8, 60.7, -5.5, 0.0, 55.0, 35.6, 32.7, 38.2, 51.5 (8 positive; the backtest README's 7 attributes trades by exit date) |
| Top 3 trades | $83.0, $81.5, $63.8 = 62.6% of profit |
| Without them | +12.85/month, trade-bootstrap CI -0.3 to 28.4 (conditional on dropping the best, so biased low) |
| With the paper round-trip cost ($6.16) instead of the model's | +35.2 [12.9, 59.7] |

Caveat: the walk-forward chooses parameters out of sample, but its rule (SMA grid) is not literally the configured EMA-84 rule. That rule, with the shortfall budget, was picked in backtest README s.6b after seeing the full history, so its in-sample replay (+$48.5/month gross, 9 trades, `out/results.json` `rule_full_history`) is not evidence.

## 2. Forward OOS: settled funding after the backtest data ended (never used to fit)

Source: dYdX indexer `historicalFunding/XMR-USD` and Lighter `fundings` market 77, public, fetched 9 Nov (`data/dydx_ext.csv`, `data/lighter_ext.csv`, no gaps). Window 27 Oct 15:00 to 9 Nov 18:00 SGT (316 h; the 3 h between the tool's price data end at 12:00 and the funding CSVs' end are in neither).

**Method.** `replay()` in `xmr_econ.py` is a carry-only replay of the configured planner: 84 h EMA seeded from 336 h, entry above 0.0032 %/h with a 6 h sign confirm, exit when the EMA stays under 0.0021 %/h for 48 h or the summed shortfall reaches 0.096 %, 8 h minimum hold, 12 h cooldown. Funding $ = quantity x oracle price x (dYdX rate - Lighter rate) per hour. No margin simulation (0 liquidations at 1.5x in the tool's runs). **Validation:** on the tool's own series and thresholds, `run_rule2` (EMA-84 + budget, Lighter, 1.5x) gives 9 trades and the replay gives the same 9 entries and exits within 1 h, gross funding $776.8 in both (`out/validation.json`). The rule enters at once and never exits in the window, so the forward leg is one continuous hold (315 h, +$24.04 gross).

| Forward daily gross carry on $1,000 a leg | |
|---|---|
| Full SGT days | 12 (28 Oct to 8 Nov) |
| Mean / sd | $1.889 / $0.823 per day |
| 95% t-CI on the daily mean | $1.37 to $2.41 |
| Hourly series, 12 h and 24 h block bootstrap (2,000 and 5,000 resamples, 4 seeds each, 16 runs), most conservative bounds | mean $1.826/day, **lower $1.297, upper $2.324** |
| Share of hours with negative carry | 25.6% |
| Same method cut at 6 Nov 16:00 (the audit's window) | n=9, mean $1.77 (audit: $1.74) |
| Days | 2.35, 2.96, 1.77, 2.19, 2.46, 1.40, 2.02, -0.02, 0.77, 2.10, 2.55, 2.12 |
| **Last 7 days** | **$1.44/day, CI $0.60 to $2.25** (daily 1.99, 0.39, -0.13, 2.85, 1.81, 2.98, 0.17) |
| Last 3 days | $1.66/day |

Per month: gross $55.6 [39.5, 70.7]; less 0.63 round trips x $6.16 = $3.89 gives +$51.7 [35.6, 66.8]. The rule frequency (0.63/month: 9 trades in 12.7 months, mean hold 721 h) comes from the replay over the whole history, since one entry in 13 days says nothing about frequency. At 0.7 and 1.3 trips/month: +51.3 and +47.6. Last-7-day rate alone (1.44/day) would give gross about $43.8/month.

## 3. Paper run reconciliation (journals `logs/dn-paper-xmr`, 27 Oct 21:27 to 9 Nov 18:45)

Funding booked by the bot vs settled venue funding on the same hours (units x settled rate x oracle price): **dYdX +30.390 booked vs +30.324 settled; Lighter -8.348 vs -8.342** over 256 booked hours. Booking error under $0.07 in total, under $0.015 on any day (table in `out/results.json`, `paper.days`).

| Time | Hours |
|---|---|
| Wall clock, run 3 start to now | 309 |
| Bot awake (sum of runs 3-8 ledger hours) | 262 (85%) |
| Hours with funding booked | 256 (83%) |
| Unbooked hours | 53; settled carry on them only $0.99 on 1.68 XMR (the 3-5 Nov sleep fell in a weak period) |
| Continuous 1.68 XMR over the same hours, settled | +$23.13 vs +$22.04 booked |

Entries (runs 3-8; runs 1-2 are pre-audit-9 code). No exit has ever been executed in paper: positions are not unwound at shutdown.

| Run | Start | Fees + ledger legging per $1,000 | Lighter-over-dYdX VWAP gap | Note |
|---|---|---|---|---|
| 3 | 27 Oct 21:27 | 1.42 | +1.8 bps | the only genuine entry |
| 4 | 29 Oct 13:02 | 4.20 | +36.1 | restart after sleep: artifact |
| 5 | 30 Oct 15:25 | 5.20 | +16.5 | restart after sleep: artifact |
| 6 | 6 Nov 15:55 | -0.04 | +14.5 | restart: artifact |
| 7 | 6 Nov 21:49 | -8.09 | +30.1 | restart: artifact; negative cost not credible |
| 8 | 9 Nov 17:59 | -9.34 | +22.0 | restart: artifact; booked a +$9.9 mark gain within 1 minute, not credible |

Runs 3-6 mean $2.70 (n=4; the audit's $2.67). Runs 7 and 8 book gains on a taker entry. `legging_cost` is measured against the bot's basis EMA, and the VWAP gaps actually paid (+22 to +30 bps) look like the earlier runs, so I exclude them; I did not find the cause. Every restart re-entry is a paper artifact (live adopts positions), so none is charged to the live-equivalent figures beyond one entry per trade.

**Round-trip cost per $1,000 used** (entry + exit, taker):

| Source | Entry | Exit | Round trip |
|---|---|---|---|
| Paper (runs 3-6 mean) + the audit's modelled exit | 2.70 | 3.46 | **6.16** (central) |
| 4 h executable capture, 0.42 XMR walked, plus 5 bps dYdX fee each way (touch CSV; 18.5 bps [16.4, 21.2] before fee, median 8.9, 536 samples at 60 s) | 2.35 | 2.37 | 4.72 |
| Backtest model (walk-forward trades) | | | 6.78 |

The exit cost is modelled, never measured, and the capture's dYdX spread has median 11 bps and p90 73. At 0.63 round trips a month the whole range moves the monthly net by about $1.

## 4. Costs per month

| Item | Value | Source |
|---|---|---|
| Entry + exit | $6.16/round trip x 0.63/month = $3.9 (range $3.0 to $4.3 at 0.7/month) | above; already inside every "gross after trade costs" figure |
| Opportunity cost on $1,534 | $4.88 to $5.59 (mid $5.23) | Aave v3 USDC 3.82% now, 4.37% 30-day mean: the audit's 6 Nov reading, not refreshed |
| Transfers | $3.00 | the audit's assumption, unmeasured |
| Host, Singapore public IPv4, read 9 Nov | Linux 1 GB $5-7; **Linux 2 GB $10-12 (base $11)**; Windows 2 GB $22; Windows 4 GB $44 | host-cost lane |
| Own-order impact | $0 to $22.2 ($0 to $0.73/day) | backtest README s.8: 6 book snapshots; refill never measured |
| Tax; dYdX fee rebate | not included; none | |

## Caveats

- The forward leg is 13 days in one regime: the spread was 51-68% APR over the last 3 to 14 days and fell on 8-9 Nov (last 24 h 6% APR). A CI built on it is statistical, not a regime forecast.
- Funding is settled history; live fills, slippage in a collapse, the $3k bid's refill and top-up timing were never tested live. Paper positions do not move the dYdX book, so impact is outside every carry figure.
- WF window P&L uses the tool's cash path (price P&L of the two legs cancels on one reference price); basis P&L beyond the tool's flat 2 bps per round trip is not modelled (paper entry gaps ranged 2 to 36 bps).
- Bootstraps over 14 trades or 11 windows are small-sample; the lower bounds understate tail events (a premium collapse, a liquidation).

## Re-run

```
cd C:\Users\JensonRadjawali\Downloads\lb-wt-econ
set PY=C:\Users\JensonRadjawali\Downloads\lighter-bot\.venv\Scripts\python.exe
%PY% -B research\economics-2026-11\xmr\xmr_econ.py                              # to now (refetches funding if the cache is stale)
%PY% -B research\economics-2026-11\xmr\xmr_econ.py --until "2026-11-12 16:00"   # SGT, after the paper stop; refetches funding
%PY% -B research\economics-2026-11\xmr\xmr_econ.py --refetch --rerun-wf         # force the fetch, walk-forward and validation (about 40 s)
```

Reads (read-only) the candle cache and journals under `C:\Users\JensonRadjawali\Downloads\lighter-bot`. Writes `out\results.json`, `out\wf_cache.json`, `out\validation.json`, `data\*_ext.csv`. Cost constants (Aave, hosts, transfers, impact) are at the top of `xmr_econ.py`; the paper exit cost $3.46 and the 1.68 XMR size are hard-coded from the audit.
