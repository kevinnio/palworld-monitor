# PalWorld Monitor

![CI](https://github.com/kevinnio/palworld-monitor/actions/workflows/ci.yml/badge.svg)

Manages a PalWorld dedicated server on Windows or Linux: starts it when a player
connects, stops it when the server is empty, and provides a web dashboard for
monitoring and control. It must run on the same host as the server (your PC,
the same VM, the same Docker container, etc.) so it can launch and signal the
game process.

**Mobile-ready dashboard:** Check server status, start or stop the server, and
manage players from your phone or desktop. [See both layouts in dark mode](#dashboard-screenshots).

## Setup

1. Download from the latest [GitHub Release](https://github.com/kevinnio/palworld-monitor/releases):
   - **Windows:** `palworld-monitor-windows.exe`
   - **Linux:** `palworld-monitor-linux`
2. Run it. On first launch it auto-detects your PalServer, enables the REST
   API in your `PalWorldSettings.ini`, asks for the server admin password and a
   web password, and writes `settings.yaml`.
3. Open http://localhost:8213 in your browser and log in.

### From source

```bash
uv sync             # install deps
uv run poe start    # same interactive first-run setup
```

### Commands

Every Python command runs through `uv`. The tasks are defined in
[`pyproject.toml`](pyproject.toml).

| Command | What it runs |
|---------|--------------|
| `uv run poe start` | The app: `python -m src.main` |
| `uv run poe test` | Unit and integration tests, excluding `test/e2e/` |
| `uv run poe smoke` | End-to-end smoke tests against the dummy PalServer |
| `uv run poe lint` | `ruff check src/ test/` |
| `uv run poe format` | `ruff format src/ test/` |
| `uv run poe build-exe` | Windows executable in `dist/` |

`poe test` and `poe smoke` run in CI on every push and pull request to `main`,
on Windows and Linux. The smoke suite is destructive: it kills PalServer
processes and frees ports 8211–8213 — run it only on a disposable host with no
real PalServer or unrelated service on those ports. Setup steps and test details:
[CONTRIBUTING.md](CONTRIBUTING.md).

## Using the dashboard

- Watch server state and players: name, Steam ID, level, online/offline.
- See the running PalServer version and uptime. Monitor version shows the
  monitor's release tag, or its short commit hash for an untagged build.
- Start or stop the server manually.
- Kick, ban or unban players through PalServer's REST API, including bans already
  stored by PalServer. The dashboard reads the server-owned `banlist.txt`; the
  monitor never replaces it.
- When a configured client can report the server's ban list, **Sync bans** applies
  the differences through per-player REST calls. PalServer's shipped REST API does
  not report its own ban list, so the button is not shown with that client.
- Switch between System, Dark, and Light modes and eight Pal-inspired themes
  (Cattiva, Sekhmet, Solenne, Chillet, Dupin, Eidrolon, Zoe, and Lamball) from
  the header Appearance menu.

### Dashboard screenshots

**Desktop**

![Dark-mode desktop dashboard with a player roster and server details side by side](assets/dashboard-desktop-dark.webp)

**Mobile**

<img src="assets/dashboard-mobile-dark.webp" width="360" alt="Dark-mode mobile dashboard with stacked player cards, touch-friendly moderation controls, and server details">

## Reporting a bug

[Report a bug on GitHub](https://github.com/kevinnio/palworld-monitor/issues/new?template=bug_report.yml).
The dashboard and login page also link to the form and prefill the monitor
version when available. Reports are public; redact sensitive information before
sharing any logs or screenshots.

<details>
<summary>Configuration</summary>

After first run, a `settings.yaml` file is saved next to the app — the folder
holding `palworld-monitor.exe`, the project root when running from source. You
can edit it to change ports, polling rate, auto-stop delay, etc.

`--app-dir PATH` (or `PALWORLD_MONITOR_APP_DIR`) moves that whole app folder
when you want the app and its data somewhere else — a LinuxGSM instance folder,
a data partition. `settings.yaml`, logs, player data and pid files all live
there; the session key is written next to `settings.yaml`, so with `--settings`
it follows that file. If you keep the app folder inside the repository, add it
to `.gitignore` yourself.

Upgrading from an older version with your `settings.yaml` in `src/`? The app
keeps reading it and prints where to move it.

| Setting (YAML) | CLI flag | Description |
|-----------------|----------|-------------|
| — | `--app-dir PATH` | Folder the app keeps its files in (default: next to the app) |
| — | `--settings PATH` | Path to an alternate `settings.yaml` (also `PALWORLD_MONITOR_SETTINGS`) |
| `palserver.exePath` ⚑ | `--exe-path PATH` | Full path to PalServer executable (or, with LGSM, the LGSM instance script) |
| `palserver.adminPassword` ⚑ | `--admin-password PASS` | Admin password from your server's `PalWorldSettings.ini` |
| `web.password` ⚑ | `--web-password PASS` | Password for the web admin interface |
| `palserver.host` | `--host HOST` | Palworld server host (built-in default `localhost`; first-run setup writes `127.0.0.1`) |
| `palserver.port` | `--server-port PORT` | Palworld game server port (default `8211`); also watched for incoming connections |
| `palserver.restPort` | — | PalServer REST API port (default `8212`) |
| `palserver.pollingRate` | `--polling-rate SEC` | Seconds between status polls (default `5`) |
| `palserver.exeArguments` | — | Arguments appended to the PalServer command line (default `-useperfthreads -NoAsyncLoadingThread -UseMultithreadForDS -NumberOfWorkerThreadsServer=16 -restapi`) |
| `palserver.useLGSM` | `--use-lgsm` | Manage the server through a LinuxGSM script (Linux only; see below) |
| `web.enabled` | `--no-web` | Disable the web admin UI |
| `web.port` | `--web-port PORT` | Web admin UI port (default `8213`) |
| `web.username` | `--web-username USER` | Web admin username (default `admin`) |
| `web.controlServer` | — | Enable server start/stop controls in the web UI and action endpoint |
| `web.showServerIP` | — | Show the server IP address in the web UI |
| `autoStart.enabled` | `--no-auto-start` | Disable auto-start when a player connects |
| `autoStop.enabled` | `--no-auto-stop` | Disable auto-stop when the server is empty |
| `autoStop.stopDelay` | `--auto-stop-delay SEC` | Seconds of an empty server before auto-stop (built-in default `600`; first-run setup writes the same `600`) |
| `playerTracking.enabled` | — | Track online/offline players. The dashboard needs read access to `Pal/Saved/SaveGames/banlist.txt` for ban status; ban mutations require the PalServer REST API |
| `updateCheck.enabled` | `--no-update-check` | Check GitHub for a newer monitor release at startup and daily, and show a notice in the dashboard |
| `updateCheck.checkInterval` | — | Seconds between monitor release checks (default `86400`; minimum `60`) |
| `serverUpdate.enabled` | `--no-server-update` | Disable the PalServer build check and the update controls |
| `serverUpdate.checkInterval` | — | Seconds between PalServer build checks on the background timer (default `21600`) |
| `serverUpdate.autoUpdateOnStop` | — | Apply a detected update on the next stop instead of waiting for the Update server button (default `false`; requires `serverUpdate.steamcmdPath`) |
| `serverUpdate.steamcmdPath` | — | steamcmd binary used as the build-check fallback and to apply updates (default: unset, which turns both off) |
| `serverUpdate.installDir` | — | Folder holding the `PalServer` files that `+force_install_dir` names; empty derives it from `palserver.exePath`, a set value is used verbatim and must be an existing directory |
| `security.sessionSecretKey` | — | Key that signs the web session cookie. Leave `null`: the app generates one and saves it to `session_secret.key` next to `settings.yaml` |
| `security.sessionTimeout` | — | Seconds a logged-in web session stays valid (default `3600`) |
| `security.maxLoginAttempts` | — | Failed logins from one IP before the web UI locks it out (default `5`) |
| `security.lockoutDuration` | — | Seconds a login lockout lasts (default `300`) |
| `security.rateLimitEnabled` | — | Enable request rate limiting (default `true`; the login page is exempt) |
| `security.rateLimitRequests` | — | Requests allowed per window per client IP (default `100`) |
| `security.rateLimitWindow` | — | Rate-limit window in seconds (default `60`) |
| `logging.dir` | `--log-dir PATH` | Folder for log files (default: `logs/` inside the app folder) |
| `logging.maxSize` | — | Size of one log file before it rotates (default 5 MB) |
| `logging.backupCount` | — | Rotated log files to keep (default 10) |
| `logging.rotate` | — | Turn log rotation off (default `true`) |
| `logging.compress` | — | Turn backup compression off (default `true`) |
| `logging.retentionDays` | — | Days of old logs to keep (default 30, `0` keeps them all) |

⚑ = required on first run. Passwords are masked in logs. Run with `--help` to
list every CLI flag. Of the `logging.*` settings only `logging.dir` has a flag
(`--log-dir`), the rest are file-only.

Every setting is written in the section named for the feature it controls, and
the path in the file is the name the app uses, so the flag above writes the same
setting the file line does. First-run setup writes every section with the
defaults above, `autoStop.stopDelay` included: the file it writes states the
defaults the app starts with.
`palserver.host` is the key where first-run setup writes a value that is not the
built-in default: the built-in is `localhost` (`src/settings.py`), the wizard
writes `127.0.0.1` (`src/setup_wizard.py`).

A file from before this shape needs no work from you: the next start moves each key
into its section and logs a `moved:` line for it, keeping every value as you wrote
it. A key the app does not know is reported as ignored, with the path it should have
been written under, and nothing is read from it.

### Logs

The app keeps its logs in a `logs` folder inside its app folder: next to the
app itself in a release, the project root when running from source. The console
shows the same log lines, so under systemd `journalctl` works too.

Nothing to maintain: history is kept across restarts, old entries are
compressed and pruned on their own (at startup, on each rotation, and hourly),
and the folder stays small even after months unattended. Want more detail? Set
`LOG_LEVEL=DEBUG` (`src/logging_setup.py`). The table above covers the knobs
if you want to keep logs longer, larger, or in a different folder.

</details>

<details>
<summary>Server updates and rollback</summary>

The monitor checks for PalServer build upgrades on a background timer (the
newest build comes from Steam's build mirror, with a configured `steamcmd`
as the fallback) and can apply them from the dashboard: the update runs
`steamcmd +app_update 2394010` against the folder holding `PalServer`, only
while the server is stopped. While it runs, the card follows the bytes
SteamCMD stages in `steamapps/downloading/2394010` under that folder, so it
moves even though a real SteamCMD holds its console output until it exits.
A fresh install, where SteamCMD fetches the whole app, shows a percentage and
byte counts. An update into an existing install transfers only the changed
chunks, whose size Steam does not publish before the run, so the card shows
an indeterminate bar with bytes so far and elapsed time rather than a number.
See the `serverUpdate.*` rows in the settings table above.

SteamCMD has no "install build N" argument and only the `public` branch
exists, so pinning a version is not a flag away: `download_depot 2394010
<depot> <manifest>` plus a copy of the downloaded files is the only route
back to an older build. The depot depends on the host: `2394011` for
Windows, `2394012` for Linux. Note that restoring a whole install directory
drags `Pal/Saved` back with it — a rollback overwrites the world files the
server keeps writing there, so copy `Pal/Saved` out first if it must
survive.

</details>

<details>
<summary>LinuxGSM (LGSM) support</summary>

If your server is managed by [LinuxGSM](https://linuxgsm.com/lgsm/pwserver/)
rather than a bare `PalServer.sh`, set `useLGSM: true` and point `exePath` at
the LGSM instance script instead of the game binary:

```yaml
palserver:
  exePath: "/home/gameserver/pwserver/pwserver"
  useLGSM: true
  ...
```

With `useLGSM` enabled, the monitor calls the LGSM script's own `start` and
`stop` commands instead of spawning or killing the PalServer process directly,
keeping LGSM's state tracking and `monitor` cron job in sync. Player and
auto-stop detection still work, since they scan OS processes for `PalServer`.
Run the monitor as the same Linux user that owns the LGSM installation, and make
sure the script is executable and reachable at the configured path.

LGSM keeps an instance's files together, so point the monitor at it: run it
with `--app-dir /home/gameserver/pwserver` and its settings, logs, player data,
and pid files all live with that instance. LGSM's own `log/` folder is
untouched.

</details>

<details>
<summary>Stopping cleanly (Ctrl+C, `systemctl stop`)</summary>

When the OS asks the monitor to stop, it stops on purpose rather than being
cut off: Ctrl+C, `SIGTERM` (`systemctl stop`, `kill`), and on Windows the
console break all run the app's own close sequence, in the order it owns.

- The dashboard closes, so nothing is served from a half-stopped app.
- The game-port listener is released, so a client reaching the server goes to
  the server directly.
- The monitor's own workers are joined, then it exits with status 0.

The Palworld server is not part of that: stopping the monitor leaves it
running. Auto-stop is what stops an empty server, and it only does that while
the monitor runs — once the monitor is gone, nothing stops the server and
nothing starts it. Stop the server yourself (the console, LGSM, `kill`) if you
want it down with the monitor. A second signal arriving mid-shutdown is
ignored: the close sequence runs exactly once. `journalctl` shows the path,
starting with `SIGTERM received; stopping Palworld Monitor`.

`data/players.json` is replaced whole — a temp file in the same folder, then a
rename — so a kill in the middle of a roster write leaves the previous roster
readable and no stray files. On native installs, shutdown finishes well within
systemd's default `TimeoutStopSec` (90 s). The monitor joins its workers one
after another, and the worker that runs a launch or stop gets the longest
budget: 5 s per worker, 150 s for that one, so up to 170 s with the dashboard and
165 s without. On LinuxGSM installs a single command in flight can take up to
120 s and a start adds 30 s of its own, which is where the 150 s comes from.
Raise `TimeoutStopSec=180` in the unit file if you want `systemctl stop` to wait
out an in-flight LGSM command instead of killing the close sequence.

</details>

<details>
<summary>Running as a service (Linux)</summary>

To survive reboots and restart on crashes, run it under systemd. An example unit
is provided at [`deploy/palworld-monitor.service`](deploy/palworld-monitor.service).

Before installing it, run `palworld-monitor` manually once and complete the
interactive first-run setup — `settings.yaml` must already exist, since
systemd has no terminal for the setup wizard to prompt on. Run the binary you
are about to install (the one in `dist/`, in the default layout) so its
`settings.yaml` lands in that binary's app folder; if you keep the settings
elsewhere, pass `--settings` or `--app-dir` in `ExecStart` instead.

```bash
sudo cp deploy/palworld-monitor.service /etc/systemd/system/
sudo nano /etc/systemd/system/palworld-monitor.service   # edit User / WorkingDirectory / ExecStart
sudo systemctl daemon-reload
sudo systemctl enable --now palworld-monitor
journalctl -u palworld-monitor -f   # follow logs
```

`User` must be the same Linux user that owns your PalServer/LGSM
installation — the process needs permission to launch and signal the game
server. The app's own files (`settings.yaml`, logs, `data/players.json`, the
`.pid` files, `session_secret.key`) live in its app folder, which is the
folder holding the binary unless you pass `--app-dir`, so `WorkingDirectory`
no longer decides where they land. Add `--app-dir /home/gameserver/pwserver`
to `ExecStart` to keep them with an LGSM instance.

`systemctl stop` and `systemctl restart` send `SIGTERM`, which the app answers
with its close sequence: the dashboard closes and the game port is released for
the server to take. The Palworld server keeps running — the monitor never
stops it. See _Stopping cleanly_ above.

</details>

<details>
<summary>Manual PalServer setup (optional)</summary>

The app auto-configures your PalServer on first run. This section is only needed
if auto-setup fails or you prefer to configure it yourself.

Your PalServer needs the REST API enabled in `PalWorldSettings.ini`:

```ini
RESTAPIEnabled=True
RESTAPIPort=8212
AdminPassword=your_strong_admin_password
```

<details>
<summary>Where to find PalWorldSettings.ini</summary>

Look inside your PalServer folder. The exact path depends on how you installed it:

**Steam (most common):**

```
C:\Program Files (x86)\Steam\steamapps\common\PalServer\Pal\Saved\Config\WindowsServer\PalWorldSettings.ini
```

**SteamCMD (dedicated server tool):**

```
C:\Program Files\PalServer\Pal\Saved\Config\WindowsServer\PalWorldSettings.ini
```

If `PalWorldSettings.ini` doesn't exist, copy `DefaultPalWorldSettings.ini`
from the same folder and rename it.
</details>

</details>

## License

MIT

## Attribution

This project is a modified version of the original PalWorld Dedicated Server Auto-Start-Stop script by nomomo.
Special thanks to nomomo for the original implementation. Buy them a coffee at the following link:

<a href="https://www.buymeacoffee.com/nomomo" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/default-yellow.png" alt="Buy nomomo A Coffee" height="60"></a>
