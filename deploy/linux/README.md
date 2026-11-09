# Running lighter-bot on an always-on Linux host

Why: the laptop sleeps (about 19% of wall clock since 27 Oct) and nothing alerts when a bot is down. This kit runs the
same supervisors under systemd, with alerts and a dead-man heartbeat. It starts nothing by itself and holds no keys.

Tested in CI on ubuntu-latest (offline suite + keyless signer load). Not yet run on a real VPS: do steps 1-6 in paper
before anything else.

## Steps

1. **Host.** Any x86_64 or arm64 Linux with Python 3.11+ (CI uses 3.12), 2 GB RAM, systemd. Location matters for venue
   eligibility: that is your call, not this kit's.
2. **User and code.**
   ```
   sudo useradd --system --create-home --home-dir /opt/lighter-bot --shell /usr/sbin/nologin lbot
   sudo -u lbot git clone <repo> /opt/lighter-bot      # or copy the checkout; branch mainnet-ready
   ```
3. **Install** (venv, requirements, keyless signer check, offline tests):
   `sudo -u lbot /opt/lighter-bot/deploy/linux/install.sh`
4. **Alerts first.** Create `/opt/lighter-bot/.env` (`sudo -u lbot install -m 600 /dev/null /opt/lighter-bot/.env`, then
   edit; names in `.env.example`). Set at least `ALERT_HEARTBEAT_URL` (a healthchecks.io check, period 5 min, grace
   5 min) and one push destination (`ALERT_NTFY_URL` or Telegram). Verify:
   `sudo -u lbot /opt/lighter-bot/.venv/bin/python -m lbot.alerts test`
   It prints each destination's HTTP status and exits 0 only if all are 2xx. Do not go on until your phone buzzes.
5. **Units.** `sudo /opt/lighter-bot/deploy/linux/install.sh --units` (copies `lbot-mm@.service` and
   `lbot-dn@.service` to /etc/systemd/system; starts nothing).
6. **Start (paper first).**
   ```
   sudo systemctl enable --now lbot-mm@paper        # market maker, config.yaml
   sudo systemctl enable --now lbot-dn@xmr          # pair bot, config.dn-xmr.yaml, paper by default
   ```
   `lbot-mm@<mode>`: instance = paper, testnet or live. `lbot-dn@<name>`: instance = the `<name>` in
   `config.dn-<name>.yaml`; the mode comes from `LBOT_DN_MODE` (default paper; override with `systemctl edit`).
   Live: `lbot-mm@live` runs `run_bot.py --mode live`, which passes `--live`; the bot still refuses unless the config
   has `live: true`. The pair unit never adds `--live` unless you set `LBOT_DN_MODE=live` and the config allows it.

## Operating

| Want | Do |
|---|---|
| Status / logs | `systemctl status lbot-mm@paper`; `journalctl -u lbot-mm@paper`; files in `/opt/lighter-bot/logs/` (`supervisor-*.log`, `bot-*.log`, `alerts-*.jsonl`) |
| Stop for good | `touch /opt/lighter-bot/STOP` (supervisors never start a bot while it exists), then `systemctl stop ...` |
| Flatten everything | `touch /opt/lighter-bot/FLATTEN`. A bot that sees it closes all positions, writes `logs/flattened-<channel>.json`, exits 0. While FLATTEN exists the supervisor keeps restarting the bot (even with STOP) until that file is newer than FLATTEN, then stays down. Remove FLATTEN (and STOP) before the next start. |
| Run N hours | `systemctl edit` the unit, empty `ExecStart=`, then repeat it with `--hours N`. The deadline is fixed when the supervisor starts; restarts get only the remaining hours. |
| Restart policy | systemd restarts only a supervisor that DIES (non-zero exit). STOP, a clean bot exit, `--hours` reached, FLATTEN done and a bot exit 2 (config/key problem) all make it exit 0 and stay down. |
| Two-instance guard | `flock` lock files in `/run/lbot` (`LBOT_RUN_DIR`), freed by the kernel when a process dies. Same names and semantics as the Windows mutexes. |
| Update code | `sudo -u lbot git -C /opt/lighter-bot pull`, rerun `install.sh`, then `systemctl restart lbot-...` (not while a live bot has open positions unless you mean it). |

## Dead-man switch

The BOT (not the supervisor) pings `ALERT_HEARTBEAT_URL` every `ALERT_HEARTBEAT_EVERY_S` (default 60) from its main loop,
so a dead or hung bot behind a live supervisor looks dead. Set the check's period above that (5 min is fine) with a
5 min grace. Until the bot code calls `alerts.heartbeat()` (MM and pair lanes), only supervisor alerts are sent.

## Moving off the laptop

Windows mutexes do not span machines. Stop the laptop bots and confirm nothing runs there (`MOVING.md`) before starting a
live bot here: two live instances on one key fight each other.
