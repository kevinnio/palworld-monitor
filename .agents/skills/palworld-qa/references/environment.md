# QA environment

Use a disposable app instance and the dummy PalServer. The dummy exposes only
the REST API on port 8212; the monitor starts it as a normal process.

## Preconditions

Run from the project root after `uv sync`. For dummy QA, ports 8211, 8212, and
8213 must be free, and no real PalServer or other monitor may be running. The
explicit live-server variant below is the only exception. Never kill a real
server to make room for QA.

Windows checks:

```powershell
Get-NetTCPConnection -State Listen -LocalPort 8211,8212,8213 -ErrorAction SilentlyContinue |
  Select-Object LocalPort,OwningProcess
Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -like '*PalServer*' -or $_.CommandLine -like '*src.main*' } |
  Select-Object ProcessId,CommandLine
```

Linux/macOS equivalents:

```bash
ss -ltnp | grep -E ':(8211|8212|8213)\b' || true
ps aux | grep -E 'src\.main|PalServer' | grep -v grep || true
```

If a real PalServer or another monitor is present, stop and ask before doing
anything destructive. If only dummy servers remain, stop all verified instances
using the cleanup procedure below so discovery cannot adopt an old dummy.

## Temp settings

Create a temp directory and settings file, then pass that directory as
`--app-dir`. The app-owned settings, logs, player data, PID files, and session
key all stay there. Resolve absolute paths and avoid spaces because the
launcher splits `exeArguments` on whitespace.

```yaml
palserver:
  exePath: "<project>/.venv/Scripts/python.exe"   # .venv/bin/python on Linux
  exeArguments: "<project>/test/e2e/dummy/PalServer-Dummy.py"
  host: "127.0.0.1"
  port: 8211
  adminPassword: "palworld123"   # must match PalServer-Dummy.py
  useLGSM: false
  restPort: 8212
  pollingRate: 2

web:
  enabled: true
  port: 8213
  username: "admin"
  password: "<choose-a-throwaway-password>"
  controlServer: true
  showServerIP: false

autoStart:
  enabled: true

playerTracking:
  enabled: true

autoStop:
  enabled: false
  stopDelay: 5

security:
  sessionSecretKey: "qa-only-secret-key-12345678901234567890"
  sessionTimeout: 3600
  maxLoginAttempts: 5
  lockoutDuration: 300
  rateLimitEnabled: true
  rateLimitRequests: 1000
  rateLimitWindow: 60
```

Set a throwaway web password; never reuse a real account password. Apply these
variants to the base settings for matching catalog scenarios:

| Variant | Settings and setup |
|---------|--------------------|
| Base / happy path | `autoStart.enabled: true`, `autoStop.enabled: false` |
| Degraded REST | `restPort: 8299`, `autoStart.enabled: false`, `autoStop.enabled: true`; start a dummy before the monitor so it is adopted while REST is unavailable |
| Auto-stop | `autoStart.enabled: false`, `autoStop.enabled: true`, `autoStop.stopDelay: 5`; after monitor startup cleanup and initial STOPPED, start a dummy with `DUMMY_PLAYER_COUNT=0` and wait past the 30 s startup guard plus delay |
| Auto-stop disabled | `autoStart.enabled: false`, `autoStop.enabled: false`, `autoStop.stopDelay: 5`; use an empty adopted dummy and wait past guard plus delay |
| Player tracking disabled | `playerTracking.enabled: false`, `autoStart.enabled: false`, `autoStop.enabled: false`; start a dummy with players and seed `banlist.txt` next to the dummy |
| Web disabled | `web.enabled: false`, `autoStart.enabled: true`; verify through `<app-dir>/logs/palworld-monitor.log`, UDP 8211, and dummy REST 8212 instead of a dashboard |
| Legacy settings file | The base settings written in the pre-section shape: `features:` with `playerTracking: true`, `autoStart: true`, `autoStop: true`, `updateCheck: true`, and `autoStop:` carrying only `stopDelay: 5`. Scenario E51 is the run: expect one `moved:` log line per legacy key, the behavior the section form with the same values gives, and a second start that changes and logs nothing |

Expected results stay in `qa-checklist.md`; do not treat a variant setup alone
as a pass.

## Start the app and dummy

Windows:

```powershell
$app = Start-Process -FilePath "<project>\.venv\Scripts\python.exe" `
  -ArgumentList "-m","src.main","--app-dir","<temp>" -WorkingDirectory "<project>" `
  -WindowStyle Hidden -PassThru
$app.Id
```

Linux/macOS:

```bash
.venv/bin/python -m src.main --app-dir <temp> &
echo $!
```

For dashboard variants, wait for `http://localhost:8213/login` to answer, open
the chosen browser, and log in with the temp web credentials. For adoption or
degraded runs, start the dummy manually first.

