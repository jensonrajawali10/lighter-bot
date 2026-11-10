# AGENTS.md: brief for agents that audit or run these bots

Jenson's crypto trading bots, in one Python package (`lbot`). The SIG Predictions Cup bot is not here: it lives in
its own repo (`predictions-cup-bot`) and is out of scope.

## Status (10 Nov 2026)

**Not mainnet-ready.** Paper and testnet only. Nothing here has ever traded real money.

| Branch | What it is |
|---|---|
| `master` | The 6 Nov state. Paper bots run from it on Jenson's laptop (the XMR paper run lasts until 16:00 SGT 12 Nov): don't merge into it before then. |
| `mainnet-ready` | The 9-10 Nov hardening pass, the newest code: dYdX adapter, `FLATTEN` kill file, code ceilings, stall detection, alerts + heartbeat, Linux/systemd kit, draft RUNBOOK, go-live checklist, economics. Not merged. |
| `wp-*` | Build lanes of that pass (`wp-dydx` is done; `wp-mm`, `wp-pair`, `wp-ops` fix rounds are unfinished) |
| `aud-*` | Independent audits: each finding is a failing reproduction test under `tests/audit_*` |

The pass's audits found 11 HIGH, 19 MED and 13 LOW. The dYdX lane is fixed and re-audited. The market maker, pair and
ops fix rounds and the soak on final code are still open.

Measured economics from `docs/economics.md` on `mainnet-ready` (not advice):

| Bot | Expected net |
|---|---|
| XMR premium pair (dYdX + Lighter) | about +$15/month [−2, +32], or −$7 if its orders move dYdX's book |
| Market maker, Lighter-RH or TxFlow | negative |
| Pair TxFlow + Lighter-RH (points) | −$8 to −$29 per $500 before points |
| LIT spot market maker | dropped: failed its pre-registered test |

## Moving to another laptop

1. **On the old laptop:** create `STOP` in the repo folder and confirm every bot has exited. The XMR paper run uses
   `master` until 16:00 SGT 12 Nov. Never run the same bot on two machines.
2. **On the new laptop:**
   1. Clone the repo and run the setup below.
   2. Run `python tools/paper_runs.py restore` to put back `logs/` and the run configs from `paper-runs/` (snapshot of 10 Nov).
   3. Create `.env` yourself; it is never on GitHub.
   4. Rebuild the shortcuts with `tools/make_shortcuts.py`.
3. Full steps: `MOVING.md`. History of past work: `docs/claude-notes/`. Raw research data (order-flow recordings,
   market-data caches; 3.2 GB) is attached to a GitHub Release: see `research/DATA.md`.

## The bots

| Bot | Run (paper) | Config template | Docs |
|---|---|---|---|
| Market maker, Lighter (mainnet or Robinhood chain "RH") and TxFlow | `python -m lbot run --mode paper --hours 2`; supervisor `run_bot.py --mode paper` | `config.example.yaml` → `config.yaml` | `docs/design.md`, `docs/report.md` |
| Delta-neutral pair: TxFlow + Lighter-RH; XMR premium: dYdX + Lighter | `python -m lbot.dn --config config.dn.yaml check`; supervisor `run_dn.py --mode paper --config <file>` | `config.dn.example.yaml`, `config.dn-xmr.example.yaml` | `docs/delta-neutral.md`, `docs/xmr-premium.md`, `docs/dydx-adapter.md` |
| Trend (paper only, no live code) | `run_trend.py --weeks 12` | flags | `docs/trend.md` |
| Carry monitor (read-only) | `tools/carry_monitor.py` | | `docs/carry-setup.md` |
| Research (order-flow, costs, LIT, economics) | `tools/`, `research/` | | `research/orderflow-skew-final.md`, `research/lit-12d-final/` |

## Set up and test

