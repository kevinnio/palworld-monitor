# Palworld Monitor QA catalog

Living catalog of reusable scenarios, not run results. Update it before testing
changed behavior, then record local verification with
`scripts/qa_delta.py --mark-verified`. Keep IDs stable and use the next free H/E
number for new scenarios.

## Baseline happy path

Run these every QA pass. Expected results are requirements, not observations.

| ID | Scenario | Steps | Expected |
|----|----------|-------|----------|
| H1 | Login and dashboard load | Open `/login`; enter QA credentials | Login redirects to `/`; dashboard renders; no console error |
| H2 | Initial stopped state | Load `/` with no server | Status Offline; Start visible; Stop hidden; player list shows no online players |
| H3 | Start from the dashboard | Click Start Server | Starting appears, then Online; dummy roster appears; Stop visible, Start hidden |
| H4 | Committed snapshot | Call getStatus twice via the page | `state` is RUNNING; `playerData` is `ok`; `revision` is monotonic; players match the dashboard |
| H5 | Kick a player | Kick TestPlayer1 | Inline success message; player becomes offline; other players stay online |
| H6 | Ban a player | Ban TestPlayer2 | Inline success message; row shows Banned and Unban; banned list contains the ID |
| H7 | Unban a player | Unban TestPlayer2 | Inline success message; row returns to offline/normal actions; banned list no longer contains the ID |
| H8 | Stop from the dashboard | Click Stop Server | Stopping appears, then Offline; tracked players are offline; Start visible, Stop hidden |
| H9 | Restart | Start again after stop | STARTING then RUNNING; fresh roster; no ghost players from the previous generation |
| H10 | Auto-stop notice visibility | Run once with autoStop disabled, once enabled with a readable roster, and once enabled with REST unreachable | Disabled: no notice. Enabled + RUNNING + readable roster: notice visible with formatted delay and live countdown when empty. Enabled + REST unreachable: no countdown and no notice, since an empty sample cannot be confirmed. Enabled + STARTING/STOPPING/STOPPED: hidden |

## Edge cases: lifecycle and process

| ID | Scenario | Steps | Expected |
|----|----------|-------|----------|
| E1 | Start while already running | Start a second time via `/action` | Response stays RUNNING; no second PalServer process |
| E2 | Stop while already stopped | Stop a second time via `/action` | Response stays STOPPED; HTTP 200; no error state |
| E4 | External crash | Kill the dummy process while RUNNING; on Linux include an exited child that has not yet been reaped | Dashboard goes OFF; players offline; auto-start listener re-arms; a zombie is not considered a running server or adopted as a replacement |
| E11 | Rapid start/stop | Start, then stop as soon as RUNNING; start again after cooldown | Transitions remain ordered; no duplicate process; no stuck STARTING/STOPPING |
| E12 | Failed stop recovery | Use a fake/forced termination failure or LGSM pending path if available | Failed stop returns to RUNNING and polling resumes; pending LGSM remains STOPPING until exit |
| E13 | Lean worker set | Inspect runtime threads with and without the dashboard enabled | In production (`run_app()`), `MainThread` runs the lifecycle loop inline (no `palworld-lifecycle` thread); `palworld-detection` handles process scans and the embedded auto-start UDP selector (no auto-start listener thread); `palworld-poll` handles REST roster polling; `palworld-process` serializes launches/stops/scans/roster writes/updates; one optional `palworld-aux` thread shares telemetry, the startup release check, periodic build checks, and hourly log backup sweeps (no `palworld-telemetry`, `server-update-check`, `update-check`, or `palworld-log-sweep` threads); and the in-process rate limiter spawns no `threading.Timer` threads |
| E15 | Blocked REST does not block control or detection | Inject a blocked REST poll; stop or crash the dummy before it returns | STOPPING/STOPPED commits remain responsive; late roster cannot revive players or regress state |
| E21 | Startup adoption with stale state | Leave a dummy running, plus a PID file naming a dead PID and persisted online players; start the monitor | Adopts the live dummy as RUNNING without launching a second process; stale PID and ghost roster are cleared |
| E34 | Slow player file does not block the app | Run the app with the player-file write held (inject a blocked write); while it is held open the dashboard, request `/status`, and start or stop the server | Dashboard and `/status` keep showing the in-memory roster; start/stop are accepted and reach their states; the app stops cleanly and the newest committed roster is on disk in `data/players.json` |

