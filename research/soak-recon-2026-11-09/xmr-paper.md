# XMR paper run: soak reconciliation and the negative-entry-cost oddity (27 Oct to 9 Nov 2026)

Tool: `tools/soak_recon.py` (branch `wp-recon`), run as
`python tools/soak_recon.py --run logs/dn-paper-xmr --from "2026-10-27 00:00" --out research/soak-recon-2026-11-09`
on the live journals at 19:39 SGT 9 Nov 2026. Its full output follows the findings. Times SGT. Nothing under `lbot/` or `logs/` was edited.

## Findings

**The accounting ties; the prices it ties on are not tradable.** Recomputed from fills, fees, funding records and the marks implied by the bot's own equity, every run reconciles: worst residual $0.033 (run 7); ledger fees, volume, fill counts and funding equal the journal sums to the cent; ledger `pnl_usd` equals eq tx + eq hl on the log line to $0.008; about 31,400 status rows checked. There is no sign error and no fee or fill bug. The oddity is an input problem in two places that share one root: **the dYdX XMR book mid is not a price one can trade at when the book is wide**.

| Run | Ledger legging $ | Venue gap actually paid $ | EMA basis at the hedges (bps) | Booked fees+legging /$1k | Executed fees+gap /$1k | Bot pair P&L, last log row $ | P&L at the entry basis $ | Mark drift $ |
|---|---|---|---|---|---|---|---|---|
| 3 | +0.91 | +0.18 | +7 | 1.42 | 0.68 | 5.44 | 4.21 | +1.2 |
| 4 | +3.65 | +3.57 | +1 | 4.20 | 4.11 | -1.68 | -3.55 | +1.9 |
| 5 | +4.65 | +1.63 | +28 | 5.20 | 2.15 | 10.20 | 9.84 | +0.4 |
| 6 | -0.54 | +1.45 | -20 | -0.04 | 1.95 | 10.76 | -1.74 | **+12.5** |
| 7 | **-8.60** | +3.01 | **-115** | **-8.09** | 3.51 | 12.78 | 0.95 | **+11.8** |
| 8 | **-9.89** | +2.21 | **-119** | **-9.34** | 2.70 | 9.02 | -2.72 | **+11.7** |

Executed = fees + (Lighter fill minus dYdX fill) on the quantity hedged. "P&L at the entry basis" = -fees - that gap on the held quantity + funding. Mark drift = bot P&L minus that, i.e. the part of the reported P&L that comes from the mark and not from trading.

### Cause 1: legging is measured against a basis EMA that the wide dYdX book has pulled to -115 bps

- `lbot/strategies/delta_neutral.py:1184-1210` (`_hedged`): `b = self.basis.ema[sym]` (1188); `fair_hl = head.px / (1 + b / 1e4)` (1194); cost = hedge price minus `fair_hl` (1195), booked at 1210. Legging is "hedge price versus the dYdX fill price shifted by the average basis", not versus the decision-time price.
- `BasisEMA` (173-198) is fed by `_observe` (1736-1739) with `tx.mid / hl.mid - 1`, where the dYdX mid is `(best bid + best ask) / 2` (`lbot/markets.py:150-153`) at any spread; it is seeded from the first sample after every start (190-192) and has tau 3600 s (`dn_config.py:127`). When the dYdX book is blown out its mid sits about 110 bps under the Lighter price, so the EMA goes there.
- Evidence: before run 7's entry (6 Nov 23:06) the logged basis was -102 to -110 bps for hours and `guard:spread-blowout` vetoed 77 entries; run 8 started (17:59) inside the same regime, so its EMA was seeded near -120. Entries fire in the minutes when the spread dips under `risk.max_spread_bps` 60 (`config.dn-xmr.yaml:15`). Replaying `_hedged` on the journal fills with an EMA rebuilt from the logged basis reproduces the ledger legging: run 8 -9.89 vs -9.89, run 7 -8.60 vs -8.65 (runs 2-8 within $0.25; run 1, a $743 partial, $0.59). With the EMA at zero the same fills give +2.21 and +3.01, which is the +22 to +30 bps the venues actually charged.
- Size: -$9.89 booked vs +$2.21 paid is $12.04 per $1,000 of credit that never happened (EMA -119 bps x $1,005 notional = $11.9). That is the whole "negative entry cost": fees $0.50 + legging -$9.84 = -$9.34 per $1,000 versus an executed +$2.70.

### Cause 2: the dYdX short is marked at the book mid, which books a gain the moment the bid has gone

