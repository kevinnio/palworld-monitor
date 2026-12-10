"""Lifecycle supervisor: the only writer of lifecycle, roster, telemetry and auto-stop state.

Message handling is synchronous. The runtime calls ``handle``/``on_tick`` only
from its single lifecycle thread; this module owns no threads or queues.

``_state_lock`` guards lifecycle state only. Nothing under it touches a file, a
process scan, or the REST API: blocking work leaves as a request
(``LaunchRequest``, ``StopRequest``, ``ProcessScanRequest``,
``RosterPersistRequest``) that the runtime runs on its worker, so a slow disk
or a slow process scan never delays a snapshot read or a command.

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
    RosterPersistRequest,
    RosterSample,
    StartCommand,
    StopCommand,
    StopRequest,
    StopResult,
    TelemetryRequest,
    TelemetrySample,
)
from src.player_manager import PlayerManager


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
        banned_players = list(self.banlist_manager.get_banned_players())
        with self._state_lock:
            return {
                "revision": self._revision,
                "state": self._state,
                "playerData": self._player_data,
                "playerCount": self.player_manager.get_player_count(),
                "players": self.player_manager.get_all_players(),
                "banned_players": banned_players,
                "palServerName": self._server_name,
                "palServerVersion": self._server_version,
                "uptimeSeconds": self._uptime_seconds_locked(),
                "autoStopRemainingSeconds": self._auto_stop_remaining_locked(),
            }

    # ------------------------------------------------------------------
    # Synchronous message handling (lifecycle thread only)
    # ------------------------------------------------------------------

    def handle(self, item) -> list:
        if isinstance(item, StartCommand):
            return self._handle_start_command(item)
        if isinstance(item, StopCommand):
            return self._handle_stop_command(item)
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
        with self._state_lock:
            if self._state != LifecycleState.RUNNING:
                logging.warning(
                    "An attempt to stop the Palworld server was made, but it was not running."
                )
                command.result = False
                request = None
            elif self._clock() - self.last_server_stopped_time < (
                self.server_stopping_cooldown
            ):
                logging.warning(
                    "You attempted to restart the server too quickly after stopping it."
                )
                command.result = False
                request = None
            else:
                request = self._begin_stop_locked()
                command.result = request is not None
        if request is not None:
            self._publish_lifecycle(LifecycleState.STOPPING, request.generation)
        command.done.set()
        return [request] if request is not None else []

    def _begin_stop_locked(self) -> Optional[StopRequest]:
        identity = self._identity
        if identity is None:
            return None
        self._state = LifecycleState.STOPPING
        self._auto_stop = auto_stop.cancelled(self._auto_stop)
        self._poll_due_at = None
        self._poll_inflight = False
        self._telemetry_due_at = None
        self._telemetry_seq += 1  # invalidate any request interrupted by this stop
        return StopRequest(self._generation, identity)

    def _begin_stop(self, reason: Optional[str] = None) -> list:
        with self._state_lock:
            request = self._begin_stop_locked()
        if request is None:
            return []
        if reason is not None:
            # The manual path announces itself in PalWorldController; the
            # auto-stop path has no caller there, so it says the same thing
            # here, once, at the moment the stop is committed.
            logging.info(f"Palworld server stop command received: {reason}")
        self._publish_lifecycle(LifecycleState.STOPPING, request.generation)
        return [request]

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
        if result.snapshot.found is not None:
            logging.warning("A Palworld server is already running; adopting it.")
            self._adopt(result.snapshot.found)
            return []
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
        if stale_tracking is not None:
            self.process_manager.clear_identity(stale_tracking)
        if replacement is not None:
            self._adopt(replacement)
        elif reconcile:
            return self._reconcile_stopped()
        return []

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
            self._adopt(replacement)
        return requests

    def _adopt(self, identity: ProcessIdentity):
        self.process_manager.set_known_identity(identity)
        self._commit_started(identity)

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
            self._poll_inflight = False
            self._poll_due_at = self._clock() + self.poll_interval
            generation = self._generation
            if sample.players is None:
                # REST is unknown/unavailable: keep the last-known roster and
                # never let an empty-looking failure trigger auto-stop.
                self._player_data = "unavailable"
                self._auto_stop, _decision = auto_stop.on_unavailable(self._auto_stop)
            else:
                players = list(sample.players)
                self._player_data = "ok"
                # The roster is authoritative in memory here. Writing it to
                # disk is a request, so a slow disk never holds this lock.
                persist = self._roster_persist_request_locked(
                    self.player_manager.update_players_from_server(players)
                )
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
        banned_players = list(self.banlist_manager.get_banned_players())
        self._publish_outside_state_lock(
            Event.SERVER_STATUS,
            lambda revision: {
                "revision": revision,
                "state": state,
                "playerData": self._player_data,
                "playerCount": self.player_manager.get_player_count(),
                "banned_players": banned_players,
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
            persist = self._roster_persist_request_locked(
                self.player_manager.mark_all_offline()
            )
            self._stopped_reconciled = True
            generation = self._generation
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
            self._state = LifecycleState.STOPPED
            self._identity = None
            self._generation += 1
            self._player_data = "unknown"
            self._stopped_reconciled = True
            self._auto_stop = auto_stop.AutoStopState()
            self.last_server_stopped_time = self._clock()
            self._poll_due_at = None
            self._poll_inflight = False
            persist = self._roster_persist_request_locked(
                self.player_manager.mark_all_offline()
            )
            self._server_version = None
            self._server_name = None
            self._uptime_seconds = None
            self._uptime_sampled_at = None
            self._telemetry_due_at = None
            generation = self._generation

        def release_identity():
            if stopped is not None:
                self.process_manager.clear_identity(stopped)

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
        return [persist]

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