## Edge cases: auto-start, auto-stop, and REST

| ID | Scenario | Steps | Expected |
|----|----------|-------|----------|
| E3 | UDP probe starts the server | With the app STOPPED, send `09 08 00` to UDP 8211 | Server starts; dashboard goes RUNNING |
| E5 | REST unavailable, process alive | Make REST unavailable with a running dummy; enable auto-stop and wait past guard+delay; watch the dashboard the whole time | State stays RUNNING; `playerData=unavailable`; last-known roster preserved with an unavailable warning, not replaced by an authoritative empty roster; no auto-stop; the auto-stop notice never shows a countdown to a stop that cannot be decided, so it stays hidden while the roster is unreadable |
| E6 | Empty roster auto-stops | After monitor startup cleanup, launch a dummy with `DUMMY_PLAYER_COUNT=0`; confirm it is alive and RUNNING with a healthy empty roster; wait past guard+delay without sending stop | Committed states progress through STOPPING to STOPPED; the owned dummy exits only after the startup guard; a setup kill or crash cannot count as a pass |
| E14 | Listener re-arms without leaking | Repeat UDP start, dashboard stop, and UDP start after cooldown | One listener while STOPPED; none while RUNNING; starts succeed without duplicate listeners or processes |
| E22 | Auto-start disabled never binds the game port | Variant `autoStart: false`; with the app STOPPED, confirm nothing listens on UDP 8211; send `09 08 00` to UDP 8211 | No server process starts; state stays STOPPED; the probe fails instead of starting anything; no auto-start listener on 8211 |
| E23 | Auto-stop disabled keeps an empty server up | Variant `autoStop: false`, `stopDelay: 5`; start a dummy with `DUMMY_PLAYER_COUNT=0`; let the monitor adopt it as RUNNING; wait past the 30 s startup guard + delay + several polls without sending stop | State stays RUNNING; no STOPPING transition; the dummy is still alive; the auto-stop notice stays hidden (H10); stopping it from the dashboard still works |

## Edge cases: players and bans

| ID | Scenario | Steps | Expected |
|----|----------|-------|----------|
| E10 | Ban persists across reload | Ban a player, reload `/` | Banned player still shows Banned/Unban after reload |
| E17 | Ban state across open dashboards | Open two authenticated dashboards; ban a tracked player in one, then unban from the other | Both dashboards show Banned/Unban after the ban and normal offline actions after unban without a reload; `/banned` agrees |
| E18 | Native pair entries | Seed a disposable banlist with `steam_id,player_uid` entries and comments; ban, reload, unban one entry | One row per Steam ID; unban removes only the target entry; unrelated pairs and comments stay intact |
| E19 | Rejected and failed moderation | Submit an invalid ID through the page fetch path; cancel a confirmation; make REST fail or the banlist unreadable | Invalid IDs get HTTP 400 before the API call; cancel sends nothing; failure shows inline feedback and keeps the last known or unknown ban state without a monitor file rewrite |
| E20 | Live PalServer moderation | With a real PalServer running and auto-stop disabled, ban then unban an agreed synthetic ID through the built app | REST returns 200; the native `Pal/Saved/SaveGames/banlist.txt` gains then loses only that ID; pre-existing bans and players are untouched; the server keeps running |
| E24 | Player tracking disabled | Variant `playerTracking: false`; seed `banlist.txt` next to the dummy; start a dummy reporting players; open `/`; check `/banned`; ban one live ID through the page fetch path | `playerData=ok` but `players` stays empty and `playerCount` is 0 while the server reports players; the only rows are the seeded banlist IDs, shown by Steam ID with Unban; `data/players.json` holds no players; `/banned` lists the seed; the ban succeeds and the banlist gains the ID |
| E50 | Ban and unban follow the server | With the server reachable, ban a tracked player, then unban it on a server that lists no bans; read `banlist.txt` and the log | Each mutation happens only after its REST call is accepted and the log names the Steam ID; PalServer updates its own file and the monitor never replaces it; a rejected REST call leaves the file untouched |

## Edge cases: web, auth, and telemetry