- Paper equity is `capital + book.net_pnl(marks)` with `marks()` = `Book.mid` (`lbot/paper.py:120-124`). `DydxPaperExchange` (`lbot/dn_app.py:117-131`) moves only the liquidation check to the oracle and keeps equity on the mid ("where the position would be closed"). On a wide book that is false: the live book at about 19:25 SGT was bid 582.38 / ask 595.96 against oracle 595.57 (227 bps wide, mid 589.2, 107 bps under the oracle). The asks track the oracle; the bids go. A short opened into a bid that is near 594-595 only briefly is then marked 6 to 7 USD per unit lower, while closing it costs the ask (about 596), a loss.
- Run 8 implied marks (from eq tx / eq hl and the logged basis, residual under $0.012): dYdX 595.34 at 18:09:33, 588.78 at 18:10:03, 587-588 for the next hour, against Lighter 594-596. Unrealised +$10.4 one minute after the last entry fill (economics lane: +$9.9). Run 7: +$7.4 at 5 min, +$8.9 at 30 min; run 6: +$10.0 at 5 min. No exit at those marks exists.
- Size: bot pair P&L at the last log row is +$9.02 (run 8), +$12.78 (run 7), +$10.76 (run 6). At the entry basis the same positions are -$2.72, +$0.95, -$1.74. **$11.7 to $12.5 of each run's reported P&L is mark drift: more than all of run 6's, 93% of run 7's, all of run 8's.** Runs 3-5 end with drift of only +$0.4 to +$1.9, but the same mark swings by $11 to $34 intra-run (worst +$33.7, 30 Oct 04:47), so any equity curve from this book carries noise of that size.

### What it is not
No sign error (the replay ties); not the oracle (used only for the liquidation distance, `dn_app.py:122-131`); no mark-source switch (always `Book.mid`); no FIFO error in `_hedged` (the replay uses the same FIFO and matches to cents). Funding is booked on the mid notional (`delta_neutral.py:1782`), a 1% error on cents.

## Proposed fix (not applied; `lbot/` belongs to another lane)

