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
| H10 | Auto-stop notice visibility | Run once with autoStop disabled and once enabled | Disabled: no notice. Enabled + RUNNING: notice visible with formatted delay and live countdown when empty. Enabled + STARTING/STOPPING/STOPPED: hidden |

## Edge cases: lifecycle and process

| ID | Scenario | Steps | Expected |
|----|----------|-------|----------|
| E1 | Start while already running | Start a second time via `/action` | Response stays RUNNING; no second PalServer process |
| E2 | Stop while already stopped | Stop a second time via `/action` | Response stays STOPPED; HTTP 200; no error state |
| E4 | External crash | Kill the dummy process while RUNNING; on Linux include an exited child that has not yet been reaped | Dashboard goes OFF; players offline; auto-start listener re-arms; a zombie is not considered a running server or adopted as a replacement |
| E11 | Rapid start/stop | Start, then stop as soon as RUNNING; start again after cooldown | Transitions remain ordered; no duplicate process; no stuck STARTING/STOPPING |
| E12 | Failed stop recovery | Use a fake/forced termination failure or LGSM pending path if available | Failed stop returns to RUNNING and polling resumes; pending LGSM remains STOPPING until exit |
| E13 | Lean worker set | Inspect runtime threads with and without the dashboard enabled | Four core lifecycle threads: lifecycle, detection, roster poll, process; one telemetry worker only with the dashboard enabled; no separate launch/stop workers or LGSM watchdog |
| E15 | Blocked REST does not block control or detection | Inject a blocked REST poll; stop or crash the dummy before it returns | STOPPING/STOPPED commits remain responsive; late roster cannot revive players or regress state |
| E21 | Startup adoption with stale state | Leave a dummy running, plus a PID file naming a dead PID and persisted online players; start the monitor | Adopts the live dummy as RUNNING without launching a second process; stale PID and ghost roster are cleared |
| E34 | Slow player file does not block the app | Run the app with the player-file write held (inject a blocked write); while it is held open the dashboard, request `/status`, and start or stop the server | Dashboard and `/status` keep showing the in-memory roster; start/stop are accepted and reach their states; the app stops cleanly and the newest committed roster is on disk in `data/players.json` |

## Edge cases: auto-start, auto-stop, and REST

| ID | Scenario | Steps | Expected |
|----|----------|-------|----------|
| E3 | UDP probe starts the server | With the app STOPPED, send `09 08 00` to UDP 8211 | Server starts; dashboard goes RUNNING |
| E5 | REST unavailable, process alive | Make REST unavailable with a running dummy; enable auto-stop and wait past guard+delay | State stays RUNNING; `playerData=unavailable`; last-known roster preserved with an unavailable warning, not replaced by an authoritative empty roster; no auto-stop |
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
| E19 | Rejected and failed moderation | Submit an invalid ID through the page fetch path; cancel a confirmation; make the banlist unwritable | Invalid IDs get HTTP 400 before the API call; cancel sends nothing; storage failure shows inline feedback and keeps visible ban state |
| E20 | Live PalServer moderation | With a real PalServer running and auto-stop disabled, ban then unban an agreed synthetic ID through the built app | REST returns 200; the native `Pal/Saved/SaveGames/banlist.txt` gains then loses only that ID; pre-existing bans and players are untouched; the server keeps running |
| E24 | Player tracking disabled | Variant `playerTracking: false`; seed `banlist.txt` next to the dummy; start a dummy reporting players; open `/`; check `/banned`; ban one live ID through the page fetch path | `playerData=ok` but `players` stays empty and `playerCount` is 0 while the server reports players; the only rows are the seeded banlist IDs, shown by Steam ID with Unban; `data/players.json` holds no players; `/banned` lists the seed; the ban succeeds and the banlist gains the ID |

## Edge cases: web, auth, and telemetry