| ID | Scenario | Steps | Expected |
|----|----------|-------|----------|
| E7 | Stale snapshot ignored | Apply an older revision snapshot in page JS | Dashboard does not regress; no stale player appears |
| E8 | Invalid login | One wrong password attempt | Error shown; session not created; do not exceed the lockout limit |
| E9 | Logout | Click Logout | Redirected to login; protected page requires login again |
| E25 | Web UI disabled runs headless | Variant `web.enabled: false`, `autoStart: true`; start the app; request `http://localhost:8213/`; send `09 08 00` to UDP 8211; read `<app-dir>/logs/palworld-monitor.log`; stop with Ctrl-C | Port 8213 refuses connections; no "Web admin UI" link and no "Web server start" line, but a "monitoring headless" line appears and the process keeps running; the UDP probe is received and starts the server (log reaches RUNNING); Ctrl-C logs "Stopping Palworld Monitor.", releases the game port and exits without a traceback |
| E26 | Phone and desktop layouts | Open login and a populated dashboard at 320–390 px and at desktop width; include a long player name and a ban-only Steam ID | Login and dashboard fit without sideways scrolling; mobile roster cards retain visible labels and reachable moderation controls; desktop shows a table beside server details |
| E27 | Shared Appearance menu (mode and Pal themes) | Open `#themeMenuButton` (`#themeMenu` Appearance dialog); switch Mode between System, Dark, and Light and cycle through all 8 Pal themes with arrow keys/clicks; navigate between `/login` and `/`, reload, and change OS appearance | Both radiogroups maintain roving `tabindex` (`0` on the checked option, `-1` on others) and `aria-checked`; `theme` and `palette` cookies persist across reload and `/login`; System follows device appearance; selecting a Pal theme updates swatches, swaps the mascot image, and updates the landscape tint |
| E28 | Connection indicator and roster focus | Focus a moderation button and receive a fresh snapshot; interrupt and restore the stream | Focus stays on the equivalent button if still present; connection indicator reports loss and returns to Connected on a valid snapshot |
| E29 | Server details for the current run | Check the dashboard on a stopped server, then start, wait for REST, and restart | PalServer name (hero) and version come from `/info` and uptime from `/metrics`; uptime renders formatted without raw-seconds SSR flash and ticks live; a new run starts with all unset, independent of the monitor version or player count |
| E30 | Monitor version | Open builds from a tagged and an untagged commit without Git on the host | Monitor version shows the build's exact release tag, otherwise its short commit hash |
| E31 | Bug report links | Inspect Report a bug on login and under Server details; check the README and the issue template | Both app links target the repository's `bug_report.yml` form in a new tab and send only the monitor version when known; the README links to the same form without a version; the form makes diagnostics optional and warns that reports are public |
| E32 | Confirmation modal, busy states, and feedback banners | Trigger Stop Server, Kick, Ban, and Unban; cancel once and confirm once | Styled `#confirmDialog` opens (no native `window.confirm`); Cancel/Escape sends no request; Confirm shows busy button state/spinner and tone-styled dismissible feedback banner (success auto-dismisses) |
| E33 | Roster filtering, search, copy buttons, and game address | Filter by All/Online/Offline/Banned, search by name or Steam ID, copy a Steam ID, and reveal then copy the Game address (when `showServerIP: true`) | Chips filter rows accurately; search filters by name or Steam ID; Game address starts hidden behind an eye button that reveals the Palworld game port (not web port) and turns into the copy button; copy buttons show temporary copied feedback |
| E58 | Monitor release notice card and dialog | With `updateCheck.enabled: true`, check the dashboard when no newer release exists, when a newer release exists (or via a simulated/older version), and with `updateCheck.enabled: false`; open and close `#releaseNotesDialog` | No card appears when up to date or disabled (no "up to date" card). When newer: `#monitorUpdateCard` shows `Version <latest> is available.` and `View release`; clicking opens `#releaseNotesDialog` with parsed plain-text release notes in a scrollable region and a GitHub-only download link for the matching platform (or release page fallback); close button or Escape dismisses it cleanly |
| E59 | Collapsible offline rows and roster scaling | With both online and offline players present, view `All`, click the offline summary toggle (`N offline, show`), receive a fresh snapshot, search for an offline player, and switch to `Offline` | Under `All`, offline rows start collapsed behind `N offline, show`; clicking toggles to `N offline, hide` (`aria-expanded="true"`) and stays expanded across snapshot updates without losing focus; searching auto-expands matching offline rows with a non-interactive `N offline match(es)` summary; `Offline` shows offline rows directly |
| E60 | Dashboard loads as ES modules | Load `/login` and `/`, then open the theme menu, start and stop the server, kick, ban and unban a player, filter the roster, and reload `/` while watching network requests and the browser console | Both pages request `/static/js/main.js` as `type="module"` and never `/static/script.js`; every imported module under `/static/js/` responds 200 with a JavaScript content type; no console errors, uncaught exceptions or failed static requests; the inline Start/Stop/Refresh handlers resolve through the two exposed browser globals and every dashboard control behaves as before the split |