1. **Legging against a decision-time price.** Store `self.hl.mid(sym)` (or the hedge touch) in `TxPiece` when the primary fills (`on_fill`, 1131) and book `hedge price - that reference` in `_hedged`, replacing the EMA term at 1194-1195. The EMA is then used for entry timing only, never for a cost.
2. **Keep wide-book samples out of the basis.** In `_observe` (1736-1739) skip `basis.observe` while `tx.book(s).spread_bps > risk.max_spread_bps`; do not seed the EMA from the first sample after a start (190-192): require `warm_s` of accepted samples.
3. **Mark the dYdX leg at the oracle** (dYdX's own unrealised-P&L mark) when polled within 300 s, else at the exit side (ask for a short, bid for a long): override `marks()` in `DydxPaperExchange` (`dn_app.py:117-131`). Book paper funding on the oracle notional too (`delta_neutral.py:1782`).
4. **Journal what this lane had to infer:** dYdX best bid, ask and oracle at each fill and on every status line, so the next reconciliation uses recorded marks.
5. **Economics lane:** quote entry costs as executed (fees + venue gap, table above): runs 3-8 mean $2.52 per $1,000 (runs 3-6: $2.22), against the booked $2.70 for runs 3-6 and -$8 to -$9 for runs 7-8, which should drop out of any ledger-legging average. The gap is paid at entry whatever the basis does later; whether it comes back at exit is not measured.

## Limits
The journal holds no dYdX book or oracle samples, so the book state at 18:10 is inferred (implied marks, vetoes, one live snapshot at 19:25), not recorded. The venue gap is the Lighter fill minus the dYdX fill, so it also carries any structural basis between the venues. The logged basis is `BasisEMA.last`, which freezes while a venue is down, so status rows within 40 s of an outage are excluded from the cash/mark tie.

---

# Tool output

## Soak reconciliation: dn-paper-xmr

Generated 2026-11-09 19:40:31 SGT by tools/soak_recon.py. Residual rule: flag above $0.05 or 1% of gross.

## Flags

- MARK run 3: unrealised sits $-11.04 away from what the prices paid imply at 2026-10-29 06:03:10 (mark-to-mid is not an executable value; threshold $10.35)
- MARK run 4: unrealised sits $+33.71 away from what the prices paid imply at 2026-10-30 04:47:04 (mark-to-mid is not an executable value; threshold $10.26)
- COST run 5: ledger legging +4.65 vs venue gap actually paid +1.63 ($+3.05 per $1,000 of entry)
- MARK run 5: unrealised sits $+15.17 away from what the prices paid imply at 2026-10-30 23:10:34 (mark-to-mid is not an executable value; threshold $10.29)
- MARK run 6: unrealised sits $+13.08 away from what the prices paid imply at 2026-11-06 20:25:33 (mark-to-mid is not an executable value; threshold $10.38)
- COST run 7: ledger legging -8.60 vs venue gap actually paid +3.01 ($-11.59 per $1,000 of entry)
- MARK run 7: unrealised sits $-31.46 away from what the prices paid imply at 2026-11-08 11:21:43 (mark-to-mid is not an executable value; threshold $10.40)
- COST run 8: ledger legging -9.89 vs venue gap actually paid +2.21 ($-12.04 per $1,000 of entry)
- MARK run 8: unrealised sits $+13.19 away from what the prices paid imply at 2026-11-09 18:56:29 (mark-to-mid is not an executable value; threshold $10.43)
- INFO 5 FATAL log lines (safety loop silent: the machine slept or the loop hung)

## Pair bot: dn-paper-xmr

Window 2026-10-27 15:36:48 to 2026-11-09 19:40:04 SGT. Config C:\Users\JensonRadjawali\Downloads\lighter-bot\config.dn-xmr.yaml; model costs_bps {'tx_maker': 1.5, 'primary': 30, 'hedge_maker': None, 'hedge_taker': None, 'hedge_slip': 2.6, 'legging': 2.0, 'hedge_taker_share': 1.0}.

### 1. Time

Stamps: bot log status lines. Wall 316.05 h, active 269.00 h (gaps over 120 s not counted): 8 gaps, 47.05 h in total. Process starts 8 (7 restarts); FATAL log lines 5; journaled stall events 0.

Longest gaps:

| start (SGT) | length |
|---|---|
| 2026-11-03 20:47:58 | 39.69 h |
| 2026-10-30 10:57:08 | 4.47 h |
| 2026-11-08 13:47:32 | 60.2 min |
| 2026-10-29 12:17:05 | 45.5 min |
| 2026-11-07 15:36:44 | 44.7 min |
| 2026-11-09 17:44:12 | 15.8 min |
| 2026-11-06 15:51:14 | 4.5 min |
| 2026-11-06 21:46:52 | 2.2 min |

Process starts:

| # | start (SGT) |
|---|---|
| 1 | 2026-10-27 15:36:48 |
| 2 | 2026-10-27 15:51:52 |
| 3 | 2026-10-27 21:27:37 |
| 4 | 2026-10-29 13:02:34 |
| 5 | 2026-10-30 15:25:25 |
| 6 | 2026-11-06 15:55:42 |
| 7 | 2026-11-06 21:49:03 |
| 8 | 2026-11-09 17:59:54 |

FATAL lines:

| time (SGT) | line |
|---|---|
| 2026-10-29 13:01:44 | lbot.dn: FATAL: safety loop silent 2651 s: stopping so the supervisor restarts the bot |
| 2026-10-30 15:24:30 | lbot.dn: FATAL: safety loop silent 16035 s: stopping so the supervisor restarts the bot |
| 2026-11-06 15:55:04 | lbot.dn: FATAL: safety loop silent 223 s: stopping so the supervisor restarts the bot |
| 2026-11-06 21:48:21 | lbot.dn: FATAL: safety loop silent 87 s: stopping so the supervisor restarts the bot |
| 2026-11-09 17:58:59 | lbot.dn: FATAL: safety loop silent 882 s: stopping so the supervisor restarts the bot |

### 2. Liveness

Venue down events {'txflow': 128, 'hedge': 167}, up events {'txflow': 123, 'hedge': 162}; total down seconds {'txflow': 976.0, 'hedge': 2041.2}, longest 817.6 s.
Heartbeats / alerts: no alerts journal found for this run (expected logs/alerts-<channel>.jsonl; `--alerts FILE` points at one).

STOP / FLATTEN: journal kinds {'leg_flatten': 2}; log lines matching STOP/FLATTEN/flattened: 2.
- 2026-10-27 15:42:06 lbot.dn: LEGGING: XMR naked -0.420000 units ($250) for 0.0 s, 24.2 bps adverse: flattening the excess
- 2026-10-27 15:47:07 lbot.dn: LEGGING: XMR naked -0.410000 units ($245) for 0.0 s, 23.4 bps adverse: flattening the excess
Log lines by level: {'INFO': 32201, 'WARNING': 1031, 'ERROR': 13, 'CRITICAL': 5}.
Collateral records: {'collateral_alert': 17, 'collateral_ok': 17}.

### 3. Trading

| leg/side/role | fills | volume $ | fees $ |
|---|---|---|---|
| hedge/buy/taker | 36 | 7,736.55 | 0.0000 |
| txflow/sell/taker | 36 | 7,722.89 | 3.8614 |

Fees against the schedule (venue tables via the config):

| leg | role | volume $ | fees $ | realised bps | schedule bps | ok |
|---|---|---|---|---|---|---|
| txflow | taker | 7,722.89 | 3.8614 | 5.000 | 5.0 | yes |
| hedge | taker | 7,736.55 | 0.0000 | 0.000 | 0.0 | yes |

Orders:

| leg | side | tag | result | n |
|---|---|---|---|---|
| hedge | buy | hedge | ok | 36 |
| txflow | sell | entry | ok | 36 |

Vetoes by reason:

| leg | reason | n |
|---|---|---|
| txflow | guard:book-crossed | 1 |
| txflow | guard:spread-blowout | 94 |

Max inventory $ per leg {txflow: 1,003.84, hedge: 1,005.44}; max naked $ (fills) 790.18, naked seconds over $10: 18; log max naked $250 (4 status rows over tolerance). Unknown kinds: none. Bad lines: 0.

### 4. P&L reconciliation (per process run)

Residual = reported minus recomputed from fills, fees, funding records and marks implied by the bot's own equity (definitions in the tool's docstring). Flag above $0.05 or 1% of gross.

