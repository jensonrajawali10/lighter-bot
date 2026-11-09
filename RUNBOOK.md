# RUNBOOK: from paper to a small live pilot

> **DRAFT (9 Nov 2026):** sections 5-9 are being written from the merged code; do not act on it yet.

For Jenson. Claude built and tested the bots; it never created an account, never held a key, never placed a real
order and never armed a live gate. Every step marked **you** is yours alone.

**Read [docs/economics.md](docs/economics.md) first.** "Engineering-ready" (this runbook) is not "worth running":
the economics page says which bots lose money, and by how much, before you put any in. Nothing here is financial
advice.

<!-- STATUS-TABLE: filled at the end of the readiness pass -->

## 1. Decisions only you can make

| # | Decision | Where it is recorded | Why it matters |
|---|---|---|---|
| D1 | Your eligibility, venue by venue (section 1a) | `*.eligibility_confirmed: true` + `*.eligibility_reference` in the live config | The bots refuse live without it. Claude never rules on it |
| D2 | TxFlow's **written** bot permission (Terms 3.1(l)) | `txflow.bot_permission_confirmed` + `txflow.permission_reference` | Required by TxFlow's Terms for any bot |
| D3 | File the support replies you already have (Lighter 23 Oct, TxFlow) | `docs/support/` (screenshot or PDF; no keys in them) | Their scope (mainnet or RH, points or trading, bots, residence or location) is unknown until filed |
| D4 | Which strategy gets your one Lighter **mainnet** account, and which gets your one Lighter-RH account | `lighter.account_allocation` in the live config | One account can host only one bot: equity, cancel-all and positions are account-wide |
| D5 | Always-on host: which, where, and its cost (section 2) | your provider account | The laptop sleeps: 19% of wall-clock time since 27 Oct |
| D6 | Alert services (section 3) | `.env` | Without them nobody learns that a bot stopped |
| D7 | Whether to install the dYdX client on the host (section 4c) | the host | PyPI release 1.1.5.post1 was malicious and PyPI 1.1.6 is not traceable to the official source: the repo installs it from dYdX's GitHub at a pinned commit |

### 1a. Venue rules next to your facts (no ruling)

Your facts: Indonesian passport and KTP; studying in Singapore on a student pass; physically in Singapore.
Rules as read on 9 Nov 2026 ([research/ops-2026-11-09/venue-terms.md](research/ops-2026-11-09/venue-terms.md),
read the pages themselves before deciding):

| Venue | Who is restricted (short quote) | Singapore listed | Indonesia listed | Bots | VPN |
|---|---|---|---|---|---|
| Lighter mainnet ToS (29 Dec 2025) | those who "reside in, are located in, are incorporated in" a listed place | No | No | API allowed; no permission clause | no clause; IP may be logged |
| Lighter on Robinhood Chain points terms s.6 (eff. 10 Aug 2026) | listed "countries and regions" for points AND perp trading; basis not stated | **Yes** | No | bots banned only to manipulate program metrics | not mentioned |
| TxFlow Terms 1.3 | those who "reside in, are located in, have the citizenship of, are incorporated in" a listed place | **Yes** | No | **written permission** needed (3.1(l)) | banned (1.4) |
| dYdX software terms s.3 (12 Mar 2026) | perps: those who "reside in, are located in, or are operated or controlled from" US / Canada / UK; sanctioned territories for all | No | No | not addressed | banned |

Questions for you, one per venue: does the clause cover you, and on what basis? Record the answer and its source
(a support email, your own reading with the date) as the `eligibility_reference`. Never use a VPN or a host abroad
to change where a venue sees you: a Singapore-region server keeps that location unchanged.

## 2. Always-on host (you choose and pay)

Prices read 9 Nov 2026 ([research/ops-2026-11-09/hosts-and-alerts.md](research/ops-2026-11-09/hosts-and-alerts.md)),
Singapore region, public IPv4, USD per month:

