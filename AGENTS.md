# Palworld monitor

A Python app that manages a PalWorld dedicated server on its host: auto-starts it when a player tries to connect, auto-stops it when the server is empty, tracks players and bans, applies PalServer updates, and exposes a web dashboard for control.

Explore the codebase before making changes. Uses `uv` for dependencies and commands — always `uv run` for Python commands. See [README.md](README.md) for user-facing setup, usage, and CLI flags.

## Commands

- `uv sync` — create `.venv` and install deps
- `uv run poe start` — start the app
- `uv run poe test` — run unit and integration tests; pass a path to run a subset
- `uv run poe smoke` — end-to-end tests (`test/e2e/`)
- `uv run poe lint` — ruff check
- `uv run poe format` — ruff format
- `uv run poe build-exe` — build a Windows exe into `dist/`

## Landing Page

The public splash page lives in `docs/` (served by GitHub Pages from `main`) and showcases the app with theme-matched desktop and mobile dashboard screenshots under `docs/assets/`. It must be updated whenever the dashboard UI/UX or app version changes: refresh the `cattiva`, `sekhmet`, and `solenne` screenshots if the dashboard look or flow changes, bump version labels on every release (`pyproject.toml` / `v*` tag), and run `uv run python tools/verify_landing_page.py` and `uv run poe test` before pushing or tagging.

## Guiding Principles

- **Single ownership & unidirectional flow**: Give each stateful concern one clear owner. The lifecycle supervisor is the sole writer of lifecycle, roster, and auto-stop state; the banlist manager is the sole owner of `banlist.txt`; process backends are passive (no threads or event publishing). Consumers (web dashboard, auto-start) react to committed snapshots/events and request work through the controller — they never mutate lifecycle state or write state files directly.
- **Separate pure decisions from I/O**: Keep state transitions and policies (lifecycle supervisor, auto-stop policy) synchronous and free of I/O, threads, or queues. Execute side effects on runtime workers and feed observations back in as messages.
- **Lock discipline & minimal threads**: Never perform disk, network, or process I/O — or publish events — while holding state or file locks. Serialize state-changing process operations while keeping detection and user commands responsive during blocked I/O. Prefer reusing existing runtime workers and selector loops over spawning ad-hoc background threads.
- **Never guess when truth is unavailable**: Distinguish *unavailable/unknown* from *empty/up-to-date*. An unreachable REST API is not an empty roster; an unreadable ban list is not "nobody banned"; an unresolved build check is unknown, not "up to date". Only mutate persisted or server state from confirmed answers.
- **Guard against stale state & partial writes**: Reject stale or out-of-order observations using monotonic revisions and process identity checks so state and UI never regress. Replace app-owned state files atomically (temp file in the same directory, then replace) so failed writes never corrupt existing data.
- **Non-destructive monitor lifecycle**: The monitor manages only its own resources on exit — shutting down the monitor must leave a running PalServer untouched. Route shutdown through a single, idempotent close sequence.
- **Single-source config & clear path boundaries**: Keep one canonical `section.key` shape across `settings.yaml`, settings objects, and CLI flags. App-owned files (`settings.yaml`, logs, player data, PID/session files) live under the resolved app folder; server-owned files (like `banlist.txt`) live with the PalServer install.
- **Cross-platform by default**: Keep core logic OS-agnostic across Windows and Linux. Isolate platform-specific behavior (process control, OS signals, LinuxGSM) behind dedicated backends or capability checks, use portable path and process idioms, and handle platform-only features cleanly on unsupported OSes.
- **Quiet, informative failures**: Log state transitions and outages cleanly without flooding logs during expected downtime or repeated polls. Surface actionable errors to callers/UI rather than leaking unhandled storage or I/O exceptions.

## Codebase Map

- `src/main.py`, `src/cli.py`, `src/setup_wizard.py`, `src/shutdown.py` — composition root, CLI parsing, first-run wizard, signal handling, and app lifetime.
- `src/settings.py`, `src/logging_setup.py`, `src/atomic_write.py`, `src/version.py` — config schema/migration, rotating file logging, atomic file replacement, and app version resolution.
- `src/palworld_control.py`, `src/events.py` — controller facade and instance-local `EventBus`.
- `src/lifecycle/` — lifecycle data models (`messages.py`), pure auto-stop policy (`auto_stop.py`), synchronous state machine (`supervisor.py`), and worker runtime (`runtime.py`).
- `src/process_manager.py`, `src/api_clients.py` — OS/LinuxGSM process backends and PalServer REST API client.
- `src/player_manager.py`, `src/banlist_manager.py` — player roster persistence and ban state/file ownership.
- `src/auto_start.py`, `src/server_update.py`, `src/update_check.py` — UDP connect auto-start, SteamCMD PalServer updates, and monitor release checks.
- `src/web_server.py`, `src/auth.py`, `src/templates/`, `src/static/` — Flask dashboard, SSE streaming, auth, and rate limiting.
- `docs/` — public branding landing page (static HTML/CSS/JS and copied visual assets under `docs/assets/`).
- `tools/` — standalone developer verification helpers (e.g., `tools/verify_landing_page.py`).

## Testing

- Unit tests live in `test/`, integration tests in `test/integration/`, shared fixtures in `test/conftest.py`, and shared lifecycle fakes in `test/support/`.
- Keep unit and lifecycle tests deterministic: use injected clocks, instance-local `EventBus` instances, `tmp_path`, and the shared fakes in `test/support/` rather than sleeping, mutating global state, or duplicating fakes. Always call `start()`/`close()` explicitly when starting a controller/runtime.
- End-to-end tests in `test/e2e/` use a dummy PalServer (`test/e2e/dummy/PalServer-Dummy.py`), but they are **destructive**: they kill PalServer processes and free ports 8211–8213. Never run them on a machine running a real PalServer.
- Manual QA scenarios and live-server rules live in `.agents/skills/palworld-qa/`.

## Constraints

- Must run on the same host as the Palworld server (needs process spawn/kill access).
- CI runs `uv run poe lint`, `uv run poe format-check`, `uv run poe test`, and `uv run poe smoke` across the OS matrix. There is no typecheck step.

## References

- [Palworld REST API docs](https://docs.palworldgame.com/category/rest-api) — consult when touching `src/api_clients.py` or the dummy server.
