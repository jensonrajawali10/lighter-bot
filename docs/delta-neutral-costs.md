# Pair bot cost model, calibrated (9 Nov 2026)

Paper numbers only. No order has ever been placed. Outputs: `research/dn-costcal-2026-11-09/` (`costcal.md`,
`costcal.json`, one CSV of trade clusters per group). Tool: `tools/dn_costcal.py` (read-only, streams the journals).

```
.venv\Scripts\python.exe tools\dn_costcal.py "logs/dn-paper-*" --out research/dn-costcal-2026-11-09
```

## Definition

One-way cost = what moving $1 of primary-leg (TxFlow) notional costs on BOTH legs, in bps of that notional. It is the unit of
`one_way_cost_bps(cfg)`, which the planner uses for the entry bar:

    (primary fees + hedge fees + legging) / primary volume x 1e4

- fees: from the ledger (TxFlow maker/taker fee; Lighter-RH charges 0/0).
- legging: the hedge fill's price against the TxFlow fill it hedged, net of the basis EMA. It holds the half-spread the hedge
  crosses plus what the market moved while the leg was naked. It is the slippage measure for these runs.
- Decision-time mid: the old `fill` journal records carry no mid, so slippage "versus the decision-time mid" cannot be split out
  of these runs. Since this change the primary `fill` record also carries `mid` (the venue mid at the fill) and the tool uses
  it when present (`fill_vs_mid_bps` in `costcal.json`). Re-run the tool after the next paper soak.

Unit of the sample: one 5-minute ledger interval in which primary volume traded (one entry or exit plus its hedges). Its cost and
volume are the delta between two ledger records of one run segment and epoch; a restart or an epoch roll starts from 0. Estimate
= ratio of sums. CI = percentile bootstrap over the clusters, 5,000 draws, seed 1.

## Result (all `dn-paper-*` journals in the main checkout, 27 Oct to 6 Nov)

| Group | Runs | Clusters n | Volume | One-way bps (95% CI) | primary fee | legging | hedge delay med / max |
|---|---|---|---|---|---|---|---|
| TxFlow + Lighter-RH, maker_first | 9 | 150 | $16,526 | 5.12 [4.00, 6.29] | 1.61 | 3.51 | 10.2 / 16.3 s |
| TxFlow + Lighter-RH, taker (IOC) | 1 | 14 | $2,514 | 5.12 [4.11, 6.67] | 1.50 | 3.62 | 0.5 / 0.5 s |
| **TxFlow + Lighter-RH pooled** | 10 | 164 | $19,040 | **5.12 [4.13, 6.12]** | | | |
| dYdX + Lighter mainnet (XMR), taker | 2 | 10 | $7,479 | -2.96 [-42.8, 32.1], NOT usable | 5.00 | -7.96 | 0.5 / 0.6 s |

Per run (maker_first): 3.7 to 8.2 bps; the runs with the fewest clusters (rh-5x: 5, rh-10x-floor: 11) sit at the ends.

Reading it:
- The planner's 2.65 bps (1.5 maker + 0.15 + 1.0 legging) was half the realized cost. Realized: 5.1 bps, CI 4.1-6.1 pooled.
- IOC hedges cost the same as maker-first hedges (5.12 vs 5.12 bps) and hedge in 0.5 s instead of 10-16 s. So hedge mode taker.
- The ten matrix runs trade the same markets in the same hours: their clusters are correlated and the pooled CI is optimistic.
  The two single-mode CIs are wider (4.00-6.29, 4.11-6.67).
- XMR (dYdX taker entry): NOT calibrated. The journals hold neither the dYdX mid at the fill nor the basis, and `legging`
  (net of the basis EMA) comes out as a gain, so the -3 bps is an artefact: it leaves out the spread the taker entry crosses (the
  config's `primary: 30` = fee 5 + about 25 bps half spread; the XMR doc measured about 20 bps of venue gap on a re-entry). n = 10
  clusters, CI spans -43 to +32. Do not read it as a cost. The XMR config keeps its modelled 34.6 bps and has no floor.

## What changed in the configs

| File | Before | After |
|---|---|---|
| `config.dn-paper.example.yaml` | `costs_bps {legging 3.0, hedge_taker_share 0.8}`, hedge taker | `legging 3.2` (model 1.5 + 0.5 + 3.2 = **5.2 bps**; maker_first with share 0.8: 5.1) |
| `config.dn.example.yaml` (live template) | maker_first, old defaults (2.65 bps) | `hedge.mode: taker`, `costs_bps {legging 3.2, hedge_taker_share 0.8}` |
| code defaults (`DN_DEFAULTS`) | 2.65 bps | unchanged on purpose: tests and paper variants depend on them; `lbot.dn check` flags them |
| `config.dn-xmr.example.yaml` | `primary 30, hedge_slip 2.6, legging 2.0` | unchanged (not calibratable, see above) |

The entry bar follows from the model and needs no key of its own: a market is entered only if its carry pays a full round trip within
`dn.carry.horizon_h` (72 h): 2 x 5.2 bps / 72 h = **0.00144 %/h**.

## The floor

`lbot/strategies/dn_config.COST_FLOOR_BPS = {"txflow": 4.0}`: the lower 95% bound of the realized cost (4.00 maker_first, 4.11
taker, 4.13 pooled; rounded down). `python -m lbot.dn check` prints, per mode, `hard ceilings` and `cost model`. A config whose
`one_way_cost_bps` is below the floor: paper = warning (also logged at start), testnet and live = `EnvError`, refused. A config that
leaves `costs_bps` at the code defaults (2.65 bps) is therefore refused on testnet/live until it says what it assumes.

## Hard ceilings (code, `dn_config.HARD_CEILINGS`; testnet and live refuse, paper unaffected)

| Ceiling | Value | Checked against |
|---|---|---|
| Collateral per leg | $1,000 | `capital_usd` (TxFlow/primary), `dn.hedge_capital_usd` |
| Notional per leg | $2,500 | `pair_notional(cfg)` = min(leverage x collateral x 0.95 per leg, `dn.notional_usd`) |
| Pair loss stop | $50/day | `risk.daily_loss_usd` |
| Leverage | 10x | `dn.leverage` of each leg (the venue leverage is the bot's x 1.25 headroom, rounded up) |

## Open

- Re-run the tool on a soak that has the `mid` field, to split fill-vs-mid slippage out of legging and to measure the dYdX taker entry.
- The correlated-runs caveat: a cost CI from independent clusters needs runs on different hours or markets.
- Costs are paper: TxFlow's real maker fill queue, Lighter-RH's real taker slippage on size and VIP-tier fees are unmeasured.