Python 3.12. Commands are for Windows; on Linux use `.venv/bin/python`. To audit the newest code, run
`git checkout mainnet-ready` first. These exist only on that branch: `RUNBOOK.md`, `docs/economics.md`,
`docs/ops-alerts.md`, `docs/golive-checklist.md`, `deploy/`, `requirements-dydx.txt`, `research/lit-12d-final/` and
`tests/audit_*`.

```
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
copy config.example.yaml config.yaml          # gitignored; paper needs no keys
copy config.dn.example.yaml config.dn.yaml    # gitignored
.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider   # all offline: ~550 tests on master; 786 on mainnet-ready, all passing (10 Nov)
.venv\Scripts\python.exe -m lbot check        # config sanity, touches nothing
```

The dYdX client is optional and only needed for the XMR pair's dYdX leg. Never install `dydx-v4-client` from PyPI:
release 1.1.5.post1 was malicious. Use `requirements-dydx.txt` (a pinned commit from dYdX's GitHub), and only if
Jenson asks. Paper mode never needs it.

## Operate

| Want | Do |
|---|---|
| Status / positions / risk | `python -m lbot.ctl --to <channel> status` (`pos`, `risk`; pair: `plan`, `ledger`) |
| Pause and cancel / resume | `python -m lbot.ctl --to <channel> kill` / `resume` |
| Stop, positions left as they are | create an empty `STOP` file in the repo folder |
| Close everything and stay down | create an empty `FLATTEN` file (`mainnet-ready`; pairs close both legs together) |
| Alert and heartbeat check | `python -m lbot.alerts test` (needs `ALERT_*` lines in `.env`; see `docs/ops-alerts.md`) |
| Summarise a run | `python -m lbot report logs\paper`, `python -m lbot.dn report` |

Logs go to `logs\bot-<channel>.log`, with journals in `logs\<mode>\` (gitignored). Paper-run snapshots are in `paper-runs/`.

## How to audit

1. Read `docs/readiness-2026-11-06.md`. Then, on `mainnet-ready`, read `docs/golive-checklist.md`,
   `docs/readiness-2026-11-09.md` and `RUNBOOK.md`; all three are drafts.
2. Earlier audits and their fixes: `docs/audit-1.md`, `docs/audit-2.md`, `docs/audit-txflow.md`,
   `docs/delta-neutral-audit.md`, and the `aud-*` branches.
3. Where the risk sits:
   - `lbot/risk.py` and `lbot/strategies/dn_risk.py`: the order gate, halts, daily loss.
   - `lbot/engine.py` and `lbot/strategies/delta_neutral.py`: the loops and reconcile.
   - The exchange adapters: `lighter_exchange.py`, `txflow_exchange.py`, `dydx_exchange.py`, `hyperliquid_exchange.py`.
   - `lbot/alerts.py`, `lbot/hostguard.py` and `lbot/singleton.py`: alerts and the two-instance guard.
   - `run_bot.py` and `run_dn.py`: supervisors, deadlines, `STOP`/`FLATTEN`.
4. Write each finding as a failing test (`tests/audit_<area>/`), rated HIGH, MED or LOW.

## Hard rules for any agent

- **Paper only**, unless Jenson says otherwise in writing. Never set `live: true`, never pass `--live`, never set the
  eligibility or TxFlow-permission flags, and never place a real-money order.
- Jenson creates every account and key himself, and keys are trade-only with no withdrawal. `.env` is gitignored:
  never commit it, print it, or put a key in a log or doc.
- No VPN or location masking. Never decide Jenson's eligibility for a venue: `RUNBOOK.md` section 1a has the rule text.
  No wash trading, multiple accounts, sybil activity or manipulation.
- Run one bot per account, on one machine. Check `ctl status` and the `STOP` file before starting anything, and never
  start a second copy of a running bot.
- On Windows, start long runs from the `.lnk` shortcuts (`tools/make_shortcuts.py`, `tools/make_dn_shortcuts.py`).
  Don't start them from a Claude session: the app kills those processes when it restarts. On Linux use
  `deploy/linux/`.
- Work on a branch, commit at every checkpoint, and push. Don't merge into `master` while a paper run uses it.
