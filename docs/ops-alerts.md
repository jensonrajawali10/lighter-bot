# Ops: alerts, supervisors, always-on host

For Jenson. Code: `lbot/alerts.py`, `run_bot.py`, `run_dn.py`. Nothing here needs a key or places an order.

## a) Outside alerts, click by click

Two separate jobs, both optional, both configured only in `.env`:

| Job | What it does | Service |
|---|---|---|
| Dead-man heartbeat | The BOT pings a URL every 60 s. If pings stop (laptop asleep, bot dead, bot hung), the service alarms you. | healthchecks.io |
| Push alerts | The bot and supervisors push events (halt, naked leg, crash loop) to your phone. | Telegram (or ntfy) |

### 1. Heartbeat: healthchecks.io (one check per bot)

1. Sign up at healthchecks.io, create a project, click **Add Check**.
2. Name it after the bot channel (e.g. `dn-paper-xmr`). **Period: 2 minutes. Grace: 5 minutes.** (The bot pings every 60 s.)
3. Under **Integrations** add your e-mail and/or the phone push you want the alarm on.
4. Copy the check's **ping URL** (`https://hc-ping.com/<uuid>`). That whole URL is `ALERT_HEARTBEAT_URL`.
   Every bot that runs at the same time needs its OWN check, or one bot's pings hide another's silence. Bots that share
   one folder share one `.env`, so use healthchecks.io's slug URLs with the `{channel}` placeholder instead of a uuid:
   in the project's Settings copy the **Ping key**, then set
   `ALERT_HEARTBEAT_URL=https://hc-ping.com/<ping-key>/{channel}?create=1`. Each bot replaces `{channel}` with its own
   channel (`live`, `dn-live`, ...) and `?create=1` makes the check on the first ping; then set its period and grace.
5. How `/fail` shows: when the bot's loop runs but is unhealthy (halted, a venue down) it pings `<url>/fail`; the check turns
   **red immediately** and alarms, with the bot's note (e.g. "halted: daily loss") in the check's log. Silence turns it red after period + grace.

### 2a. Push: Telegram

1. In Telegram open **@BotFather**, send `/newbot`, pick a name and a username ending in `bot`. It replies with a token like `123456789:AA...`. That is `ALERT_TELEGRAM_BOT_TOKEN`. Treat it like a password.
2. Open your new bot's chat and press **Start**, send it any message.
3. Chat id: in a browser open `https://api.telegram.org/bot<TOKEN>/getUpdates` (put your token in), find `"chat":{"id":<number>` in the JSON. That number is `ALERT_TELEGRAM_CHAT_ID`.
   (Do not paste the token into a chat or ticket.)

### 2b. Push: ntfy (alternative, no account)

Install the ntfy app, subscribe to a long random topic name, then `ALERT_NTFY_URL=https://ntfy.sh/<your-topic>`. Anyone who knows the topic can read your alerts, so make it unguessable.

### 3. The `.env` lines

```
ALERT_HEARTBEAT_URL=https://hc-ping.com/<uuid-of-this-bot's-check>
ALERT_TELEGRAM_BOT_TOKEN=123456789:AA...
ALERT_TELEGRAM_CHAT_ID=123456789
# or: ALERT_NTFY_URL=https://ntfy.sh/<your-topic>
# optional: ALERT_WEBHOOK_URL (Discord/Slack), ALERT_HEARTBEAT_EVERY_S=60, ALERT_COOLDOWN_S=900,
#           ALERT_CRIT_COOLDOWN_S=300, ALERT_MAX_PER_HOUR=30
```

