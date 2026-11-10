# Readiness update, 9-10 Nov 2026 (mainnet-readiness pass)

> **DRAFT, committed 10 Nov 2026 as it stood.** The verdict, audit, soak and open-items tables are filled at the end
> of the pass, which paused mid fix round. Current status: [AGENTS.md](../AGENTS.md). Not mainnet-ready.

Follows [readiness-2026-11-06.md](readiness-2026-11-06.md), which found no bot ready and none worth real cash. Jenson
asked to "continue the Lighter and tx flow bot till its ready for mainet". This pass built, audited and soaked the
engineering on branch `mainnet-ready`. Not financial advice; every money and eligibility decision is Jenson's.

<!-- VERDICT-TABLE: filled after the fix round and the soak -->

## Scope

| Bot | In this pass | Why |
|---|---|---|
| Market maker on Lighter (RH perps; mainnet perps use the same code) | yes | live order code existed; kill-path defects |
| Market maker on TxFlow | yes | live order code existed; same engine |
| Delta-neutral pair, TxFlow + Lighter-RH | yes | live order code existed |
| XMR premium pair, dYdX + Lighter mainnet | yes | best measured edge; had no dYdX order code |
| LIT/USDC spot market maker | no: dropped | 12-day final: NOT-WORTH by the pre-registered rule ([research/lit-12d-final](../research/lit-12d-final/README.md)) |
| Trend, carry by hand | no: parked | no live code and no edge (6 Nov audit) |

## What changed since 6 Nov

| 6 Nov blocker | Now |
|---|---|
| MM daily-loss flatten vetoed by `max_order_usd` (hit 3 times in paper) | reduce-only IOCs exempt from the per-order cap (they cannot add risk); full flatten retried every 3 s; tests with a $400 position on all three paths |
| Missing marks at the day roll fired false halts | last trusted mark with an age cap; a loss halts only after a 20 s confirm on trusted marks |
| Reconcile cancelled client-index-0 orders every 60 s | only the bot's own id range is ever cancelled after the startup sweep |
| No push alerts; nothing noticed a sleeping laptop | heartbeat to an outside dead-man switch (one check per bot) + Telegram/ntfy/webhook alerts on halts, kill files, naked legs, collateral, stalls, crash loops |
| Pair sleep detection was a race between two loops (missed a 39.7 h sleep; a 15 min stall on 9 Nov killed the paper run) | per-loop stall detector on wall + monotonic clocks; a whole-process stall re-syncs both legs instead of a FATAL restart; funding across a gap is skipped and the carry EMA re-seeded |
| Rally-side collateral alert could not fire | single-leg collateral / liquidation alert on either leg, either direction |
| Supervisors re-passed `--hours` on every respawn (the XMR run's end moved twice) | absolute deadline |
| No kill switch that closes positions | `FLATTEN` file: close everything (pairs: both legs together), marker, stay down; `STOP` keeps its cancel-and-hold meaning |
| Cost model about half the realized cost | pair calibrated from 164 paper trade clusters: 5.1 bps one way [4.1, 6.1]; testnet/live refuse a config below the floor |
| No dYdX order code | taker-IOC adapter with idempotent client ids, indexer truth, re-sync, trade-only (authenticator) key, testnet selftest that proves the key cannot withdraw |
| Lighter-mainnet hedge had no live gate rule | live needs Jenson's Lighter eligibility flag + reference + account allocation |
| Supervisors and the two-instance guard Windows-only | portable; POSIX lock; systemd kit for a Linux host |
| Hard limits only in config | code ceilings a testnet/live config cannot exceed |

## Independent audits (four lanes, each reproducing findings as failing tests)

<!-- AUDIT-TABLE: findings by severity and fix status -->

## Soak on the final code

<!-- SOAK-TABLE: per bot, hours, restarts, stalls, fills, P&L, reconciliation residual, costs vs model -->

## Economics (from [economics.md](economics.md))

| Bot | Expected net $/month | Plain reading |
|---|---|---|
| XMR pair | +15 [-2, +32] if our orders do not move dYdX's book; -7 [-24, +10] if they do | interval includes zero; premium fell to ~6% APR on 9 Nov |
| Market maker, Lighter-RH | negative in every sample | loses money |
| Market maker, TxFlow | negative after fees | loses money |
| Pair TxFlow + RH (points) | -8 to -29 per $500 before points | loses money before points |

## Still open, and who

<!-- OPEN-TABLE -->