## Edge cases: shutdown, settings, logging, and stored files

| ID | Scenario | Steps | Expected |
|----|----------|-------|----------|
| E35 | Monitor stops cleanly on a stop signal | Start with the dashboard open, then ask the OS to stop the process: `kill` or `systemctl stop` (SIGTERM) and Ctrl-C (SIGINT) on Linux; Ctrl-C and Ctrl-Break on Windows from an attached console; repeat with the dashboard disabled | The log names the received signal and stops the monitor; the close sequence runs once, web server first, then the auto-start listener, then the controller; the process exits 0 with no traceback and no thread left running, and the listening port is released; with the dashboard off the same sequence runs. The handler only sets the event the app waits on, so a signal also works when it arrives while the process is starting up |
| E36 | Game server outlives the monitor | Start the server, then stop the monitor with a signal while the state is RUNNING | The PalServer keeps running: its process and REST port stay open after the monitor exits and the monitor logs no stop command for it |
| E37 | Second signal during shutdown is ignored | Send the stop signal again while the close sequence is running | Exactly one close sequence in the log; no second shutdown and no traceback; exit stays 0 |
| E38 | Ignored settings key with a nearer spelling | Add `palserver.stopDelay` and a `palserver.pollingRat` typo to the temp `settings.yaml`; start the app and read the log | One `Ignoring settings key '<path>': its value is not used. Did you mean '<name>'?` warning per key naming the setting that is used; startup is not fatal; the values under `autoStop:` and `palserver.pollingRate` take effect |
| E39 | Unknown key and unknown section | Add a key the schema does not name inside `palserver:` and a top-level section the app does not use; start the app | Each is reported as `its value is not used.` with no suggestion; startup continues and the dashboard works normally |
| E40 | Settings the first-run wizard wrote | Run the wizard in a fresh app folder, then start the app on the file it wrote | No ignored-key warning for the keys the wizard writes, including `security.sessionSecretKey`; the app starts on those settings |
| E41 | Older settings file left in `src/` | Keep a `settings.yaml` in `src/` with none in the app folder; start the app | It is read and a logged note names the file and where it belongs; its values apply |
| E42 | App folder moved by flag | Start with `--app-dir <path>`, then with `PALWORLD_MONITOR_APP_DIR`, using a path containing a space and a non-ASCII character | The startup log's "App folder" line names the requested folder; `settings.yaml`, `logs/`, `data/`, pid files, and the session key stay inside it |
| E43 | Log mirrors the console and appends across restarts | Run the app with the dashboard, stop it, start it again, and read `<app-dir>/logs/palworld-monitor.log` | The file contains the lines the console showed; the second run's startup lines follow the first run's shutdown line with nothing truncated |
| E44 | Size rotation with compressed backups and caps | Set a small `logging.maxSize` (for example `1 KB`) with `logging.backupCount: 3`; generate volume with `LOG_LEVEL=DEBUG` and dashboard traffic | The active file stays near the cap; `.gz` backups appear in `<app-dir>/logs` and never exceed the configured count; logging continues after each rotation |
| E45 | `LOG_LEVEL` controls file verbosity | Start with `LOG_LEVEL=DEBUG`, open the dashboard, start and stop the server, then repeat without it | Debug lines (events, REST, lifecycle) are in the file at DEBUG and absent by default; info and above appear in both |
| E46 | Roster file is replaced whole | Run with players, stop the server, inspect `<app-dir>/data/` | `players.json` is complete valid JSON matching the last committed roster, with no temp file left beside it |
| E47 | Sync Bans stays hidden when unsupported and reports failure if invoked | With a server whose REST API lists no bans, inspect Server details on `/`, then post `action=syncBans` to `/action` through the page fetch path; then, in a test-only client that reports `supports_ban_list = True`, load `/` again | With the shipped client no Sync Bans button is rendered, since it is gated on the client's capability alone (not on `web.controlServer`); a capable client renders it; the `/action` response reports the server's ban list is not readable and that nothing was synchronized; `banlist.txt` is unchanged; the log records the same reason |
| E51 | Older settings file is moved into its sections on start | Write `<app-dir>/settings.yaml` in the pre-section shape: a `features:` block with `playerTracking: true`, `autoStart: true`, `autoStop: true`, `updateCheck: true`, and a top-level `autoStop:` carrying only `stopDelay: 5`; start the app and read the log, open the dashboard, start a dummy and let it auto-stop, then start the app again on the same file and read the log and the file | The first start logs one `moved: <old> -> <new>` warning per legacy key (`moved: features.autoStart -> autoStart.enabled`, the same for `autoStop`, `playerTracking`, `updateCheck`) and no `Ignoring settings key` line for them; every value applies, so the dashboard renders, a connect starts the server, and an empty server stops after 5 s — the same behavior the equivalent file written in the current section layout gives; `settings.yaml` now holds each feature as its own section with `enabled:` and `stopDelay: 5` untouched under `autoStop:`; the second start logs no `moved:` line and leaves the file as the first start wrote it |