| Option | RAM | $/month | Notes |
|---|---|---|---|
| Linux VPS (Vultr / DigitalOcean / Lightsail) | 1 GB | 5-7 | Tight once the dYdX client is loaded |
| **Linux VPS** (Vultr / Lightsail / DigitalOcean / Linode) | **2 GB** | **10-12** | Base case. Kit: [deploy/linux/](deploy/linux/README.md) |
| Windows VPS (Lightsail) | 2 GB | 22 | No port needed; `.lnk` shortcuts as on the laptop |
| Windows VPS (Lightsail, Azure B2s) | 4 GB | 44 | |
| Laptop, plugged in, lid open | - | 0 | Not always-on: sleeps, Windows updates, travel |

Rules: one live bot per account on ONE machine (never the laptop and the VPS at once: they would fight over the
same orders); stop on the old machine before starting on the new one ([MOVING.md](MOVING.md)).

<!-- HOST-SETUP: filled from deploy/linux/README.md once merged -->

## 3. Outside alerts (you create the accounts)

Two pieces, both configured only in `.env`:

| Piece | What it does | Suggested service | `.env` |
|---|---|---|---|
| Heartbeat (dead-man switch) | Each bot pings every minute while its main loop is healthy. If the pings stop (laptop asleep, VPS down, bot hung), the service alerts you | healthchecks.io, free plan (20 checks): one check per bot, period 2 min, grace 5 min | `ALERT_HEARTBEAT_URL` |
| Push alerts | Halts, kill files, naked legs, collateral, crash loops | Telegram bot (free) or ntfy | `ALERT_TELEGRAM_BOT_TOKEN` + `ALERT_TELEGRAM_CHAT_ID`, or `ALERT_NTFY_URL`, or `ALERT_WEBHOOK_URL` |

Check: `python -m lbot.alerts test` sends one test alert and one heartbeat and prints each destination's status.
You must receive it on your phone before any live start. The ping URL and topic act as passwords: `.env` only.

Step by step (healthchecks.io, Telegram, ntfy), what every alert means and what to do:
[docs/ops-alerts.md](docs/ops-alerts.md). Every heartbeat and alert is also written to `logs/alerts-<channel>.jsonl`,
so you can see what the bot would have sent even before the services exist.

## 4. Accounts and trading-only keys (you)

General: a fresh wallet per venue holding only the bot's capital; keys go into `.env` on the host and nowhere else
(never a chat, a ticket, a screenshot or git). The bots refuse to start if `.env` holds a wallet private key or a
seed phrase. Never reuse testnet keys on mainnet.

| Venue | Key the bot holds | Can it withdraw? | Setup steps |
|---|---|---|---|
| Lighter (mainnet or RH) | API key, index 4-254 (not 157 on RH) | Only to your own wallet address (secure withdrawal); cannot send elsewhere | [docs/testnet-setup.md](docs/testnet-setup.md) steps 1-4, then the same on the live app |
| TxFlow | Agent key of a separate unfunded wallet, approved by your main wallet (`tools/txflow_setup.py`) | No | [docs/txflow-setup.md](docs/txflow-setup.md) |
| dYdX v4 | A trader key restricted by an authenticator to place and cancel orders (or dydx.trade > More > API Trading Keys) | No: withdraw and transfer are refused for that key (the testnet selftest proves it) | [docs/dydx-adapter.md](docs/dydx-adapter.md) |

`.env` lines, by bot (copy `.env.example`; names only, values are yours):

| Bot | `.env` |
|---|---|
| Market maker on Lighter | `LIGHTER_ENV` (`testnet`, `rh` or `mainnet`), `LIGHTER_ACCOUNT_INDEX`, `LIGHTER_API_KEY_INDEX`, `LIGHTER_API_PRIVATE_KEY` |
| Market maker on TxFlow | `TXFLOW_ENV` (`txflow_testnet` or `txflow`), `TXFLOW_ACCOUNT_ADDRESS`, `TXFLOW_AGENT_PRIVATE_KEY` |
| TxFlow + Lighter-RH pair | both blocks above (`LIGHTER_ENV=rh`) |
| XMR pair | the Lighter block (`LIGHTER_ENV=mainnet`) + `DYDX_ENV` (`dydx_testnet` or `dydx`), `DYDX_ADDRESS`, `DYDX_SUBACCOUNT` (0), `DYDX_TRADER_PRIVATE_KEY`, `DYDX_AUTHENTICATOR_ID` |
| Every bot | `ALERT_HEARTBEAT_URL` (one check per bot: `https://hc-ping.com/<ping-key>/{channel}?create=1` gives each bot its own), `ALERT_TELEGRAM_BOT_TOKEN` + `ALERT_TELEGRAM_CHAT_ID` (or `ALERT_NTFY_URL`) |

