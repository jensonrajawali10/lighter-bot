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

<!-- ALERT-DETAILS: levels, dedupe, journal; filled from the ops lane -->

## 4. Accounts and trading-only keys (you)

General: a fresh wallet per venue holding only the bot's capital; keys go into `.env` on the host and nowhere else
(never a chat, a ticket, a screenshot or git). The bots refuse to start if `.env` holds a wallet private key or a
seed phrase. Never reuse testnet keys on mainnet.

| Venue | Key the bot holds | Can it withdraw? | Setup steps |
|---|---|---|---|
| Lighter (mainnet or RH) | API key, index 4-254 (not 157 on RH) | Only to your own wallet address (secure withdrawal); cannot send elsewhere | [docs/testnet-setup.md](docs/testnet-setup.md) steps 1-4, then the same on the live app |
| TxFlow | Agent key of a separate unfunded wallet, approved by your main wallet (`tools/txflow_setup.py`) | No | [docs/txflow-setup.md](docs/txflow-setup.md) |
| dYdX v4 | A trader key restricted by an authenticator to place and cancel orders | No (withdraw and transfer are not allowed for that key) | [docs/dydx-adapter.md](docs/dydx-adapter.md) |

<!-- KEYS-DETAILS + 4c dYdX client install: filled from the dYdX lane -->

## 5. Testnet first

<!-- per-venue selftest commands and pass marks: filled after merge -->

## 6. Start small and arm the live gate

<!-- per bot: config flags, sizes, ceilings, start command, first-hour checks -->

## 7. Running it

<!-- status commands, what each alert means, daily checks -->

## 8. Stop, flatten, roll back

<!-- STOP vs FLATTEN, ctl commands, rollback to a tagged release, revoking keys, withdrawing -->

## 9. Incidents

<!-- heartbeat lost, naked leg, collateral, venue outage, ADL -->
