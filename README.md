# PalWorld Monitor

![CI](https://github.com/kevinnio/palworld-monitor/actions/workflows/ci.yml/badge.svg)

Manages a PalWorld dedicated server on Windows or Linux: starts it when a player
connects, stops it when the server is empty, and provides a web dashboard for
monitoring and control. It must run on the same host as the server so it can
launch and signal the game process.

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
uv sync
uv run poe start
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for development and test commands.

## Using the dashboard

- Watch server state, players, PalServer version, and uptime.
- Start or stop the server manually.
- Kick, ban, or unban players from the dashboard.
- Use **Sync bans** when a configured client can report the server's ban list.
- Check for updates and apply PalServer updates from the dashboard when configured.
- Switch between System, Dark, and Light modes and eight Pal-inspired themes
  from the header Appearance menu.

### Dashboard screenshots

**Desktop**

![Dark-mode desktop dashboard with a player roster and server details side by side](assets/dashboard-desktop-dark.webp)

**Mobile**

<img src="assets/dashboard-mobile-dark.webp" width="360" alt="Dark-mode mobile dashboard with stacked player cards, touch-friendly moderation controls, and server details">

## Configuration

After first run, `settings.yaml` is saved in the app folder: next to the
executable in a release, or the project root when running from source. Edit it
to change ports, polling, auto-stop, and other options.

Use `--app-dir PATH` or `PALWORLD_MONITOR_APP_DIR` to move the app folder and its
data. Use `--settings PATH` for an alternate settings file. The full settings
reference is in [src/settings.yaml.example](src/settings.yaml.example), and
`--help` lists every CLI flag.

| Setting | CLI flag | Description |
|---------|----------|-------------|
| `palserver.exePath` | `--exe-path PATH` | PalServer executable, or the LGSM instance script |
| `palserver.adminPassword` | `--admin-password PASS` | PalServer admin password |
| `web.password` | `--web-password PASS` | Dashboard password |
| `palserver.port` | `--server-port PORT` | Game server port and auto-start listener |
| `web.port` | `--web-port PORT` | Dashboard port |
| `web.controlServer` | — | Allow dashboard start/stop controls and the action endpoint |
| `autoStart.enabled` | `--no-auto-start` | Start the server when a player connects |
| `autoStop.enabled` | `--no-auto-stop` | Stop the server when it is empty |
| `autoStop.stopDelay` | `--auto-stop-delay SEC` | Seconds an empty server waits before stopping |
| `playerTracking.enabled` | — | Track players and show ban status |

Logs are written to `logs/palworld-monitor.log` inside the app folder. Stopping
the monitor leaves PalServer running; stop the server yourself if you want it
down at the same time.

## LinuxGSM

If your server is managed by [LinuxGSM](https://linuxgsm.com/lgsm/pwserver/),
set `palserver.useLGSM: true` and point `palserver.exePath` at the LGSM instance
script instead of the game binary. Run the monitor as the same Linux user that
owns the installation. Use `--app-dir` to keep its settings, logs, player data,
and PID files with that instance.

## Running as a service (Linux)

Run the monitor manually once first so the interactive setup creates
`settings.yaml`. An example unit is provided at
[`deploy/palworld-monitor.service`](deploy/palworld-monitor.service). Edit its
`User`, `WorkingDirectory`, and `ExecStart` for your installation, then run:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now palworld-monitor
journalctl -u palworld-monitor -f
```

The service user needs permission to launch and signal PalServer.

## Manual PalServer setup

If automatic setup fails, enable the REST API in `PalWorldSettings.ini`:

```ini
RESTAPIEnabled=True
RESTAPIPort=8212
AdminPassword=your_strong_admin_password
```

The file is normally under the PalServer folder's
`Pal/Saved/Config/WindowsServer` directory. If it is missing, copy
`DefaultPalWorldSettings.ini` from the same directory and rename the copy.

## Reporting a bug

[Report a bug on GitHub](https://github.com/kevinnio/palworld-monitor/issues/new?template=bug_report.yml).
The dashboard and login page also link to the form. Reports are public; redact
sensitive information before sharing logs or screenshots.

## License

MIT

## Attribution

This project is a modified version of the original PalWorld Dedicated Server
Auto-Start-Stop script by nomomo. Special thanks to nomomo for the original
implementation.

<a href="https://www.buymeacoffee.com/nomomo" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/default-yellow.png" alt="Buy nomomo A Coffee" height="60"></a>