| run | start | fills | fees $ | funding $ | realised $ | unrealised (last) $ | reported P&L at last ledger record $ | ledger vs log eq, max $ | cash/mark tie, max $ | worst residual $ |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 2026-10-27 15:36:48 | 6 | 0.372 | 0.000 | 0.000 | 0.062 | 0.000 | 0.000 | 0.009 | 0.009 |
| 2 | 2026-10-27 15:51:52 | 10 | 0.499 | 0.877 | 0.000 | -3.208 | -1.893 | 0.007 | 0.014 | 0.014 |
| 3 | 2026-10-27 21:27:37 | 10 | 0.498 | 4.887 | 0.000 | 1.051 | 2.920 | 0.008 | 0.014 | 0.014 |
| 4 | 2026-10-29 13:02:34 | 8 | 0.494 | 0.512 | 0.000 | -1.698 | -1.753 | 0.006 | 0.014 | 0.014 |
| 5 | 2026-10-30 15:25:25 | 8 | 0.495 | 11.966 | 0.000 | -1.270 | 4.790 | 0.007 | 0.023 | 0.023 |
| 6 | 2026-11-06 15:55:42 | 10 | 0.500 | 0.217 | 0.000 | 11.043 | -1.591 | 0.001 | 0.015 | 0.015 |
| 7 | 2026-11-06 21:49:03 | 10 | 0.501 | 4.460 | 0.000 | 8.821 | 7.662 | 0.008 | 0.033 | 0.033 |
| 8 | 2026-11-09 17:59:54 | 10 | 0.503 | -0.002 | 0.000 | 8.695 | 9.310 | 0.000 | 0.012 | 0.012 |

Per epoch ledger tie (last ledger record of each run x epoch; residual = ledger minus journal sum):

| run | epoch (UTC Mon) | record | tx fees | hl fees | funding tx | funding hl | tx volume | fills tx/hl |
|---|---|---|---|---|---|---|---|---|
| 1 | 2026-10-26 | ledger | 0.0000 | 0.0000 | 0.0000 | 0.0000 | -0.00 | 0/0 |
| 2 | 2026-10-26 | ledger | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.00 | 0/0 |
| 3 | 2026-10-26 | ledger | -0.0000 | 0.0000 | -0.0000 | 0.0000 | 0.00 | 0/0 |
| 4 | 2026-10-26 | ledger | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.00 | 0/0 |
| 5 | 2026-10-26 | epoch | 0.0000 | 0.0000 | -0.0174 | 0.0000 | 0.00 | 0/0 |
| 5 | 2026-11-02 | ledger | 0.0000 | 0.0000 | -0.0000 | 0.0000 | 0.00 | 0/0 |
| 6 | 2026-11-02 | ledger | 0.0000 | 0.0000 | -0.0000 | -0.0000 | -0.00 | 0/0 |
| 7 | 2026-11-02 | epoch | -0.0000 | 0.0000 | -0.0079 | 0.0117 | -0.00 | 0/0 |
| 7 | 2026-11-09 | ledger | 0.0000 | 0.0000 | 0.0000 | -0.0000 | 0.00 | 0/0 |
| 8 | 2026-11-09 | ledger | -0.0000 | 0.0000 | -0.0000 | 0.0000 | 0.00 | 0/0 |

