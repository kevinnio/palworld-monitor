# Palworld monitor

A Python app that manages a PalWorld dedicated server on its host: auto-starts it when a player tries to connect, auto-stops it when the server is empty, tracks players and bans, and exposes a web dashboard for control.

Explore the project before making changes. Uses `uv` for dependencies and commands — always `uv run` for Python commands; see [README.md](README.md) for user-facing setup, usage, and the full command-line flag reference.

## Commands

- `uv sync` — create `.venv` and install deps
- `uv run poe start` — start the app
- `uv run poe test` — run all tests; pass a file to run one
- `uv run poe smoke` — end-to-end tests (`test/e2e/`)
- `uv run poe lint` — ruff check
- `uv run poe format` — ruff format
- `uv run poe build-exe` — build a Windows exe into `dist/`

## Architecture

- `src/main.py` — thin entrypoint and composition root. Wires CLI (`src/cli.py`), the first-run setup wizard (`src/setup_wizard.py`), an instance-local `EventBus`, the player/banlist managers, the OS process backend, the controller, auto-start and the web server. It also calls `start()`/`close()` on those objects. It resolves the **app folder** (its `settings.yaml`, `logs/`, `data/players.json`, pid files, and the session key written next to `settings.yaml`): the exe's folder when packaged, the project root from source, moved by `--app-dir`/`PALWORLD_MONITOR_APP_DIR`; the process `chdir`s there at startup so every app-owned relative path lands in it, and the path flags are resolved before that move. `banlist.txt` is the server's file: it is detected from `palserver.exePath` (native `Pal/Saved/SaveGames`, LGSM `serverfiles/Pal/Saved/SaveGames`). Logging is started by calling `configure_logging()` from `src/logging_setup.py`; it owns no log-rotation logic.
- Logging setup (`src/logging_setup.py`) — `configure_logging()` mirrors the console to a size-rotated, gzipped `palworld-monitor.log` under `<app folder>/logs`, appended across restarts, capped by the `logging.*` settings (count and age, swept at startup, on rotation, and hourly), falling back to console-only when that folder can't be written. Owns the gzip rotating handler, the log-config builder and clamped defaults, the log-level handling, and the log-dir resolution under the app folder `main.py` resolves.
- `PalWorldController` (`src/palworld_control.py`) — small application facade: start/close, start/stop server, state/snapshot access, kick, and ban queries. Kick goes to the REST client; ban, unban and the ban sync are delegated to the ban owner below, which does the REST call and the file write as one operation. It delegates lifecycle work to the supervisor and runtime.
- Ban state (`src/banlist_manager.py`) — the single owner of every ban mutation and the only writer of `banlist.txt`. `ban`/`unban` ask the REST client first and touch the file only when the server accepts; `apply_server_bans()` converges the file with the IDs a caller supplies (adds what is missing, drops entries the server no longer bans) through a temp file plus rename, re-reads the file after the rename, and restores the previous content when that check fails. It returns a `BanSyncReport` (`ok`, `added`, `removed`, `reconciled`, `reason`) and logs it. PalServer's REST API reports no ban list, so `sync_with_server()` answers "server ban list is not readable" and writes nothing, and an unban drops only the player the server released with a logged note that the file was not reconciled — the file is never rewritten from a guess. `BAN_ADDED`/`BAN_REMOVED` are published outside the file lock so a web handler cannot deadlock against the roster thread.
- Lifecycle models (`src/lifecycle/messages.py`) — `LifecycleState`, process identity/snapshot models, request/result/observation dataclasses and command types. Data only; no application imports.
- Lifecycle supervisor (`src/lifecycle/supervisor.py`) — the only writer of lifecycle, roster and auto-stop state. It owns the explicit `STOPPED`/`STARTING`/`RUNNING`/`STOPPING` state, the current server generation, a monotonic snapshot revision, and the process identity (PID plus creation time when available). `handle()`/`on_tick()` are synchronous and return outbound work requests; they never manage threads or queues. Stale or delayed observations are discarded. Startup reconciles stale PID files and persisted online players with `STOPPED`; a tracked PID is adopted only when the current scan also finds it as PalServer, and a start is guarded against an undiscovered found process. A failed stop returns to an observed `RUNNING` state and resumes polling, while a pending LGSM shutdown stays `STOPPING` until the exit is observed.
- Auto-stop policy (`src/lifecycle/auto_stop.py`) — pure deadline/freshness/revalidation decisions over a small `AutoStopState` value object. No I/O, bus, process manager, PlayerManager or controller access. The supervisor applies the returned state and decision; expiry requires a fresh empty sample.
- Lifecycle runtime (`src/lifecycle/runtime.py`) — owns four core threads: lifecycle, process detection, REST roster polling, and one shared launch/stop worker. With the dashboard enabled, a separate worker fetches PalServer version and uptime without delaying roster polling. Process changes are serialized, while detection and commands remain responsive during blocked REST or process I/O. Only the lifecycle thread writes supervisor state.
- `src/events.py` — instance-local `EventBus` (`subscribe`, `unsubscribe`, `publish`). Consumers receive committed notifications (`SERVER_STARTED`, `SERVER_STOPPED`, `SERVER_STATUS`, `LIFECYCLE_CHANGED`) and read the controller snapshot; they never drive lifecycle state themselves.
- `AutoStartManager` (`src/auto_start.py`) — listens on the Palworld game port when the committed state is `STOPPED`, releases the port when a start begins, and starts the server when a client connection attempt is detected.
- Process control (`src/process_manager.py`) — passive backends that spawn/stop/kill PalServer per OS, with a LinuxGSM variant for Linux hosts managed by LinuxGSM. They share the process models from `src/lifecycle/messages.py`, track the expected process identity with compare-and-clear, never publish lifecycle events, and own no threads. `terminate_process()` returns `True` when gone, `False` when the process is still alive, and `None` while an LGSM shutdown is pending. The runtime's detection worker observes delayed exits at the configured polling rate.
- `RestClient` (`src/api_clients.py`) — talks to the PalServer REST API for status, players, kick/ban, etc. `get_player_names()` returns `None` when REST is unavailable, distinct from a successful empty roster. `get_banned_players()` also returns `None`: the REST API has no endpoint listing bans, and the ban owner reads that as "unreadable", never as "nobody is banned".
- `WebServer` (`src/web_server.py`) — Flask dashboard. Initial page loads and SSE connections read one committed snapshot from the controller, including lifecycle, roster and PalServer telemetry. Every committed transition refreshes and broadcasts that snapshot under one lock. Revisions order SSE updates; the UI ignores older snapshots. Dashboard actions only request work: start/stop go to the controller and **Sync bans** goes to the ban owner, which reports what changed and what it could not confirm; the web layer never writes `banlist.txt`. `src/version.py` resolves Monitor version from the exact release tag or commit hash, embedded at build time for packaged releases.
- Configuration lives in `settings.yaml` inside the **app folder** (the exe's folder when packaged, the project root from source; gitignored, copy from `src/settings.yaml.example`). A settings file left in `src/` by an older install is still read, with a logged note to move it; `--settings`/`PALWORLD_MONITOR_SETTINGS` override the location. CLI flags override values. Defaults are declared in `src/settings.py` next to the schema (`DEFAULT_SECURITY_SETTINGS`, `DEFAULT_LOG_SETTINGS`); the log defaults bound disk usage on their own, so a normal install configures nothing.

## Testing

- Unit tests in `test/`, integration tests in `test/integration/`, shared fixtures in `test/conftest.py`. `uv run poe test` runs both suites.
- Integration coverage includes native process backends, LGSM, controller/runtime wiring, Flask request flows, and the dummy REST API contract. Browser tests remain in `test/e2e/`.
- Lifecycle tests use inactive controllers with fake process managers/clients, a fake monotonic clock and an injected `EventBus`; `PlayerManager`/`BanlistManager` write to `tmp_path`. They call `start()`/`close()` explicitly and do not clear global bus subscribers.
- Boundary tests: `test/test_lifecycle_supervisor.py` covers synchronous transitions/adoption/stale observations, `test/test_lifecycle_auto_stop.py` covers the pure policy, and `test/integration/test_lifecycle_runtime.py` covers blocked I/O and cleanup. `test/integration/test_palworld_control.py` keeps facade/integration coverage. `test/integration/test_process_manager.py` shares native Windows/Linux process contracts. `test/integration/test_lgsm.py` runs a stand-in LGSM script and the dummy server on Linux. `test/test_logging_setup.py` covers the log setup and the app folder: append across restarts, size rotation with gzipped backups and count/age caps, app-folder resolution from source, from the exe, and by `--app-dir`/the environment, settings-file location including the `src/` fallback note, `LOG_LEVEL`, and the console-only fallback.
- Ban ownership tests: `test/test_banlist_manager.py` covers reconciliation in both directions, an unreadable server list writing nothing, an unverifiable write being restored, and publishing outside the file lock. `test/integration/test_ban_state.py` runs the real ban owner against the dummy REST API through the facade and the dashboard: a ban lands in the file, an unban follows the server's answer, and a sync that cannot read the server's ban list reports it and leaves the file alone.
- E2E tests (`test/e2e/`) use a dummy PalServer (`test/e2e/dummy/PalServer-Dummy.py`) — no real server needed, but they are destructive: they kill any PalServer process and free ports 8211–8213. Do not run them on a machine running a real PalServer.
- Manual QA scenarios and live-server rules live in `.agents/skills/palworld-qa/`.

## Constraints

- Must run on the same host as the Palworld server (needs process spawn/kill access).
- CI runs `uv run poe lint`, `uv run poe format-check`, `uv run poe test` and `uv run poe smoke` on every OS in the matrix. There is no typecheck step.

## Commits

- Titles short and to the point; descriptions high-level, in natural language.

## References

- [Palworld REST API docs](https://docs.palworldgame.com/category/rest-api) — consult when touching `src/api_clients.py` or the dummy server.
