# Moving the bots to another laptop (or to an always-on host)

For an always-on machine instead of a second laptop, prefer a Linux VPS: follow [deploy/linux/README.md](deploy/linux/README.md)
(or [deploy/windows/README.md](deploy/windows/README.md)) and use this file for the stop-old / start-new order and the
run restarts. Alerts and the dead-man heartbeat are in [docs/ops-alerts.md](docs/ops-alerts.md).

The code, the run configs and the paper-run logs all travel through GitHub
(`github.com/jensonrajawali10/lighter-bot`, private). The configs and logs live as a gzipped snapshot in
[`paper-runs/`](paper-runs/README.md), made by `tools/paper_runs.py`. The Lighter market maker, the TxFlow
adapter and the delta-neutral pair bot (`run_dn.py`) are all in this one repo.

**Not on GitHub, on purpose:**

| What | Why |
|---|---|
| `.env` | Holds keys and the `ALERT_*` lines (heartbeat URL, Telegram token and chat id: names in `.env.example`). You create it on the new machine yourself (paper runs need no keys); the `ALERT_*` lines travel with it, so re-enter them and run `python -m lbot.alerts test` there |
| `logs/orderflow-*` (2.6 GB raw) | The order-flow test is over; its results are in `research/` |
| `state/` | Empty for paper runs, which start flat every time |
| `*.lnk` shortcuts | They hold this laptop's paths; step 6 rebuilds them |
| `research/data/` caches | The research tools download them again |

**Two rules:**

- Never run the same bot on both laptops. A paper run would write the same logs twice; a live bot would fight
  itself on the exchange.
- Stop on the old laptop first, start on the new one second. A **live** bot must be stopped on the old machine
  (`STOP`, or `FLATTEN` if it should close positions) and confirmed gone before the new machine starts it: the
  mutexes and lock files do not span machines, and two live instances on one key fight each other.

## On the old laptop

1. **Stop every bot.** In PowerShell, in the `lighter-bot` folder:

   ```powershell
   New-Item -ItemType File STOP
   ```

   With `STOP` in place no supervisor starts a bot again. What a bot does on STOP: the market maker stops; the pair
   bot cancels its resting orders on both venues and **leaves positions open**. To close positions instead (live), create
   an empty `FLATTEN` file: the bot closes everything, writes `logslattened-<channel>.json` and exits 0, and the
   supervisor stays down once that file is newer than `FLATTEN` (it keeps restarting the bot until then, even if `STOP`
   exists). Wait for `flatten:done` (or the marker file) before moving on. Then list the bot processes, check the list, and end them
   (all paper runs: nothing is on an exchange):

   ```powershell
   $bots = Get-CimInstance Win32_Process -Filter "Name like 'python%'" | Where-Object { $_.CommandLine -match 'lighter-bot|-m lbot' }
   $bots | Select-Object ProcessId, CommandLine
   $bots | ForEach-Object { Stop-Process -Id $_.ProcessId }
   ```

   Leave `STOP` on the old laptop, so nothing there restarts by itself.

2. **Take the final snapshot and push it:**

   ```powershell
   .venv\Scripts\python.exe tools\paper_runs.py snapshot
   git add paper-runs
   git commit -m "paper runs: final snapshot before the move"
   git push
   ```

   `snapshot` only rewrites files that changed, and prints anything it skipped because the text looked like a key.

## On the new laptop

3. **Install** Git and Python 3.12 (python.org, tick "Add to PATH"), then clone. The repo is private, so Git asks
   you to sign in to GitHub in the browser:

   ```powershell
   git clone https://github.com/jensonrajawali10/lighter-bot.git
   cd lighter-bot
   ```

4. **Set up Python and run the tests** (about 750 offline tests, several minutes):

   ```powershell
   py -3.12 -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt
   .venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
   ```

5. **Restore the runs:** this puts the logs back in `logs/` and the run configs back in the bot folder.
   It never overwrites a file that already exists.

   ```powershell
   .venv\Scripts\python.exe tools\paper_runs.py restore
   ```

   Keys are only for testnet or live: copy `.env.example` to `.env` and fill it in yourself. Never commit it.

6. **Restart the runs.** Rebuild each shortcut with the hours left, then start it through Explorer. Starting
   through Explorer keeps the bot alive when the Claude app restarts.

   ```powershell
   .venv\Scripts\python.exe tools\paper_runs.py hours-until "2026-11-12 16:00"
   ```

   This prints the hours from now to that Singapore time. Use it as `<H>` below:

   | Run | Planned end (SGT) | Rebuild the shortcut | Start |
   |---|---|---|---|
   | XMR pair, dYdX + Lighter (`dn-paper-xmr`) | 12 Nov 16:00 | `.venv\Scripts\python.exe tools\make_dn_shortcuts.py --paper-hours <H> --paper-config config.dn-xmr.yaml` | `explorer.exe dn-paper-xmr.lnk` |
   | LIT spot, 12 days (`paper-mainnet-litspot12dlat`) | 7 Nov 23:15 | `.venv\Scripts\python.exe tools\make_shortcuts.py --paper-hours <H> --paper-config config.litspot12dlat-paper.yaml` | `explorer.exe lbot-paper-config.litspot12dlat-paper.lnk` |
   | Carry monitor (read-only, hourly) | none | `.venv\Scripts\python.exe tools\make_shortcuts.py --carry` | `explorer.exe lbot-carry-monitor.lnk` |

   `--hours` is now an absolute deadline: the supervisor fixes it once at start and gives every crash restart only the
   remaining hours, so restarts no longer push the end out. It does not survive stopping the supervisor: to restart
   a run on another machine, rebuild the shortcut with `hours-until` as above (a new supervisor, a new deadline).
   Skip a run whose planned end has passed. A restarted paper run opens its positions again from flat, so the
   XMR pair pays its entry costs once more (this already happened at each laptop sleep).

7. **Check they are running** after a minute or two:

   ```powershell
   Get-Content logs\bot-dn-paper-xmr.log -Tail 5
   Get-Content logs\bot-paper-mainnet-litspot12dlat.log -Tail 5
   .venv\Scripts\python.exe tools\dn_status.py --channel dn-paper-xmr
   ```

## Afterwards

- **Push results from the new laptop:** snapshot, commit, push, as in step 2.
- **Laptop sleep:** the bots block idle sleep, but closing the lid or choosing Sleep still stops them. Keep the
  machine plugged in with the lid open, or use an always-on machine. Changing the power settings is your call.
- **What the snapshot holds:** [`paper-runs/README.md`](paper-runs/README.md) lists each run with its config, size
  and last write.
