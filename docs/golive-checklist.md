# Go-live checklist, per bot (mainnet-readiness pass, 9-10 Nov 2026)

> **DRAFT, committed 10 Nov 2026 as it stood.** The status cells are filled after the audit fix round and the soak,
> which are not finished. Current status: [AGENTS.md](../AGENTS.md). Nothing here is ticked yet.

Built from the 6 Nov readiness audit ([readiness-2026-11-06.md](readiness-2026-11-06.md)). Status legend:
**done** = built, tested and independently audited on branch `mainnet-ready`; **open** = not yet; **Jenson** = only
Jenson can do it. Evidence links point at files in this repo. Older checklists for the first pilots stay valid as
detail: [report.md section 8a/8b](report.md) (market maker), [delta-neutral-golive.md](delta-neutral-golive.md) (pair).

<!-- STATUS: filled after the audit fix round and the soak -->

## Engineering blockers (criterion 1)

| # | Item | MM Lighter (RH or mainnet) | MM TxFlow | Pair TxFlow + Lighter-RH | Pair XMR (dYdX + Lighter mainnet) |
|---|---|---|---|---|---|
| E1 | Offline unit + integration tests pass | | | | |
| E2 | Hard limits in code (position, notional, daily loss) + ceilings a live config cannot exceed | | | | |
| E3 | Kill-switch files (`STOP`, `FLATTEN`) + flatten-on-exit | | | | |
| E4 | Reconnect + order/position reconciliation (start, websocket drop, process stall) | | | | |
| E5 | Idempotent client order ids (no duplicate on retry, no collision across restarts) | | | | |
| E6 | Fee + cost model calibrated to realized paper fills | | | | |
| E7 | Live order path exists; live gate needs Jenson's flags | | | | |
| E8 | Stall / sleep detection + outside alerts and heartbeat wired | | | | |
| E9 | Independent audit: no open HIGH or MED | | | | |

## Evidence before money (criteria 2-5)

| # | Item | Status |
|---|---|---|
| S1 | Soak on the final code (paper against live books), logs + P&L/cost reconciliation (`tools/soak_recon.py`) | |
| H1 | No dependence on the laptop: supervisors + two-instance guard portable to Linux, systemd kit | |
| H2 | Heartbeat to an outside dead-man switch + push alerts | |
| H3 | Always-on host chosen and paid | **Jenson** (options and prices: RUNBOOK section 2) |
| R1 | [RUNBOOK.md](../RUNBOOK.md) | |
| $1 | Honest economics with intervals: [economics.md](economics.md) | |

## Jenson's steps before any live start

| # | Step |
|---|---|
| J1 | Eligibility per venue, from the rule text next to his facts (RUNBOOK 1a); record it in the config flags with a reference |
| J2 | TxFlow written bot permission (Terms 3.1(l)) for anything on TxFlow |
| J3 | File the Lighter (23 Oct) and TxFlow support replies in `docs/support/` |
| J4 | Decide which bot owns each Lighter account (`lighter.account_allocation`) |
| J5 | Host (RUNBOOK 2), alert accounts and `python -m lbot.alerts test` received on the phone (RUNBOOK 3) |
| J6 | Accounts and trading-only keys, `.env` on the host (RUNBOOK 4); dYdX client install decision (4c) |
| J7 | Testnet selftests + 24 h testnet run with the drills (RUNBOOK 5) |
| J8 | Enable CI (`gh auth refresh -h github.com -s workflow`, then move `deploy/ci/github-actions-ci.yml` to `.github/workflows/ci.yml`): the only Linux run and the only run of the real dYdX client before testnet |
| J9 | Arm the live gate at the first size (RUNBOOK 6), watch the first hour |

## Pilot stop rules

| Bot | Stop (create `FLATTEN`) when |
|---|---|
| Market makers | 3 losing days in a row, or one day at the daily stop, or realized cost per fill worse than the paper soak's interval |
| Pair TxFlow + RH | a forced flatten, a taker deleverage, the pair loss stop, or either venue calling the activity farming |
| XMR pair | carry EMA under 0.0021 %/h for 48 h (the bot exits by itself), dYdX spread over 100 bps for days, the ~$3k bid gone, a leg's liquidation distance under 25%, or any dYdX funding-formula change |