Cash/mark tie rows: run 1: 29 rows, median $0.0003, skipped 1; run 2: 665 rows, median $0.0028, skipped 1; run 3: 4600 rows, median $0.0034, skipped 1; run 4: 2579 rows, median $0.0034, skipped 0; run 5: 15174 rows, median $0.0036, skipped 0; run 6: 687 rows, median $0.0037, skipped 0; run 7: 7505 rows, median $0.0034, skipped 0; run 8: 199 rows, median $0.0025, skipped 0.

### 5. Costs versus model

| run | primary notional $ | fees /$1k | venue VWAP gap /$1k | ledger legging /$1k | executed (fees+gap) /$1k | booked (fees+ledger legging) /$1k | primary slip vs touch bps | hedge slip vs touch bps |
|---|---|---|---|---|---|---|---|---|
| 1 | 743 | 0.50 | 0.23 | 1.29 | 0.73 | 1.79 | 4.3 | -0.0 |
| 2 | 997 | 0.50 | 1.44 | 2.91 | 1.94 | 3.41 | 11.3 | -0.0 |
| 3 | 997 | 0.50 | 0.18 | 0.92 | 0.68 | 1.42 | -5.5 | -2.5 |
| 4 | 988 | 0.50 | 3.61 | 3.70 | 4.11 | 4.20 | 0.0 | -0.1 |
| 5 | 991 | 0.50 | 1.65 | 4.70 | 2.15 | 5.20 | 0.2 | -0.0 |
| 6 | 1,000 | 0.50 | 1.45 | -0.54 | 1.95 | -0.04 | 4.7 | 0.6 |
| 7 | 1,002 | 0.50 | 3.01 | -8.59 | 3.51 | -8.09 | 3.1 | 1.3 |
| 8 | 1,005 | 0.50 | 2.20 | -9.84 | 2.70 | -9.34 | 4.4 | 0.2 |

Model one-way cost (primary + hedge_slip x share + legging) = 34.6 bps = $3.46 per $1,000. Slippage reference = the touch implied by each IOC limit and the configured slip (primary 40.0 bps, hedge 10.0 bps); the journal holds no decision-time mid, so the half spread sits inside the venue gap.

Legging replay (ledger `legging_cost` = hedge price vs primary price at the basis EMA):

| run | ledger legging $ | replay at basis = 0 $ | replay at rebuilt EMA $ | ledger - rebuilt $ | mean EMA basis at hedges bps |
|---|---|---|---|---|---|
| 1 | 0.96 | 0.17 | 1.54 | -0.59 | 18.5 |
| 2 | 2.90 | 1.43 | 2.92 | -0.02 | 14.9 |
| 3 | 0.91 | 0.18 | 0.92 | -0.01 | 7.4 |
| 4 | 3.65 | 3.57 | 3.66 | -0.01 | 0.9 |
| 5 | 4.65 | 1.63 | 4.40 | 0.25 | 28.0 |
| 6 | -0.54 | 1.45 | -0.57 | 0.03 | -20.2 |
| 7 | -8.60 | 3.01 | -8.65 | 0.04 | -114.8 |
| 8 | -9.89 | 2.21 | -9.89 | 0.00 | -118.8 |

Mark-to-mid versus the prices paid. Mark drift = unrealised pair P&L + the venue gap paid on the held quantity (0 if the pair were marked at its entry basis). Pair P&L at last log row is the bot's own equity; at entry basis = -fees - gap paid on the held quantity + funding:

| run | bot pair P&L, last log row $ | P&L at entry basis $ | mark drift, last $ | worst drift $ | at (SGT) | drift +1 min after last entry fill $ | +5 min $ |
|---|---|---|---|---|---|---|---|
| 1 | -0.31 | -0.54 | 0.23 | -1.87 | 2026-10-27 15:47:28 | -1.08 | - |
| 2 | -2.83 | -1.06 | -1.77 | -4.39 | 2026-10-27 16:37:09 | -1.49 | -0.02 |
| 3 | 5.44 | 4.21 | 1.23 | -11.04 | 2026-10-29 06:03:10 | 1.29 | 0.13 |
| 4 | -1.68 | -3.55 | 1.87 | 33.71 | 2026-10-30 04:47:04 | 1.74 | -0.04 |
| 5 | 10.20 | 9.84 | 0.36 | 15.17 | 2026-10-30 23:10:34 | 0.26 | -1.18 |
| 6 | 10.76 | -1.74 | 12.50 | 13.08 | 2026-11-06 20:25:33 | 0.67 | 11.45 |
| 7 | 12.78 | 0.95 | 11.83 | -31.46 | 2026-11-08 11:21:43 | 0.97 | 10.39 |
| 8 | 8.19 | -2.72 | 10.91 | 13.19 | 2026-11-09 18:56:29 | 12.63 | 10.53 |