Windows dummy launch (`DUMMY_PLAYER_COUNT` omitted means three players):

```powershell
$env:DUMMY_PLAYER_COUNT = "0"
Start-Process -FilePath "<project>\.venv\Scripts\python.exe" `
  -ArgumentList "test/e2e/dummy/PalServer-Dummy.py" `
  -WorkingDirectory "<project>" -WindowStyle Hidden -PassThru
```

Linux/macOS:

```bash
DUMMY_PLAYER_COUNT=0 .venv/bin/python test/e2e/dummy/PalServer-Dummy.py &
echo $!
```

On Windows the venv `python.exe` shim spawns a real uv-python child. Two
`PalServer-Dummy.py` processes mean one server, not a duplicate.

## Reading the dashboard

The tab a QA run opens is a background tab, and a browser can throttle or
freeze a page it is not showing: its DOM then stops tracking the server and
reads as a state that already ended. Judge transitions from a page you loaded
for that check — reload, then snapshot, and use a text wait for the state the
transition produces (for example the auto-stop countdown
`Auto-stopping in`, then `Start Server` for the stopped state). A snapshot that
keeps reporting the same "Last updated" time is the page, not the app: confirm
against `<app-dir>/logs/palworld-monitor.log` before calling it a failure.

## Browser dialogs

Kick, ban, unban, and stop open the in-page `<dialog id="confirmDialog">`, not
`window.confirm()`. Click `#confirmOkBtn` to confirm or `#confirmCancelBtn` /
Escape to cancel. Moderation results appear in dismissible inline feedback
banners. Alternatively, use the page's fetch/API path with the CSRF token from
`meta[name="csrf-token"]` and inspect the returned snapshot.

## Live server (non-destructive only)

Use the built app against the real server's REST port with `autoStart` and
`autoStop` false, a throwaway web password, and a temp `--app-dir`. Run only
H1, E1, E8, E9, and E20, plus read-only status and banned-ID checks. E20 must
use an agreed synthetic ID: confirm REST 200 and that the native
`Pal/Saved/SaveGames/banlist.txt` gains then loses only that ID.

Never run start/stop, crash, auto-stop, REST-unavailable, or server-restart
scenarios against a live server. E18 and E19 require disposable banlists and
are forbidden there. Stop only the owned monitor afterward, remove the test
ban, and leave the real server, players, and pre-existing bans untouched.

## Cleanup

Clean up even if a scenario fails or the run is interrupted:

1. Stop the QA monitor first using its recorded PID and verified children. Do
   not stop another monitor by matching every `src.main` command.
2. Stop **all remaining verified dummy servers**, including earlier leftovers
   and Windows launcher shims/children. Match only the exact
   `PalServer-Dummy.py` script argument or an exact temporary wrapper recorded
   during this run. Never kill all Python processes or match `PalServer`
   broadly.
3. Terminate verified processes, wait for exit, and kill only verified
   survivors. Rescan afterward; stopping one parent or deleting a PID file is
   not cleanup.
4. Confirm no dummy processes or QA-owned TCP/UDP listeners remain on 8211,
   8212, or 8213. Leave unrelated port owners alone and report cleanup failures.

After stopping the QA monitor, this script performs the exact-process dummy
cleanup. Add any temporary dummy wrapper's absolute path to `wrapper_paths`:

```python
import os
from pathlib import Path

import psutil

wrapper_paths = set()
wrapper_paths = {os.path.normcase(os.path.abspath(p)) for p in wrapper_paths}

def is_dummy(process):
    try:
        args = process.cmdline()
        return any(
            Path(arg).name.casefold() == "palserver-dummy.py"
            or os.path.normcase(os.path.abspath(arg)) in wrapper_paths
            for arg in args[1:]
        )
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False

targets = [p for p in psutil.process_iter() if is_dummy(p)]
print("Stopping verified dummy PIDs:", [p.pid for p in targets])
for process in targets:
    try:
        process.terminate()
    except psutil.NoSuchProcess:
        pass
_, survivors = psutil.wait_procs(targets, timeout=5)
for process in survivors:
    if is_dummy(process):
        process.kill()
psutil.wait_procs(survivors, timeout=5)
remaining = [p.pid for p in psutil.process_iter() if is_dummy(p)]
assert not remaining, f"Dummy servers still running: {remaining}"
```

Remove only artifacts created by this run. With `--app-dir <temp>`, deleting
that temp folder removes its settings, logs, player data, session key, and PID
files. Also remove the dummy's own banlist at `.venv/Scripts/banlist.txt`
(`.venv/bin/banlist.txt` on Linux/macOS) or the configured banlist path. Close
only the browser tab you opened.
