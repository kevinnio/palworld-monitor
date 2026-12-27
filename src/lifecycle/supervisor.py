"""Lifecycle supervisor: the only writer of lifecycle, roster, telemetry and auto-stop state.

Message handling is synchronous. The runtime calls ``handle``/``on_tick`` only
from its single lifecycle thread; this module owns no threads or queues.

``_state_lock`` guards lifecycle state only. Nothing under it touches a file, a
process scan, or the REST API: blocking work leaves as a request
(``LaunchRequest``, ``StopRequest``, ``ProcessScanRequest``,
``RosterPersistRequest``, ``SaveRequest``, ``ServerUpdateRequest``) that the
runtime runs on its worker, so a slow disk, a slow process scan, or a long
download never delays a snapshot read or a command.

Every committed event leaves through ``_publish_outside_state_lock``, which
builds the payload under the lock and publishes once the lock is released, so
an event never goes out under it. That helper also logs each committed lifecycle
change once, at INFO: a snapshot or a poll carries the same state and generation
and adds no line.
"""

import logging
import threading
import time
from typing import Callable, Optional

from src.banlist_manager import BanlistManager
from src.events import EventBus, Event
from src.lifecycle import auto_stop
from src.lifecycle.messages import (
    LaunchRequest,
    LaunchResult,
    LifecycleState,
    PollRequest,
    ProcessIdentity,
    ProcessObservation,
    ProcessScanRequest,
    ProcessScanResult,
    ProcessSnapshot,
    PidFileRequest,
    RosterPersistRequest,
    RosterSample,
    SaveRequest,
    ServerUpdateCheck,
    ServerUpdateCommand,
    ServerUpdateProgress,
    ServerUpdateRequest,
    ServerUpdateResult,
    StartCommand,
    StopCommand,
    StopRequest,
    StopResult,
    TelemetryRequest,
    TelemetrySample,
)
from src.player_manager import PlayerManager
from src.server_update import (
    ServerUpdateStatus,
    VERDICT_UPDATE_AVAILABLE,
    resolve_update_install_dir,
)