| ID | Scenario | Steps | Expected |
|----|----------|-------|----------|
| E7 | Stale snapshot ignored | Apply an older revision snapshot in page JS | Dashboard does not regress; no stale player appears |
| E8 | Invalid login | One wrong password attempt | Error shown; session not created; do not exceed the lockout limit |
| E9 | Logout | Click Logout | Redirected to login; protected page requires login again |
| E25 | Web UI disabled runs headless | Variant `web.enabled: false`, `autoStart: true`; start the app; request `http://localhost:8213/`; send `09 08 00` to UDP 8211; read `<app-dir>/logs/palworld-monitor.log`; stop with Ctrl-C | Port 8213 refuses connections; no "Web admin UI" link and no "Web server start" line, but a "monitoring headless" line appears and the process keeps running; the UDP probe is received and starts the server (log reaches RUNNING); Ctrl-C logs "Stopping Palworld Monitor.", releases the game port and exits without a traceback |
| E26 | Phone and desktop layouts | Open login and a populated dashboard at 320–390 px and at desktop width; include a long player name and a ban-only Steam ID | Login and dashboard fit without sideways scrolling; mobile roster cards retain visible labels and reachable moderation controls; desktop shows a table beside server details |
| E27 | Shared color preference | Cycle System, Dark and Light; navigate between login and dashboard; reload; change system appearance | Manual overrides carry across both pages and reloads; System follows device appearance; toggle icon changes distinctly per mode (monitor/moon/sun) |
| E28 | Connection indicator and roster focus | Focus a moderation button and receive a fresh snapshot; interrupt and restore the stream | Focus stays on the equivalent button if still present; connection indicator reports loss and returns to Connected on a valid snapshot |
| E29 | Server details for the current run | Check the dashboard on a stopped server, then start, wait for REST, and restart | PalServer name (hero) and version come from `/info` and uptime from `/metrics`; uptime renders formatted without raw-seconds SSR flash and ticks live; a new run starts with all unset, independent of the monitor version or player count |
| E30 | Monitor version | Open builds from a tagged and an untagged commit without Git on the host | Monitor version shows the build's exact release tag, otherwise its short commit hash |
| E31 | Bug report links | Inspect Report a bug on login and under Server details; check the README and the issue template | Both app links target the repository's `bug_report.yml` form in a new tab and send only the monitor version when known; the README links to the same form without a version; the form makes diagnostics optional and warns that reports are public |
| E32 | Confirmation modal, busy states, and feedback banners | Trigger Stop Server, Kick, Ban, and Unban; cancel once and confirm once | Styled `#confirmDialog` opens (no native `window.confirm`); Cancel/Escape sends no request; Confirm shows busy button state/spinner and tone-styled dismissible feedback banner (success auto-dismisses) |
| E33 | Roster filtering, search, copy buttons, and game address | Filter by All/Online/Offline/Banned, search by name or Steam ID, copy a Steam ID and the Game address (when `showServerIP: true`) | Chips filter rows accurately; search filters by name or Steam ID; Game address shows the Palworld game port (not web port); copy buttons show temporary copied feedback |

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
| H1, E8, E9 | Unit auth rules; integration login/failure/logout routes; E2E browser login and dashboard rendering |
| H2, H3, H8, E1, E2 | Unit transitions/guards; integration controller/process/route behavior; E2E browser start/stop |
| H4, E7 | Unit snapshots/revision ordering; integration payloads; auto-stop E2E reads committed SSE states |
| H5–H7, E10 | Unit API calls/ban storage; integration action routes and dummy API; E2E browser kick/ban/unban |
| H9, E4, E11, E14 | Unit listener behavior and zombie rejection; integration restarts, process replacement, stale generations, thread cleanup, and an unreaped Linux child |
| H10 | Integration initial HTML checks when stopped, running, and auto-stop disabled |
| E3 | Unit packet/listener behavior; E2E sends a real UDP packet and checks process discovery |
| E5, E15 | Unit REST failure/policy rules; integration blocked I/O, roster preservation, and late-response rejection |
| E6 | Unit deadline/freshness policy; integration revalidation; E2E healthy empty roster, startup guard, STOPPING/STOPPED, and confirmed exit |
| E12, E13 | Unit stop/state contracts; integration four-worker lifecycle, failed stops, and delayed LGSM stand-in shutdown |
| E16 | Integration fixtures clean up owned processes; E2E fixtures perform cleanup |
| E21 | Unit and integration startup reconciliation, adoption, stale PID, and persisted roster coverage |
| E34 | Unit start-path process scan and deferred roster-persist requests; integration blocked roster I/O keeps snapshot reads, commands, and `close()` responsive |
| E22–E25 | Unit feature-flag wiring, headless keep-alive/Ctrl-C, auto-stop-disabled idle, and tracking-disabled roster drop |
| E26–E28, E32–E33 | Integration template assertions for themes, dialogs, copy controls, and game address; interactive layout, focus, stream, filtering, and feedback remain manual |
| E29 | Unit telemetry generation/reset and API parsing; integration telemetry worker and server-detail rendering |
| E30 | Unit exact-tag, commit-hash, packaged-version, and no-Git resolution |
| E31 | Integration bug-report URL construction and version-only prefill |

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