## Edge cases: web display options

| ID | Scenario | Steps | Expected |
|----|----------|-------|----------|
| E48 | Game address hidden | Variant `web.showServerIP: false`; open the dashboard with the server running | Server details shows no game address and no copy control; the remaining rows render as before |
| E49 | Roster after a restart with the server stopped | Run with players, stop the server, stop and start the monitor, open `/` | Players appear as offline with their last-seen time and no player is shown online; the server state is STOPPED and Start is offered |

## Edge cases: PalServer build updates

| ID | Scenario | Steps | Expected |
|----|----------|-------|----------|
| E52 | Build verdict on the dashboard | With `serverUpdate` enabled and `serverUpdate.steamcmdPath` set to a working steamcmd, open the dashboard while the check runs, when up to date, with a newer build available, with the installed build unreadable, and with the network cut so every check fails; then repeat with `steamcmdPath` left blank, as a default install has it | The card stays hidden while checking and when up to date (matching `#monitorUpdateCard`); a newer build shows `Installed build <installed> — build <latest> is available.` (or `Build <latest> is available.` when the installed build is unknown) with an Update Server button; an unreadable installed build shows `Installed build unreadable — the newest build is <latest>.` and still offers the button; a failed check reads `The build check failed.` and offers no button, never claiming the server is up to date; with no `steamcmdPath` configured the same verdicts are written but the Update Server button is never rendered, so a default install offers no press |
| E53 | Update applied from a stopped server | With the server stopped and an update available, press Update Server; watch the card while the download runs, and attempt Start once during the download (the control is not offered; a forced request is refused) | steamcmd runs on the monitor's process worker (no new thread) against the folder that already holds `PalServer.exe`/`PalServer.sh` — `steamapps\common\PalServer` for a Steam-client install, the instance's `serverfiles` under LGSM — so no second copy of the server appears beside the live one; the server stays stopped through the whole download, Start is not offered while it runs and a forced start request is refused and logged — the dashboard answers it with "The server cannot start while a PalServer build update is running." instead of leaving the operator with a cleared banner — and a PalServer that appears externally is left untracked rather than adopted, so the run's progress is not discarded; the server is re-checked afterwards, reporting the new build and dropping the button; the card follows the bytes SteamCMD stages in `<install>/steamapps/downloading/2394010` even though a real steamcmd prints nothing until it exits — an install whose appmanifest exists anywhere near the folder (Steam client and LGSM included) shows the indeterminate bar with bytes so far and elapsed time instead of a made-up percentage, a fresh install with a known full size shows a percentage that rises with the staged folder, a stalled download keeps that text and never reaches a completed bar, and neither a staged sample nor a console line ever shows 100 % — progress clears only when steamcmd's success line lands |
| E54 | Update queued while the server runs | With players online, press Update Server, then let the server stop (auto-stop or manually) | The press is answered `Update queued: it runs when the server next stops, without starting it again.` and the card reads `Update queued — it runs when the server stops.`; no steamcmd process starts while running; the queued update fires on the stop whoever made it, the queue turning into a download is announced on the stream (the card leaves "queued" without waiting for steamcmd's first line), one save is attempted before the download and a save that does not confirm is logged and skipped; after the download the server stays down — auto-start brings it back on the next connection |
| E55 | Auto-update on the next stop | With `serverUpdate.steamcmdPath` set to a working steamcmd, leave `serverUpdate.autoUpdateOnStop` at its default (off) and let a check detect an update on a running server, then stop the server; then turn the setting on, let a check detect one, and stop again; finally, blank `steamcmdPath` and try to turn the setting on | With the default off, nothing is armed — a detection logs nothing and the card keeps the Update Server button — and the button waits for a press; with the setting on, detection logs `A PalServer build update was detected and queued…` and arms the queue, which runs on the stop; the server is not started again afterwards in either run; `autoUpdateOnStop` is refused at settings validation with `serverUpdate.autoUpdateOnStop requires serverUpdate.steamcmdPath` when `steamcmdPath` is blank, so the automatic run is only reachable with steamcmd configured |
| E56 | Auto-start released for the queue | Arm an update while the server is stopped and the auto-start listener is armed; a player attempts to connect during the queued/running window, and attempt Start while the download runs (the control is not offered; a forced request is refused) | The auto-start listener releases the game port for the queue's whole life, so a connection does not start the server mid-download; a late, older update event cannot re-arm the listener early; Start is not offered during the download and a forced request is refused with the dashboard message "The server cannot start while a PalServer build update is running." and the server stays stopped; once the queue is spent and the server is down the listener re-arms and the next connection starts the server |
| E57 | Failure is explainable and retried with validation | Point `steamcmdPath` at a binary that fails (or drop the network mid-download), press Update Server, then press it again; repeat on a server that was already stopped | The card keeps an error line naming the failure (`steamcmd exited with code 3`) and the log warns; a `steamcmdPath` that does not exist is refused at settings validation, before anything runs, naming the path; `autoUpdateOnStop` without a `steamcmdPath` is refused there too and the Update button is not offered; the retry runs steamcmd with `validate`; when the update follows a running server's stop, one world save is attempted before the download and its outcome is logged — a save that does not confirm does not stop the update — while an update applied to a server that was already stopped saves nothing |

## Architecture regression scenarios

| ID | Scenario | Steps | Expected |
|----|----------|-------|----------|
| E61 | Failed process discovery fails closed | Inject a process-scan failure while STOPPED; request Start and send a UDP probe | No launch or adoption occurs, state stays STOPPED, the game-port listener stays disarmed, and the failure is logged |
| E62 | Unreadable banlist remains unknown | Use an unreadable disposable banlist or no configured banlist path; open the dashboard and request `/banned` | `banlistAvailable` is false and `banned_players` is null; no banned-only rows or actions appear; `/banned` reports failure rather than an empty list |
| E63 | Shutdown roster writes stay ordered | Hold an older player-file write, commit a newer roster during close, and inspect `data/players.json` | The newest committed roster is valid JSON, an older write cannot overwrite it, and no temporary file remains |
| E64 | Server-side banlist append survives | Seed comments and native pair entries, append a server-owned entry between read and REST mutation, then ban and unban | Unrelated entries and comments remain; the monitor never replaces the file and only PalServer changes the target entry |
| E65 | Login redirect is local-only | Log in with external, scheme-relative, backslash and relative redirect targets, then with a local path | External targets redirect to `/`; a local path is preserved |
| E66 | Disabled server controls are enforced | Set `web.controlServer` false; inspect the UI and POST start/stop actions | Start/stop controls are hidden, the endpoint returns `success=false`, and no process or lifecycle state changes |
| E67 | App-owned state replacement is atomic | Interrupt settings, session-key, PID and roster writes with existing files | The previous valid file remains or the new complete file appears; no temporary file remains; the monitor does not rewrite server-owned INI or banlist files |
| E68 | Concurrent login failures are counted | Send concurrent failed logins from one IP around the configured lockout threshold | No increments are lost, lockout occurs at the threshold, and a successful login clears only that IP |

## Required cleanup

Run E16 after every QA pass, including failed or interrupted runs, using the
exact-process procedure in `environment.md`.

| ID | Scenario | Steps | Expected |
|----|----------|-------|----------|
| E16 | No dummy servers left behind | Stop the owned monitor and all verified dummy processes, including pre-existing leftovers and launcher children; rescan processes and ports | Zero dummy processes; no QA-owned TCP/UDP listeners; unrelated processes untouched |

## Change-sensitive selection

`scripts/qa_delta.py` is the single map from changed paths to scenario IDs. Run
it before each pass and keep its `AREAS` mapping current when adding scenarios
or moving product files. Docs-only and QA-tooling changes need an instruction
review but no new browser scenario by default.

## Automated coverage index

These are existing assertions, not run results. Automated checks support but do
not replace the visible results and manual actions in the scenarios above.

| Scenarios | Existing automated support |
|-----------|----------------------------|
| H1, E8, E9 | Unit auth/rate-limiter rules (`test/test_auth.py`); integration login/failure/logout/rate-limit/no-timer/SSE-close routes (`test/integration/test_web_request.py`); E2E browser login and dashboard rendering |
| H2, H3, H8, E1, E2 | Unit transitions/guards; integration controller/process/route behavior; E2E browser start/stop |
| H4, E7 | Unit snapshots/revision ordering; integration payloads; auto-stop E2E reads committed SSE states |
| H5–H7, E10 | Unit API calls/ban storage; integration action routes and dummy API; E2E browser kick/ban/unban |
| H9, E4, E11, E14 | Unit listener behavior and zombie rejection; integration restarts, process replacement, stale generations, thread cleanup, and an unreaped Linux child |
| H10 | Integration initial HTML checks when stopped, running, auto-stop disabled, and when the roster is unreadable (notice hidden, no countdown) |
| E3 | Unit packet/listener behavior; E2E sends a real UDP packet and checks process discovery |
| E5, E15 | Unit REST failure/policy rules; integration blocked I/O, roster preservation, and late-response rejection |
| E6 | Unit deadline/freshness policy; integration revalidation; E2E healthy empty roster, startup guard, STOPPING/STOPPED, and confirmed exit |
| E12, E13 | Unit stop/state contracts; integration consolidated runtime threads (`palworld-aux`, embedded auto-start selector, inline `MainThread` lifecycle, immediate detection wake on close), failed stops, and delayed LGSM stand-in shutdown |
| E16 | Integration fixtures clean up owned processes; E2E fixtures perform cleanup |
| E21 | Unit and integration startup reconciliation, adoption, stale PID, and persisted roster coverage |
| E34 | Unit start-path process scan and deferred roster-persist requests; integration blocked roster I/O keeps snapshot reads, commands, and `close()` responsive |
| E22–E25 | Unit feature-flag wiring, headless keep-alive/Ctrl-C, auto-stop-disabled idle, and tracking-disabled roster drop |
| E26–E28, E32–E33, E59 | Integration template assertions for themes, dialogs, copy controls, and game address; E2E `test/e2e/test_roster_ui.py` covers collapsible offline rows, search, filtering, and scroll/focus preservation; interactive layout, focus, stream, and feedback remain manual |
| E60 | Integration `test/integration/test_web_request.py` checks the module entry tag on both pages, import graph resolution and acyclicity, static serving of every module, and `node --check` syntax; the browser loading, console, and inline-handler behavior remain manual |
| E58 | Unit `test/test_update_check.py` covers version comparison, note block parsing, asset choice, and GitHub URL filtering; integration `test/integration/test_monitor_update.py` covers aux-worker scheduling, SSE publication, and SSR/snapshot dialog rendering |
| E29 | Unit telemetry generation/reset and API parsing; integration telemetry worker and server-detail rendering |
| E30 | Unit exact-tag, commit-hash, packaged-version, and no-Git resolution |
| E31 | Integration bug-report URL construction and version-only prefill |
| E35-E37 | Integration `test/integration/test_graceful_shutdown.py`: the handler only wakes the park, the close sequence runs once (from a signal and when the dashboard stops), `run_app()` returns normally, the controller threads are joined, a running PalServer is left alone, a signal before the park still closes, a signal during shutdown is ignored, repeated signals are bounded, and the dashboard's listener starts and releases its port |
| E38–E40 | Unit `test/test_settings.py` for ignored-key warnings with and without suggestions and for defaults; `test/test_setup_wizard.py` for the keys the wizard writes |
| E51 | Unit `test/test_settings.py` for the in-place layout upgrade: one `moved:` line per legacy key, the values applied at their section paths, a partly-moved file moving only what is left, a legacy key superseded by a value already at the current path, a second load that changes and logs nothing, and an unwritable file applying the values as a warning |
| E41–E42 | Unit `test/test_logging_setup.py` for app-folder resolution from source, from the exe, and by `--app-dir` and the environment, settings-file location including the `src/` fallback note |
| E43–E45 | Unit `test/test_logging_setup.py` for append across restarts, size rotation with gzipped backups, count and age caps, lazy/on-demand `sweep_log_backups()` with no sweep thread, and `LOG_LEVEL` |
| E46 | Unit `test/test_player_manager.py` for a save leaving no temp file behind and a process stopped mid-write leaving the previous roster readable |
| E47, E50 | Unit `test/test_banlist_manager.py` and integration `test/integration/test_ban_state.py` for an unreadable server ban list writing nothing and reporting it, server-first ban and unban, an unverifiable write being restored, a ban keeping a line the server appended, a storage failure reported as `False`, and the Sync Bans button rendering for a capable client and not otherwise |
| E48 | Integration `test/integration/test_web_request.py` renders the game address only when the setting is on; the hidden layout is checked in the browser |
| E49 | Unit and integration startup reconciliation of a persisted roster with `STOPPED`; the restarted dashboard is checked in the browser |
| E52–E57 | Unit `test/test_server_update.py` for the mirror, app_info and appmanifest parsers, the verdict rules, the installed build read from the configured `installDir` first, progress-line parsing (including the `Update state` shape with raw byte counts), and the steamcmd stand-in runs (including a failed exit, an unconfirmed clean exit, a full-volume `0x202`, deduped repeat lines, and a validation retry); integration `test/integration/test_server_update.py` for applying through the runtime worker, the queue-until-stop rule, `installDir` used verbatim, the non-fatal pre-stop save and its ordering, progress over SSE, the dashboard card renderings, and the auto-start release/re-arm; unit `test/test_lifecycle_supervisor.py` for every update observation answering `handle()` with a list and for the stop that fires a queued update announcing it |

Test locations and commands:

- Unit tests: `test/test_*.py`; external services are generally mocked, although
  some tests use real files, sockets, or threads.
- Integration tests: `test/integration/`; run with `uv run poe test
  test/integration`. Includes native process launches, a Linux-only LGSM
  stand-in, dummy REST contracts, controller/runtime wiring, and Flask flows.
- E2E tests: `test/e2e/`; run with `uv run poe smoke` only when explicitly
  requested and after the environment safety checks. Includes Playwright login,
  start/stop, kick/ban/unban, UDP auto-start, and empty-server auto-stop.
- `uv run poe test` runs unit and integration tests together. CI runs that
  command and the E2E suite on Windows and Ubuntu.

## Platform coverage and limits

- Browser E2E scenarios run on Windows and Linux. Diagnose timing failures with
  bounded condition waits, not a blanket Linux skip.
- Native process contracts run only on their matching OS. The LinuxGSM stand-in
  requires Linux executable-script support and skips elsewhere.
- LGSM integration skips when an existing PalServer is detected. Dummy API and
  LGSM integration skip if their required REST port is unavailable rather than
  contacting or stopping another service.
- The LGSM stand-in checks command invocation, discovery, adoption, failure
  handling, and delayed exit. It does not verify upstream LinuxGSM, tmux, cron
  monitoring, or actual game shutdown behavior.
- The dummy REST API is not a real Palworld server. Real-game behavior and a
  real LinuxGSM installation remain separate host-level validation.
- E2E helpers are destructive. A passing suite does not prove E16 isolation.
  Never run them against a real server or unrelated port owner.

Known gaps, recorded by runs, not requirements:

- Windows console delivery is not covered by an automated test. The stop path
  itself is: the handler only sets the event `run_app()` waits on, so a signal
  works on the main thread, on a console control thread, and before the wait
  starts (`test/integration/test_graceful_shutdown.py`). What no test here can
  prove is that a harness without a real console can deliver `CTRL_C_EVENT` or
  `CTRL_BREAK_EVENT` to the child at all; a run from an attached console is the
  check for that half.