class Supervisor:
    def __init__(
        self,
        process_manager,
        player_manager: PlayerManager,
        banlist_manager: BanlistManager,
        bus: EventBus,
        settings,
        clock=None,
        *,
        telemetry_enabled=False,
    ):
        self._settings = settings
        self.process_manager = process_manager
        self.player_manager = player_manager
        self.banlist_manager = banlist_manager
        self.bus = bus
        self._clock = clock or time.monotonic

        self.server_starting_cooldown = 5
        self.server_stopping_cooldown = 5
        self.poll_interval = self._settings.palserver.pollingRate
        self.last_server_started_time = 0.0
        self.last_server_stopped_time = 0.0

        self._state = LifecycleState.STOPPED
        self._identity: Optional[ProcessIdentity] = None
        self._generation = 0
        self._revision = 0
        # The lifecycle a reader was last told about, so a commit logs exactly
        # once and a snapshot or a poll cannot log at all.
        self._logged_state = LifecycleState.STOPPED
        self._logged_generation = 0
        self._state_lock = threading.RLock()
        self._player_data = "unknown"  # unknown | ok | unavailable
        self._stopped_reconciled = False

        self._auto_stop = auto_stop.AutoStopState()
        self._poll_due_at: Optional[float] = None
        self._poll_inflight = False
        self._poll_seq = 0
        self._telemetry_enabled = telemetry_enabled
        self._telemetry_due_at: Optional[float] = None
        self._telemetry_seq = 0
        self._server_version: Optional[str] = None
        self._server_name: Optional[str] = None
        self._uptime_seconds: Optional[int] = None
        self._uptime_sampled_at: Optional[float] = None

        # PalServer build updates: the check status, the in-memory update
        # queue (fired when the server reaches STOPPED, whoever stopped it),
        # and the last run's progress, error and failure (which makes the next
        # attempt verify the files). The queue does not survive a restart.
        self._server_update_status = ServerUpdateStatus()
        self._update_queued = False
        self._update_running = False
        self._update_progress: Optional[dict] = None
        self._update_error: Optional[str] = None
        self._update_last_failed = False
        self._update_applied_listener: Optional[Callable] = None

    # ------------------------------------------------------------------
    # Public read access
    # ------------------------------------------------------------------

    @property
    def generation(self) -> int:
        with self._state_lock:
            return self._generation

    @property
    def state(self) -> str:
        with self._state_lock:
            return self._state

    @property
    def auto_stop_deadline(self) -> Optional[float]:
        with self._state_lock:
            return self._auto_stop.deadline

    def _auto_stop_remaining_locked(self) -> Optional[int]:
        if self._state != LifecycleState.RUNNING or self._auto_stop.deadline is None:
            return None

        return max(0, round(self._auto_stop.deadline - self._clock()))

    def _uptime_seconds_locked(self) -> Optional[int]:
        """Uptime as of this read, from the last sample and its age."""
        if self._uptime_seconds is None:
            return None
        if self._uptime_sampled_at is None:
            return self._uptime_seconds

        return self._uptime_seconds + max(
            0, int(self._clock() - self._uptime_sampled_at)
        )

    def get_snapshot(self) -> dict:
        """Lifecycle, roster and telemetry read together, plus the ban file.

        The ban list is read first, outside `_state_lock`. The ban owner holds
        its own file lock for the length of a replace, and taking that lock while
        holding the state lock would queue every snapshot reader behind a disk
        write. The values below are read under the state lock, so lifecycle and
        roster agree with each other; `banned_players` is the file as it was just
        before that read.

        Telemetry is fetched on its own slower cadence, so uptime and the
        auto-stop countdown are stated as of this read rather than as of their
        last sample: a snapshot is allowed to be at most as old as it is read,
        and a reader that re-bases on it cannot move a live counter backwards.
        """
        banned_players = self.banlist_manager.get_banned_players()
        with self._state_lock:
            return {
                "revision": self._revision,
                "state": self._state,
                "playerData": self._player_data,
                "playerCount": self.player_manager.get_player_count(),
                "players": self.player_manager.get_all_players(),
                "banned_players": banned_players,
                "banlistAvailable": banned_players is not None,
                "palServerName": self._server_name,
                "palServerVersion": self._server_version,
                "uptimeSeconds": self._uptime_seconds_locked(),
                "autoStopRemainingSeconds": self._auto_stop_remaining_locked(),
                "serverUpdate": self._server_update_snapshot_locked(),
            }

    def _server_update_snapshot_locked(self) -> dict:
        """The build-check verdict, the update queue and the download progress."""
        status = self._server_update_status
        return {
            "enabled": self._settings.serverUpdate.enabled,
            "verdict": status.verdict,
            "installedBuild": status.installed_build,
            "latestBuild": status.latest_build,
            "checkFailed": status.check_failed,
            "offerUpdate": status.offer_update,
            # A build update needs steamcmd, so the dashboard offers the
            # action only when one is configured; the default install would
            # otherwise advertise a press that can only be refused.
            "steamcmdConfigured": bool(
                (self._settings.serverUpdate.steamcmdPath or "").strip()
            ),
            "queued": self._update_queued,
            "running": self._update_running,
            "progress": dict(self._update_progress) if self._update_progress else None,
            "error": self._update_error,
        }

    # ------------------------------------------------------------------
    # PalServer build updates
    # ------------------------------------------------------------------

    def _handle_server_update_check(self, check: ServerUpdateCheck) -> list:
        """Commit one finished build check on the lifecycle thread.

        The check itself runs on its own timer thread; its result arrives here
        like every other change, so only this thread writes the status and
        publishes it. That ordering is what stops an older payload from
        landing after a newer one — a stale ``{queued:false, running:false}``
        would re-arm the auto-start listener in the middle of a download.

        With `autoUpdateOnStop` on, a detected update arms the queue on its
        own: it fires the next time the server reaches STOPPED — or right away
        when the server is already stopped, which is the same moment of safety.
        """
        status = ServerUpdateStatus(
            installed_build=check.installed_build,
            latest_build=check.latest_build,
            check_failed=check.check_failed,
            verdict=check.verdict,
            download_bytes=check.download_bytes,
        )
        arm = False
        with self._state_lock:
            changed = status != self._server_update_status
            self._server_update_status = status
            arm = (
                changed
                and status.verdict == VERDICT_UPDATE_AVAILABLE
                and self._settings.serverUpdate.enabled
                and self._settings.serverUpdate.autoUpdateOnStop
                # An automatic update no steamcmd could run is not armed: the
                # settings refuse that combination, and an armed queue here
                # would only produce a download that must fail.
                and bool((self._settings.serverUpdate.steamcmdPath or "").strip())
                and not self._update_queued
                and not self._update_running
            )
            if arm:
                self._update_queued = True
        if not changed and not arm:
            return []
        if arm:
            logging.info(
                "A PalServer build update was detected and queued; it runs when "
                "the server next stops (the queue does not survive a restart)"
            )
        self._publish_server_update()
        return []

    def set_update_applied_listener(self, listener: Optional[Callable]):
        """Called (without the state lock) after an update was applied."""
        with self._state_lock:
            self._update_applied_listener = listener

    def _publish_server_update(self):
        self._publish_outside_state_lock(
            Event.SERVER_UPDATE,
            lambda revision: {
                "revision": revision,
                "queued": self._update_queued,
                "running": self._update_running,
            },
        )

    def _handle_server_update_command(self, command: ServerUpdateCommand):
        """Accept an update request: run it now, queue it, or refuse it."""
        request = None
        with self._state_lock:
            steamcmd_path = self._settings.serverUpdate.steamcmdPath
            if not self._settings.serverUpdate.enabled:
                command.ok = False
                command.reason = "serverUpdate.enabled is off"
                logging.warning("Server update requested while serverUpdate is off")
            elif self._update_running:
                command.ok = False
                command.reason = "an update is already running"
            elif self._update_queued:
                command.ok = False
                command.reason = "an update is already queued"
            elif not steamcmd_path.strip():
                command.ok = False
                command.reason = "serverUpdate.steamcmdPath is not set"
                logging.warning(
                    "Server update requested without serverUpdate.steamcmdPath"
                )
            else:
                self._update_queued = True
                request = self._take_pending_update_locked()
                command.ok = True
                command.queued = request is None
                if request is None:
                    logging.info(
                        "Server update queued; it runs when the server next "
                        "stops (the queue does not survive a restart)"
                    )
        self._publish_server_update()
        command.result = command.ok
        command.done.set()
        return [request] if request is not None else []

    def _handle_server_update_progress(self, sample: ServerUpdateProgress):
        """Record one download sample; it asks for no outbound work.

        Returns an empty list like every other branch of ``_dispatch_item``,
        so ``handle()`` can extend its result whatever it dispatched.
        """
        with self._state_lock:
            if sample.generation != self._generation or not self._update_running:
                return []
            self._update_progress = {
                "phase": sample.phase,
                "percent": sample.percent,
                "bytesDone": sample.bytes_done,
                "bytesTotal": sample.bytes_total,
                "elapsedSeconds": sample.elapsed_seconds,
            }
        self._publish_server_update()
        return []

    def _handle_server_update_result(self, result: ServerUpdateResult):
        recheck = False
        with self._state_lock:
            if result.generation != self._generation or not self._update_running:
                return []
            self._update_running = False
            self._update_queued = False
            self._update_progress = None
            if result.ok:
                self._update_error = None
                self._update_last_failed = False
                recheck = self._update_applied_listener is not None
            else:
                self._update_error = result.error or "the update failed"
                # A retry after a failure verifies the files steamcmd wrote.
                self._update_last_failed = True
        if result.ok:
            logging.info("PalServer build update applied")
        else:
            logging.warning(f"PalServer build update failed: {result.error}")
        self._publish_server_update()
        if recheck:
            # The installed build just changed: re-read it without waiting
            # out the check interval.
            self._update_applied_listener()
        return []

    def _take_pending_update_locked(self) -> Optional[ServerUpdateRequest]:
        """Arm the queued update for the STOPPED state, at most once.

        Clears the queue flag when it takes the request, so a queued update
        fires exactly once no matter who stopped the server — a manual stop,
        auto-stop, or the return from a failed update.
        """
        if not self._update_queued or self._update_running:
            return None
        if self._state != LifecycleState.STOPPED:
            return None
        self._update_queued = False
        self._update_running = True
        update_settings = self._settings.serverUpdate
        install_dir = (update_settings.installDir or "").strip()
        return ServerUpdateRequest(
            generation=self._generation,
            # A configured install folder is used verbatim; the derivation
            # from `palserver.exePath` only runs when none is set.
            install_dir=install_dir
            or resolve_update_install_dir(
                self._settings.palserver.exePath,
                use_lgsm=self._settings.palserver.useLGSM,
            ),
            steamcmd_path=update_settings.steamcmdPath,
            validate=self._update_last_failed,
            known_full_total=self._server_update_status.download_bytes,
            expected_build=self._server_update_status.latest_build,
        )

    def _pending_update_requests(self) -> list:
        """The queued update, when the state is STOPPED and one is armed."""
        with self._state_lock:
            request = self._take_pending_update_locked()
        if request is None:
            return []
        logging.info("The server is stopped; starting the queued build update")
        # The queue turning into a download is a committed change like any
        # other. Without this the dashboard keeps reading "queued" for as long
        # as the download runs, because the first progress record — the next
        # thing to announce it — only arrives when steamcmd speaks.
        self._publish_server_update()
        return [request]

    # ------------------------------------------------------------------
    # Synchronous message handling (lifecycle thread only)
    # ------------------------------------------------------------------

    def handle(self, item) -> list:
        requests = self._dispatch_item(item)
        # Every handled message re-checks the update queue: a queued update
        # fires on the first pass that sees STOPPED, whoever committed it.
        requests.extend(self._pending_update_requests())
        return requests

    def _dispatch_item(self, item) -> list:  # noqa: PLR0911 - one branch per message
        if isinstance(item, StartCommand):
            return self._handle_start_command(item)
        if isinstance(item, StopCommand):
            return self._handle_stop_command(item)
        if isinstance(item, ServerUpdateCommand):
            return self._handle_server_update_command(item)
        if isinstance(item, ServerUpdateCheck):
            return self._handle_server_update_check(item)
        if isinstance(item, LaunchResult):
            return self._handle_launch_result(item)
        if isinstance(item, StopResult):
            return self._handle_stop_result(item)
        if isinstance(item, ProcessObservation):
            return self._handle_process_observation(item)
        if isinstance(item, ProcessScanResult):
            return self._handle_process_scan_result(item)
        if isinstance(item, RosterSample):
            return self._handle_roster_sample(item)
        if isinstance(item, TelemetrySample):
            return self._handle_telemetry_sample(item)
        if isinstance(item, ServerUpdateProgress):
            return self._handle_server_update_progress(item)
        if isinstance(item, ServerUpdateResult):
            return self._handle_server_update_result(item)
        logging.warning(f"Ignoring unknown lifecycle observation: {item!r}")
        return []

    def next_timeout(self) -> Optional[float]:
        now = self._clock()
        with self._state_lock:
            if self._state != LifecycleState.RUNNING:
                return None
            deadlines = []
            if self._poll_due_at is not None and not self._poll_inflight:
                deadlines.append(self._poll_due_at)
            if self._telemetry_due_at is not None:
                deadlines.append(self._telemetry_due_at)
            if self._auto_stop.deadline is not None:
                deadlines.append(self._auto_stop.deadline)
        if not deadlines:
            return None
        return max(0.0, min(deadlines) - now)

    def on_tick(self) -> list:
        requests = []
        now = self._clock()
        with self._state_lock:
            state = self._state
            generation = self._generation
            identity = self._identity
            poll_due = self._poll_due_at
            should_poll = (
                state == LifecycleState.RUNNING
                and identity is not None
                and not self._poll_inflight
                and poll_due is not None
                and now >= poll_due
            )
            if should_poll:
                self._poll_inflight = True
                self._poll_due_at = None
                self._poll_seq += 1
                requests.append(PollRequest(generation, identity, self._poll_seq))
            if (
                state == LifecycleState.RUNNING
                and identity is not None
                and self._telemetry_due_at is not None
                and now >= self._telemetry_due_at
            ):
                self._telemetry_due_at = None  # request in flight
                self._telemetry_seq += 1
                requests.append(
                    TelemetryRequest(
                        generation,
                        identity,
                        self._telemetry_seq,
                        self._server_version is None,
                    )
                )
            auto_stop_due = self._auto_stop.deadline
        if auto_stop_due is not None and now >= auto_stop_due:
            requests.extend(self._expire_auto_stop(generation))
        return requests

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    def _handle_start_command(self, command: StartCommand) -> list:
        """Accept a start from ``STOPPED`` and ask for the scan that guards it.

        Discovery is process I/O, so it is deferred to the runtime's process
        worker: this keeps the state lock free of a process scan. The launch
        follows the scan's answer in ``_handle_process_scan_result``.
        """
        generation = None
        with self._state_lock:
            if self._state != LifecycleState.STOPPED:
                logging.warning("Palworld Server is already running or starting.")
                command.result = False
            elif self._update_running:
                # SteamCMD is replacing the server's files. Accepting the
                # start would bump the generation, discard every remaining
                # progress record of the run, and put a STOPPED server through
                # STARTING while the download is still writing to it.
                logging.warning(
                    "A start was requested while a build update is running; "
                    "ignoring it until the download finishes"
                )
                command.reason = "a PalServer build update is running"
                command.result = False
            elif self._clock() - self.last_server_started_time < (
                self.server_starting_cooldown
            ):
                logging.warning("Tried to start the server too quickly multiple times.")
                command.result = False
            elif self._clock() - self.last_server_stopped_time < (
                self.server_stopping_cooldown
            ):
                logging.warning(
                    "You attempted to restart the server too quickly after stopping it."
                )
                command.result = False
            else:
                self._generation += 1
                generation = self._generation
                self._state = LifecycleState.STARTING
                self._identity = None
                self._player_data = "unknown"
                self._auto_stop = auto_stop.AutoStopState()
                self._poll_due_at = None
                self._poll_inflight = False
                command.result = True
        # The command is accepted before the listener is asked to release the
        # port, so the auto-start thread never waits on this command.
        command.done.set()
        if generation is None:
            return []
        self._publish_lifecycle(LifecycleState.STARTING, generation)
        return [ProcessScanRequest(generation)]

    def _handle_stop_command(self, command: StopCommand) -> list:
        requests = []
        with self._state_lock:
            if self._state != LifecycleState.RUNNING:
                logging.warning(
                    "An attempt to stop the Palworld server was made, but it was not running."
                )
                command.result = False
            elif self._clock() - self.last_server_stopped_time < (
                self.server_stopping_cooldown
            ):
                logging.warning(
                    "You attempted to restart the server too quickly after stopping it."
                )
                command.result = False
            else:
                requests = self._begin_stop_locked()
                command.result = bool(requests)
        if requests:
            self._publish_lifecycle(LifecycleState.STOPPING, requests[-1].generation)
        command.done.set()
        return requests

    def _begin_stop_locked(self) -> list:
        """The stop this state change requests, plus a world save first.

        Both leave through the same dispatch order the process worker runs
        them in, so a queued update gets its save while the server is still
        up — the stop that follows takes REST (and the unsaved world) down.
        """
        identity = self._identity
        if identity is None:
            return []
        self._state = LifecycleState.STOPPING
        self._auto_stop = auto_stop.cancelled(self._auto_stop)
        self._poll_due_at = None
        self._poll_inflight = False
        self._telemetry_due_at = None
        self._telemetry_seq += 1  # invalidate any request interrupted by this stop
        requests = []
        if self._update_queued:
            logging.info(
                "An update is queued; saving the world before the stop it follows"
            )
            requests.append(SaveRequest(self._generation))
        requests.append(StopRequest(self._generation, identity))
        return requests

    def _begin_stop(self, reason: Optional[str] = None) -> list:
        with self._state_lock:
            requests = self._begin_stop_locked()
        if not requests:
            return []
        if reason is not None:
            # The manual path announces itself in PalWorldController; the
            # auto-stop path has no caller there, so it says the same thing
            # here, once, at the moment the stop is committed.
            logging.info(f"Palworld server stop command received: {reason}")
        self._publish_lifecycle(LifecycleState.STOPPING, requests[-1].generation)
        return requests

    # ------------------------------------------------------------------
    # Observations
    # ------------------------------------------------------------------

    def _handle_launch_result(self, result: LaunchResult) -> list:
        with self._state_lock:
            if (
                result.generation != self._generation
                or self._state != LifecycleState.STARTING
            ):
                return []
        if result.identity is None:
            return self._commit_down()
        self._commit_started(result.identity)
        return []

    def _handle_stop_result(self, result: StopResult) -> list:
        with self._state_lock:
            if (
                result.generation != self._generation
                or self._state != LifecycleState.STOPPING
            ):
                return []
            outcome = result.stopped
        if outcome is True:
            return self._commit_down()
        if outcome is False:
            self._recover_from_failed_stop()
        # None means an LGSM shutdown is pending. Detection confirms the exit.
        return []

    def _recover_from_failed_stop(self):
        with self._state_lock:
            if self._state != LifecycleState.STOPPING:
                return
            self._state = LifecycleState.RUNNING
            self._poll_due_at = self._clock()
            self._poll_inflight = False
            self._telemetry_due_at = self._clock() if self._telemetry_enabled else None
            generation = self._generation
        logging.warning(
            "Stop failed while the process is still alive; resuming polling"
        )
        self._publish_lifecycle(LifecycleState.RUNNING, generation)

    def _handle_process_observation(self, observation: ProcessObservation) -> list:
        with self._state_lock:
            if observation.generation != self._generation:
                return []
        if observation.snapshot.error:
            logging.warning("Process state unavailable: %s", observation.snapshot.error)
            return []
        return self._handle_process_snapshot(observation.snapshot)

    def _handle_process_scan_result(self, result: ProcessScanResult) -> list:
        """Answer the scan guarding a start: launch, adopt, or fall back to ``STOPPED``.

        If the scan found a live PalServer, adopt it directly instead of
        bouncing through ``STOPPED`` (which would emit ``SERVER_STOPPED`` and
        make auto-start race the live server for the game port). If only an
        unconfirmed tracked PID is alive, refuse the launch and return to
        ``STOPPED`` so detection can reconcile it.
        """
        with self._state_lock:
            if result.generation != self._generation:
                return []  # a start that has already been resolved
            if self._state != LifecycleState.STARTING:
                return []
            update_running = self._update_running
        if result.snapshot.error:
            logging.warning(
                "Not launching the server because process discovery failed: %s",
                result.snapshot.error,
            )
            return self._commit_down()
        if update_running:
            # The same guard as the start command: never launch over a download
            # that is rewriting the server's files.
            logging.warning("Not launching the server: a build update is running")
            return self._commit_down()
        if result.snapshot.found is not None:
            logging.warning("A Palworld server is already running; adopting it.")
            return self._adopt(result.snapshot.found)
        if result.snapshot.tracked_running:
            logging.warning("A Palworld server is already running.")
            return self._commit_down()
        return [LaunchRequest(result.generation)]

    def _handle_process_snapshot(self, snapshot: ProcessSnapshot) -> list:
        with self._state_lock:
            state = self._state
        if state == LifecycleState.STARTING:
            return []
        if state == LifecycleState.STOPPED:
            return self._handle_stopped_snapshot(snapshot)
        return self._handle_active_snapshot(snapshot)

    def _handle_stopped_snapshot(self, snapshot: ProcessSnapshot) -> list:
        replacement = None
        stale_tracking = None
        reconcile = False
        with self._state_lock:
            if self._state != LifecycleState.STOPPED:
                return []
            if self._update_running:
                # SteamCMD is replacing the server's files. A PalServer that
                # appeared now is someone else's — another manager, an LGSM
                # cron, an administrator — and must not be adopted over the
                # download: adopting it would commit RUNNING and bump the
                # generation, so every remaining progress record of the run
                # would be discarded. The state stays honestly STOPPED and
                # detection keeps watching, so the server is adopted once the
                # update has finished.
                if snapshot.found is not None:
                    logging.warning(
                        "A Palworld server appeared while a build update is "
                        "running; leaving it untracked until the update ends"
                    )
                return []
            if snapshot.tracked is not None:
                if snapshot.found is not None and snapshot.found.matches(
                    snapshot.tracked
                ):
                    # Only adopt a tracked PID when this scan actually
                    # found it as PalServer; mere PID liveness is not proof.
                    replacement = snapshot.tracked
                else:
                    stale_tracking = snapshot.tracked
            if replacement is None and snapshot.found is not None:
                replacement = snapshot.found
            if replacement is None and not self._stopped_reconciled:
                reconcile = True
        requests = []
        if stale_tracking is not None and self.process_manager.clear_identity(
            stale_tracking, persist=False
        ):
            requests.append(PidFileRequest(None))
        if replacement is not None:
            requests.extend(self._adopt(replacement))
        elif reconcile:
            requests.extend(self._reconcile_stopped())
        return requests

    def _handle_active_snapshot(self, snapshot: ProcessSnapshot) -> list:
        replacement = None
        with self._state_lock:
            current = self._identity
            if current is None:
                return []
            if snapshot.tracked is None or not snapshot.tracked.matches(current):
                return []  # stale observation from an older generation
            if snapshot.tracked_running:
                return []
            if snapshot.found is not None and not snapshot.found.matches(current):
                replacement = snapshot.found
        requests = self._commit_down()
        if replacement is not None:
            requests.extend(self._adopt(replacement))
        return requests

    def _adopt(self, identity: ProcessIdentity) -> list:
        self.process_manager.set_known_identity(identity, persist=False)
        self._commit_started(identity)
        return [PidFileRequest(identity)]

    def _handle_roster_sample(self, sample: RosterSample) -> list:
        stop_now = False
        persist = None
        with self._state_lock:
            if sample.generation != self._generation:
                return []  # late response from a previous generation
            if self._state != LifecycleState.RUNNING:
                return []
            if self._identity is None or not self._identity.matches(sample.identity):
                return []
            generation = self._generation
            players = None if sample.players is None else list(sample.players)

        committed_players = None
        if players is not None:
            # PlayerManager publishes roster events after releasing its own
            # lock. Keep that call outside the supervisor state lock too.
            committed_players = self.player_manager.update_players_from_server(players)

        with self._state_lock:
            if (
                sample.generation != self._generation
                or self._state != LifecycleState.RUNNING
                or self._identity is None
                or not self._identity.matches(sample.identity)
            ):
                return []
            self._poll_inflight = False
            self._poll_due_at = self._clock() + self.poll_interval
            if players is None:
                # REST is unknown/unavailable: keep the last-known roster and
                # never let an empty-looking failure trigger auto-stop.
                self._player_data = "unavailable"
                self._auto_stop, _decision = auto_stop.on_unavailable(self._auto_stop)
            else:
                self._player_data = "ok"
                # The roster is authoritative in memory here. Writing it to
                # disk is a request, so a slow disk never holds this lock.
                persist = self._roster_persist_request_locked(committed_players)
                self._auto_stop, decision = auto_stop.on_roster(
                    self._auto_stop,
                    config=self._auto_stop_config(),
                    now=self._clock(),
                    generation=generation,
                    player_count=len(players),
                    sample_seq=sample.seq,
                    started_at=self.last_server_started_time,
                )
                if decision == auto_stop.AutoStopDecision.STOP:
                    stop_now = True
                elif decision == auto_stop.AutoStopDecision.REVALIDATE:
                    self._poll_due_at = self._clock()
        self._publish_status(LifecycleState.RUNNING, generation)
        requests = [persist] if persist is not None else []
        if stop_now:
            requests.extend(self._begin_stop(self._auto_stop_reason()))
        return requests

    def _handle_telemetry_sample(self, sample: TelemetrySample) -> list:
        request = sample.request
        with self._state_lock:
            if (
                self._state != LifecycleState.RUNNING
                or request.generation != self._generation
                or request.seq != self._telemetry_seq
                or self._identity is None
                or not self._identity.matches(request.identity)
            ):
                return []

            self._telemetry_due_at = self._clock() + 30
            version = sample.version or self._server_version
            server_name = sample.server_name or self._server_name
            if (version, server_name, sample.uptime_seconds) == (
                self._server_version,
                self._server_name,
                self._uptime_seconds,
            ):
                return []

            self._server_version = version
            self._server_name = server_name
            if sample.uptime_seconds != self._uptime_seconds:
                self._uptime_seconds = sample.uptime_seconds
                # The age of an unchanged sample keeps counting from the moment
                # it was taken; only a new value starts a new sample.
                self._uptime_sampled_at = (
                    self._clock() if sample.uptime_seconds is not None else None
                )
        self._publish_status(LifecycleState.RUNNING, request.generation)
        return []

    # ------------------------------------------------------------------
    # State commits
    # ------------------------------------------------------------------

    def _bump_revision_locked(self) -> int:
        # Monotonic revision for ordered web/SSE snapshots.
        self._revision += 1
        return self._revision

    def _publish_outside_state_lock(
        self,
        event: str,
        build_payload: Callable[[int], dict],
        *,
        after_unlock: Optional[Callable[[], None]] = None,
    ) -> None:
        """Publish one committed event, payload built under the state lock.

        The revision is part of every payload, so it is taken in the same
        locked section as the state it describes; the publish waits for that
        lock to be released. A subscriber answers a committed event by taking
        the state lock itself — the dashboard reads a snapshot, holding its own
        broadcast lock while it does — so publishing under the lock deadlocks
        the thread answering the event against the thread that published it.
        Keeping the two operations in one function is what keeps that property
        on a commit path nobody has written yet.

        ``build_payload`` runs under the lock and receives the revision to
        carry. ``after_unlock`` runs in the gap between the commit and the
        announcement, for the one commit that releases a tracked process
        identity before announcing the server is down.
        """
        with self._state_lock:
            payload = build_payload(self._bump_revision_locked())
            transition = self._claim_transition_locked()
        if transition is not None:
            logging.info(transition)
        if after_unlock is not None:
            after_unlock()
        self.bus.publish(event, payload)

    def _claim_transition_locked(self) -> Optional[str]:
        """Describe this commit's state change, or ``None`` when nothing changed.

        Called under the state lock from the one helper every committed event
        leaves through, so every path that commits is logged and no path can
        log twice. A snapshot or a poll carries the state and generation of the
        last commit, so it is not a transition and gets no line. A generation
        bump with the same state is recorded without a line, keeping the
        generation the next real transition is measured against.
        """
        state = self._state
        generation = self._generation
        previous = self._logged_state
        previous_generation = self._logged_generation
        if state == previous and generation == previous_generation:
            return None
        self._logged_state = state
        self._logged_generation = generation
        if state == previous:
            return None
        if generation != previous_generation:
            return (
                f"Lifecycle transition: {previous} -> {state} (generation {generation})"
            )
        return f"Lifecycle transition: {previous} -> {state}"

    def _roster_persist_request_locked(self, players: dict) -> RosterPersistRequest:
        """Request a deferred write of the roster as just committed.

        Only the copy the manager returns travels out; the file write runs on
        the runtime's process worker, in the order these requests are made.
        """
        return RosterPersistRequest(self._generation, players)

    def _publish_lifecycle(self, state: str, generation: int):
        self._publish_outside_state_lock(
            Event.LIFECYCLE_CHANGED,
            lambda revision: {
                "state": state,
                "generation": generation,
                "revision": revision,
            },
        )

    def _publish_status(self, state: str, generation: int):
        # The ban list is a file read, and the ban owner holds its file lock for
        # the length of a replace. Read it before `_state_lock` so no reader
        # waits behind that write while holding the state lock; a slow write
        # still delays this thread's next transition, which owns this read.
        banned_players = self.banlist_manager.get_banned_players()
        self._publish_outside_state_lock(
            Event.SERVER_STATUS,
            lambda revision: {
                "revision": revision,
                "state": state,
                "playerData": self._player_data,
                "playerCount": self.player_manager.get_player_count(),
                "banned_players": banned_players,
                "banlistAvailable": banned_players is not None,
                "generation": generation,
            },
        )

    def _reconcile_stopped(self) -> list:
        """Make the persisted roster consistent with a stopped server.

        Runs once at startup and re-arms auto-start: a server that exits between
        the startup scan and the first adoption would otherwise leave the game
        port unbound, because no SERVER_STOPPED would ever be committed.
        """
        with self._state_lock:
            if self._state != LifecycleState.STOPPED or self._stopped_reconciled:
                return []
            generation = self._generation

        # PlayerManager publishes roster events after releasing its own lock;
        # neither that lock nor the supervisor lock is held here.
        players = self.player_manager.mark_all_offline()
        with self._state_lock:
            if self._state != LifecycleState.STOPPED or self._stopped_reconciled:
                return []
            persist = self._roster_persist_request_locked(players)
            self._stopped_reconciled = True
        self._publish_outside_state_lock(
            Event.SERVER_STOPPED,
            lambda revision: {
                "revision": revision,
                "pid": None,
                "generation": generation,
                "state": LifecycleState.STOPPED,
            },
        )
        return [persist]

    def _commit_started(self, identity: ProcessIdentity):
        with self._state_lock:
            if self._state != LifecycleState.STARTING:
                self._generation += 1
            self._state = LifecycleState.RUNNING
            self._identity = identity
            self._player_data = "unknown"
            self._stopped_reconciled = False
            self._auto_stop = auto_stop.AutoStopState()
            self.last_server_started_time = self._clock()
            self._server_version = None
            self._server_name = None
            self._uptime_seconds = None
            self._uptime_sampled_at = None
            self._telemetry_due_at = (
                self.last_server_started_time if self._telemetry_enabled else None
            )
            self._poll_due_at = self._clock()
            self._poll_inflight = False
            generation = self._generation
        self._publish_outside_state_lock(
            Event.SERVER_STARTED,
            lambda revision: {
                "revision": revision,
                "pid": identity.pid,
                "generation": generation,
                "state": LifecycleState.RUNNING,
            },
        )

    def _commit_down(self) -> list:
        with self._state_lock:
            stopped = self._identity

        # Do not hold the supervisor state lock while PlayerManager publishes
        # PLAYER_LEFT after updating and unlocking the roster.
        players = self.player_manager.mark_all_offline()
        with self._state_lock:
            self._state = LifecycleState.STOPPED
            self._identity = None
            self._generation += 1
            self._player_data = "unknown"
            self._stopped_reconciled = True
            self._auto_stop = auto_stop.AutoStopState()
            self.last_server_stopped_time = self._clock()
            self._poll_due_at = None
            self._poll_inflight = False
            persist = self._roster_persist_request_locked(players)
            self._server_version = None
            self._server_name = None
            self._uptime_seconds = None
            self._uptime_sampled_at = None
            self._telemetry_due_at = None
            generation = self._generation

        pid_requests = []

        def release_identity():
            if stopped is not None and self.process_manager.clear_identity(
                stopped, persist=False
            ):
                pid_requests.append(PidFileRequest(None))

        self._publish_outside_state_lock(
            Event.SERVER_STOPPED,
            lambda revision: {
                "revision": revision,
                "pid": stopped.pid if stopped is not None else None,
                "generation": generation,
                "state": LifecycleState.STOPPED,
            },
            after_unlock=release_identity,
        )
        return [persist, *pid_requests]

    # ------------------------------------------------------------------
    # Discovery and auto-stop helpers
    # ------------------------------------------------------------------

    def _auto_stop_config(self) -> auto_stop.AutoStopConfig:
        auto_stop_settings = self._settings.autoStop
        return auto_stop.AutoStopConfig(
            enabled=auto_stop_settings.enabled,
            delay=auto_stop_settings.stopDelay,
        )

    def _auto_stop_reason(self) -> str:
        delay = self._auto_stop_config().delay
        return f"auto-stop after {delay:g}s with an empty roster"

    def _expire_auto_stop(self, generation: int) -> list:
        stop_now = False
        revalidate = False
        with self._state_lock:
            if self._state != LifecycleState.RUNNING or self._generation != generation:
                self._auto_stop = auto_stop.cancelled(self._auto_stop)
                return []
            self._auto_stop, decision = auto_stop.on_expiry(
                self._auto_stop,
                config=self._auto_stop_config(),
                now=self._clock(),
                generation=generation,
                poll_inflight=self._poll_inflight,
                poll_due_at=self._poll_due_at,
                poll_seq=self._poll_seq,
                poll_interval=self.poll_interval,
            )
            if decision == auto_stop.AutoStopDecision.REVALIDATE:
                revalidate = True
                if not self._poll_inflight:
                    self._poll_due_at = self._clock()
            elif decision == auto_stop.AutoStopDecision.STOP:
                stop_now = True
        if stop_now:
            return self._begin_stop(self._auto_stop_reason())
        if revalidate:
            logging.info("Auto-stop revalidation requested")
        return []