`.env` is one file per checkout, so bots sharing a checkout share one heartbeat URL. For per-bot checks, run each bot from its
own environment (`ALERT_HEARTBEAT_URL` set in that process's environment overrides `.env`).

### 4. Test

`.venv\Scripts\python.exe -m lbot.alerts test` (Linux: `.venv/bin/python -m lbot.alerts test`)

| Result | Meaning |
|---|---|
| `heartbeat 200 OK`, `telegram 200 OK` (or `ntfy 200`) and your phone buzzes; the check shows a ping | Good. Exit code 0. |
| `error:...` on a line, exit 1 | Network down or bad URL; the name tells you which destination. |
| `HTTP 400/401/403/404` | Wrong token, chat id, or URL. Telegram 400 "chat not found" = you never pressed Start. |
| "no destination configured", exit 2 | `.env` not read: run it from the repo folder. |

Every heartbeat and alert (sent or not) is also journaled in `logs/alerts-<channel>.jsonl`. Alerts are deduplicated per key (15 min; crit repeats every 5 min), info/warn capped at 30 per hour (then one "alerts suppressed" note; crit has its own cap of 100 and is never dropped by the info/warn cap); heartbeats are rate-limited per ok value (a flapping loop sends at most one ping and one /fail a minute); a heartbeat URL may carry a query string (`/fail` goes before it), and anything that looks like a key is redacted.

## b) What each alert means

Levels: **info** = FYI, **warn** = look today, **crit** = look now.

| Key | Level | Source | Meaning / what to do |
|---|---|---|---|
| `halt:daily-loss` | crit | MM engine | Daily-loss limit hit; bot flattens and stops quoting. Check positions on the venue; decide whether to restart tomorrow. |
| `halt:<reason>`, `kill:console` | warn | MM engine | Risk halt or console kill: no new risk (cancelling or flattening). Read `logs/bot-<channel>.log`. |
| `flatten-incomplete` | crit | MM engine/app | A flatten (or exit flatten) did not get flat in time. Positions are still open: close them by hand on the venue. |
| `engine-fault` | crit | MM engine | Repeated tick failures; engine paused. Read the log; restart only after you know why. |
| `stall` | warn | MM and pair | The machine slept or the loop stalled (wall vs monotonic gap). Bot reconciles before new orders. Many of these = unfit host. |
| `stall:reconcile` | crit | pair | Reconcile after a stall failed; legs may be out of sync. Check both venues. |
| `stall:naked` | crit | pair | One leg unhedged after a stall; bot is hedging. Verify the hedge landed. |
| `fatal` | crit | pair | Bot hit a FATAL, cancelled orders and stops (supervisor restarts it). Read the log. |
| `halt:pair-loss` | crit | pair | Pair loss stop hit. Positions are handled per the message; check both venues. |
| `naked:<SYM>` | crit | pair | A leg of SYM is unhedged for a while. Check the venues; the bot tries to hedge. |
| `flatten:<SYM>` | crit | pair | Forced flatten of SYM because it stayed naked. Verify it closed. |
| `venue-down:<leg>` | crit | pair | A venue stopped answering. Positions are unmanaged on that venue; check its status page. |
| `outage-flatten` | crit | pair | Outage limit passed; bot is flattening both legs. Verify flat afterwards. |
| `delever`, `delever:taker` | warn / crit | pair | Margin pressure; trimming both legs (taker = paying fees to cut fast). Add collateral or accept the smaller size. |
| `collateral:<leg>:<SYM>` | crit | pair | The venue changed collateral terms for that asset. Review before trading on. |
| `stop` | warn | pair | STOP file seen: resting orders cancelled on both venues, **positions stay open**. |
| `flatten` | crit/warn | pair | FLATTEN file seen: closing both legs, then exit (warn variant: FLATTEN removed before flat, bot paused, positions kept). |
| `flatten:incomplete` | crit | pair | FLATTEN did not get flat. Close by hand. |
| `flatten:done` | info | pair | FLATTEN finished, both legs flat. |
| `exit:clean` | info | MM app | Bot exited cleanly (requested stop or `--hours`). |
| `sup-crashloop:<channel>` | crit | supervisor | 3 or more restarts in an hour. Read `logs/supervisor-*.log`, `console-*-err.txt`; fix or `STOP`. |
| `sup-exit2:<channel>` | crit | supervisor | Bot exit 2 = config or key problem. Supervisor stopped and will NOT restart (fix `.env`/config) unless FLATTEN is pending, then it keeps retrying. A venue-connectivity failure at boot is exit 1, not 2: restarted, and 3 in an hour = `sup-crashloop`. |
| `sup-wait:<channel>` | crit | supervisor | 10 tries (5 min) waiting on another bot's lock; nothing of ours is running. Find the other process or stale holder. |
| `sup-flatten-stuck:<channel>` | crit | supervisor | FLATTEN pending and the bot exited 0 three times without writing `logs/flattened-<channel>.json`. Positions may be open: check the venue by hand. |
| `unit-failed` | crit | systemd | `lbot-notify@` ran: a unit hit its start limit or died (Linux). The bot is down. |
| `sup-quiet:<channel>` | warn | supervisor | Bot log silent (5 min, pair 2 min); bot killed and restarted. A hung bot or a sleeping host. |
| `sup-exit:<channel>` | info | supervisor | Supervisor exited (reason in the text: STOP, deadline, clean exit, flatten done). |
| `sup-crashed` | crit | supervisor | The supervisor itself crashed; see `logs/supervisor-crash.log`. Nothing restarts the bot. |
| `alerts-suppressed` | warn | alerts | More than 30 alerts in an hour; the journal has the rest. Something is flapping. |

## c) Supervisors (`run_bot.py`, `run_dn.py`)

| Topic | Rule |
|---|---|
| `--hours` | An **absolute deadline** (FLATTEN pending past it still starts the bot, with no `--hours`) fixed once when the supervisor starts. Each crash restart passes only the remaining hours; when time is up the supervisor exits 0. To extend a run, stop it and start a new supervisor with the new `--hours`. |
| Crash restart | 30 s after a crash (pair: 5 s after a quiet-log kill). 3 restarts within an hour = crit `sup-crashloop`. |
| Exit 0 | Clean stop: supervisor exits. |
| Exit 2 | Config/key problem: crit alert, supervisor exits, never loops on a bad config. |
| `STOP` file (repo root) | Never start a bot. MM bot: stops. Pair bot: cancels resting orders, **positions stay open**. |
| `FLATTEN` file (repo root) | The bot closes every position, writes `logs/flattened-<channel>.json` (`{"t": epoch}`) and exits 0. While FLATTEN exists the supervisor keeps restarting the bot, even if STOP exists, until that marker's `t` is newer than FLATTEN's modified time; then it stays down and logs it. |
| After a flatten | Delete `FLATTEN` and `STOP` yourself before the next start. An old marker never counts for a new FLATTEN: a FLATTEN file newer than the marker is "not done", so the bot flattens again. |
| Kill-file names | The market maker's supervisor reads `risk.kill_file` / `risk.flatten_file` from the config; the pair bot's are fixed `STOP` / `FLATTEN`. |
| `run_trend.py` | No supervisor, no alerts wiring: trend is parked. |
| Heartbeat | Sent by the bot, not the supervisor, so a dead bot behind a live supervisor looks dead. |

## d) Always-on host

| Host | Kit |
|---|---|
| Linux VPS (about $12/month, 2 GB) | [deploy/linux/README.md](../deploy/linux/README.md): `install.sh`, systemd units `lbot-mm@<mode>` and `lbot-dn@<name>` |
| Windows VPS (about $22-44/month) | [deploy/windows/README.md](../deploy/windows/README.md): the same `.lnk` shortcuts started by Explorer, paper ones at logon via `--startup` (live only with `--startup-live`) (no Task Scheduler) |

- A Singapore-region host keeps the IP location the venues see the same as today. Another region changes it, and eligibility is your call.
- **Never run the same live bot on two machines** (mutexes and lock files do not span machines; two instances on one key fight each other). Stop the old one first (`MOVING.md`).

## e) CI

The workflow is parked in `deploy/ci/github-actions-ci.yml` (the CLI token lacks the `workflow` scope). To enable it, see [deploy/ci/README.md](../deploy/ci/README.md): run `gh auth refresh -h github.com -s workflow` yourself, then move it to `.github/workflows/ci.yml`.
