# Contributing to Palworld Monitor

## Development Setup

```bash
git clone https://github.com/kevinnio/palworld-monitor.git
cd palworld-monitor
uv sync
```

## Running Tests

**Unit tests** (no external dependencies):

```bash
uv run poe test
```

**Linting and formatting:**

```bash
uv run poe lint
uv run poe format
```

## Smoke Tests (E2E)

Smoke tests launch the full monitor app and exercise it against a dummy
PalServer (`test/e2e/dummy/PalServer-Dummy.py`). They do not require a real
Palworld server and are run in CI.

### Setup

The tracked `test/e2e/settings.yaml` launches the dummy server and is the only
E2E settings fixture. The suite is destructive: it kills PalServer processes
and frees ports 8211–8213. Run it only on a disposable host with no real
PalServer or unrelated service on those ports.

1. Install the Playwright browser if you have not already:

   ```bash
   uv run playwright install chromium
   ```

2. Run the smoke suite:

   ```bash
   uv run poe smoke
   ```

   To run in headed (visible browser) mode for debugging:

   ```bash
   SMOKE_HEADLESS=0 uv run poe smoke
   ```

### What the smoke tests do

- `test_autostart`: send the UDP client packet and verify the monitor spawns
  the server process.
- `test_autostop`: verify the monitor stops the server when no players are
  online.
- `test_web_ui`: log in, start/stop the server, and manage players through the
  browser.

The dummy REST API contract tests live in `test/integration/test_dummy_api.py`
and run with `uv run poe test`, not the smoke suite.

## Release QA

Before preparing a release, run `uv run poe test`, `uv run poe smoke`, and
`uv run poe build-exe`. Smoke tests must use the dummy server, with no real
PalServer or unrelated service on ports 8211–8213.

Use the manual scenarios, environment instructions, and non-destructive
live-server rules in `.agents/skills/palworld-qa/`. Never run the smoke suite
against a real PalServer. Keep run logs and credentials in a temporary
directory. Publishing still requires separate approval after QA passes.