### 4c. The dYdX client (XMR pair only)

The XMR pair's dYdX leg needs dYdX's Python client on the trading host. PyPI release 1.1.5.post1 of
`dydx-v4-client` was malicious (advisory GHSA-4f84-67cv-qrv3), and PyPI 1.1.6 cannot be traced to dYdX's own source,
so `requirements-dydx.txt` installs it from github.com/dydxprotocol/v4-clients at a pinned commit. Installing it is
your decision: `pip install -r requirements.txt -r requirements-dydx.txt` in the host's venv. Paper mode never needs
it, and Claude never installed it.

## 5. Testnet first (fake money, your test keys)

| Bot | Command | Pass mark |
|---|---|---|
| Market maker, Lighter | `python -m lbot selftest` (`env: testnet` or `rh_testnet`) | every required check PASS (post-only rests, modify, cancel, crossing post-only refused, cancel-all) |
| Market maker, TxFlow | `python -m lbot --config config.txflow-testnet.yaml selftest` | all 6 checks PASS ([docs/txflow-setup.md](docs/txflow-setup.md)) |
| TxFlow + Lighter-RH pair | `python -m lbot.dn selftest` | all PASS ([docs/delta-neutral-testnet.md](docs/delta-neutral-testnet.md)) |
| XMR pair, dYdX leg | `python -m lbot.dydx_selftest` (refuses mainnet) | 8 steps PASS, including step 8: a withdrawal with the trader key is **refused** |
| XMR pair, Lighter leg | no XMR market on Lighter testnet | mechanics come from the Lighter selftest above; the pair itself has only run in paper |

Then 24 h on testnet for each bot you plan to run (the `*-testnet` shortcuts), with these drills: create `STOP`
(orders cancelled, positions kept, the bot exits and stays down), delete it and restart; create `FLATTEN` (every
position closed, `logs/flattened-<channel>.json` written, the bot exits and stays down); `ctl kill` / `resume` /
`flatten`; a forced freeze (`python tools/drill.py freeze --match <channel> --seconds 90`: the bot logs a stall,
re-syncs, alerts, carries on). Keep the logs.

## 6. Start small and arm the live gate

Live needs ALL of these, per bot; the code refuses otherwise:

| Key | Market maker (Lighter) | Market maker (TxFlow) | TxFlow + RH pair | XMR pair |
|---|---|---|---|---|
| `live: true` in the live config | yes | yes | yes | yes |
| `--live` on the command line (the `*-live` shortcut or systemd unit passes it) | yes | yes | yes | yes |
| `txflow.bot_permission_confirmed` + `txflow.permission_reference` | - | yes | yes | - |
| `dydx.eligibility_confirmed` + `dydx.eligibility_reference` | - | - | - | yes |
| `lighter.eligibility_confirmed` + `lighter.eligibility_reference` | yes | - | yes | yes |
| `lighter.account_allocation` (which bot owns the account) | yes | - | yes | `xmr-hedge` |
| Under the code's hard ceilings | position $500, gross $1,000, daily loss $50, leverage 3x, order $250 | same | per leg: collateral $1,000, notional $2,500; loss stop $50/day; leverage 10x | same as the pair |
| Cost model at or above the calibrated floor | - | - | yes (`lbot.dn check`) | - |

Suggested first sizes (smaller than any ceiling): market makers $500 with the example caps ($200 a market, $400
gross, $150 orders, $15 daily stop, 2x); TxFlow + RH pair $250 a venue; XMR pair a mechanics week at about $300 a leg,
then the planned $1,000 a leg ($767 collateral a venue) only if that week is clean.

