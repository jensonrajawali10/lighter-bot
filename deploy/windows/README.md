# Running lighter-bot on an always-on Windows VPS

Same supervisors and shortcuts as the laptop, on a host that does not sleep. No Task Scheduler, no
`-ExecutionPolicy Bypass`, no power-setting changes by this repo.

## One-time setup

1. Install Python 3.12 (python.org installer, "Add to PATH"), then in the repo folder:
   ```
   py -3.12 -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt
   .venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
   ```
2. Create `.env` (names in `.env.example`; keep it out of git and out of chat). Set `ALERT_HEARTBEAT_URL` and a push
   destination, then check them:
   `.venv\Scripts\python.exe -m lbot.alerts test` prints each destination's HTTP status. Do not go on until your phone buzzes.
3. Create the shortcuts (nothing starts):
   ```
   .venv\Scripts\python.exe tools\make_shortcuts.py --paper-hours 24
   .venv\Scripts\python.exe tools\make_dn_shortcuts.py --paper-config config.dn-xmr.yaml
   ```
4. Start one through Explorer, never from a Claude or terminal child process: double-click it, or
   `explorer.exe lbot-paper.lnk`. The `Global\...` named mutexes keep a second copy from running.

## Start at logon (still no Task Scheduler)

Add `--startup` when you create the shortcuts: each `.lnk` is also copied into
`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup`, and Explorer launches it when that user logs on:

```
.venv\Scripts\python.exe tools\make_dn_shortcuts.py --paper-config config.dn-xmr.yaml --startup
```

`--startup` copies only PAPER shortcuts; testnet and live ones are skipped (a real-money supervisor must not launch at every
logon by accident). Add `--startup-live` if you really want them.

Remove a bot from autostart by deleting its `.lnk` from that folder. For a VPS that reboots unattended, enabling Windows
auto-logon for the bot's user is your decision (it stores a password on the machine); without it, nothing runs after a
reboot until you log in over RDP. The dead-man heartbeat will tell you.

## Operating

- Stop for good: create an empty file named `STOP` in the repo folder. Flatten: create `FLATTEN` (the bot closes all
  positions, writes `logs\flattened-<channel>.json`, exits 0; supervisors keep restarting it until that file is newer than
  FLATTEN, then stay down). Delete both before the next start.
- `--hours` is an absolute deadline fixed when the supervisor starts; crash restarts get the remaining time only.
- Alerts: crash loop (3 or more restarts in an hour) and exit 2 are crit, a quiet-log kill is warn, supervisor exit is
  info; the bot sends the heartbeat. Journal: `logs\alerts-<channel>.jsonl`.
- Disconnect RDP by closing the window, not by signing out: signing out ends the session and its processes.