Order of operations: alerts tested (section 3) -> host up (section 2) -> keys in `.env` (section 4) -> testnet passes
(section 5) -> live config written and reviewed line by line -> `python -m lbot check` / `python -m lbot.dn --config
<cfg> check` shows no refusal for `live` -> start through the `*-live` shortcut (Windows, via Explorer) or
`systemctl enable --now <unit>` (Linux) -> watch the first hour: `status` every 15 min, quotes or hedges as expected,
`req` well under the limit, equity matching the venue's app.

One bot per venue account, one machine per bot: the market maker and a pair bot refuse to share a mode on one
machine, and nothing can stop two machines from fighting over one account except you.

## 7. Running it

| Want | Market maker | Pair bots |
|---|---|---|
| One status line | `python -m lbot.ctl --to live status` | `python -m lbot.ctl --to dn-live status` |
| Positions | `... pos` | `... pos` (both legs, net, naked $, liquidation distance) |
| Risk / halts | `... risk` | `... risk` |
| Pause, keep positions | `... kill`, later `... resume` | `... kill`, later `... resume` |
| Money moved in or out | `flatten`, wait flat, move it, `rebase <USD>`, `resume` | `rebase -X` before sending, `rebase +X` once it arrived |

Daily: read the alerts channel; `status` on each bot; compare equity with the venue's app; skim
`logs/alerts-<channel>.jsonl` for warnings. Weekly: `python tools/soak_recon.py --run logs/<run folder>` for the P&L
and cost reconciliation (it flags any gap between the bot's books and its fills), and compare realized costs with
[docs/economics.md](docs/economics.md). Stop rules for the pilot are in [docs/golive-checklist.md](docs/golive-checklist.md).

## 8. Stop, flatten, roll back

| Situation | Do | Result |
|---|---|---|
| Something looks wrong, positions are fine | create a file named `STOP` in the bot folder | every order cancelled, positions kept, the bot exits and nothing restarts it while `STOP` exists |
| Get out completely | create a file named `FLATTEN` | everything cancelled, every position closed (pairs: both legs together), `logs/flattened-<channel>.json` written, the bot exits; the supervisor restarts it until the flatten is confirmed, then stays down. With a venue down the pair keeps its hedge and alerts instead of leaving one leg naked |
| Planned end | `python -m lbot.ctl --to live exit` | market maker: flattens first on live (`exit.flatten_on_exit`); pairs keep their hedged positions unless `dn.exit.flatten_on_exit: true` |
| Roll back the code | `STOP`, then `git checkout <previous release tag>` (or the commit in the soak report), restart | the bot adopts the venue positions at start |
| Revoke a key | Lighter: delete the API key in the app; TxFlow: "Revoke the bot agent" in `tools/txflow_setup.py`; dYdX: remove the authenticator / delete the API trading key | the bot can no longer trade |
| Take the money out | in each venue's own app, by hand | the bots never withdraw |

## 9. Incidents

| Alert or sign | Likely cause | Do |
|---|---|---|
| Heartbeat check goes down | host asleep or down, bot hung or dead | log in to the host; `status`; if the bot is dead the supervisor restarts it (crash-loop alert if it cannot); positions stay open at the venue meanwhile: check them in the venue app |
| `naked:<sym>` (pair) | one leg filled, the hedge did not | the bot hedges by itself; if it repeats, `FLATTEN` |
| `collateral:<leg>:<sym>` | one leg's liquidation distance or free margin is low | move the amount the alert names to that venue (`rebase -X` / `+X` around the transfer), or `FLATTEN` |
| `stall` | the process froze (sleep, RAM) | it re-synced by itself; repeated stalls mean the host is too small or asleep |
| `venue-down:<leg>` over 5 min | venue outage | the pair keeps its hedge and will not trade the reachable leg alone; wait or `FLATTEN` once both venues are back |
| `halt:...` (daily loss) | the day's loss limit was hit | the bot flattened and waits for 00:00 UTC or `resume`; read the log first |
| Crash-loop alert from the supervisor | the bot keeps dying | `STOP`, read `logs/bot-<channel>.log`, fix or roll back |
| A venue announces an ADL, a pause or a terms change | venue risk | `FLATTEN`, then decide |
