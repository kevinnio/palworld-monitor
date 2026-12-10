"""Lifecycle runtime: queues, workers, command waiting and thread lifecycle.

Workers perform blocking I/O and submit messages. Only the single lifecycle
thread calls the supervisor; this module never mutates lifecycle state itself.

The launch/stop worker is the one worker that takes deferred work: process
launches and stops, the process scan a start is guarded by, and roster writes.
Running all of them on that single worker serialises process changes and keeps
player-file writes in commit order.
"""

import logging
import queue
import threading

from src.lifecycle.messages import (
    LaunchRequest,
    LaunchResult,
    LifecycleState,
    PollRequest,
    ProcessObservation,
    ProcessScanRequest,
    ProcessScanResult,
    ProcessSnapshot,
    RosterPersistRequest,
    RosterSample,
    StopRequest,
    StopResult,
    TelemetryRequest,
    TelemetrySample,
)
from src.lifecycle.supervisor import Supervisor

_SHUTDOWN = object()
_WORKER_JOIN_TIMEOUT = 5
# One LGSM command plus its startup detection; a launch or stop must finish
# before close() returns, or it would act on a server we just shut down. The
# deferred roster writes share this worker, so the same join flushes them.
_PROCESS_WORKER_JOIN_TIMEOUT = 150


class LifecycleRuntime:
    def __init__(
        self,
        supervisor: Supervisor,
        client,
        process_manager,
        settings,
        *,
        telemetry_enabled=False,
        player_manager=None,
    ):
        self._settings = settings
        self.supervisor = supervisor
        self.client = client
        self.process_manager = process_manager
        self.player_manager = player_manager

        self._observations: queue.Queue = queue.Queue()
        self._poll_requests: queue.Queue = queue.Queue()
        self._process_requests: queue.Queue = queue.Queue()
        self._telemetry_requests: queue.Queue = queue.Queue()
        self._telemetry_enabled = telemetry_enabled

        self._closing = threading.Event()
        self._started = False
        self._start_lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}

        # Bound the time close() waits for a worker; the process worker gets
        # longer because one LGSM launch or stop must finish first.
        self.worker_join_timeout = _WORKER_JOIN_TIMEOUT
        self.process_worker_join_timeout = _PROCESS_WORKER_JOIN_TIMEOUT

    def start(self):
        """Start the lifecycle thread and workers. Idempotent."""
        with self._start_lock:
            if self._started:
                return

            if any(thread.is_alive() for thread in self._threads.values()):
                raise RuntimeError("Lifecycle workers are still shutting down")

            # No workers remain. Preserve pending work, not shutdown markers.
            for requests in (
                self._observations,
                self._poll_requests,
                self._process_requests,
                self._telemetry_requests,
            ):
                for _ in range(requests.qsize()):
                    request = requests.get_nowait()
                    if request is not _SHUTDOWN:
                        requests.put(request)

            self._started = True
            self._closing.clear()
            self._threads = {
                "palworld-lifecycle": threading.Thread(
                    target=self._supervisor_loop,
                    name="palworld-lifecycle",
                    daemon=True,
                ),
                "palworld-detection": threading.Thread(
                    target=self._detection_worker,
                    name="palworld-detection",
                    daemon=True,
                ),
                "palworld-poll": threading.Thread(
                    target=self._poll_worker, name="palworld-poll", daemon=True
                ),
                "palworld-process": threading.Thread(
                    target=self._process_worker, name="palworld-process", daemon=True
                ),
            }
            if self._telemetry_enabled:
                self._threads["palworld-telemetry"] = threading.Thread(
                    target=self._telemetry_worker,
                    name="palworld-telemetry",
                    daemon=True,
                )
            for thread in self._threads.values():
                thread.start()

    def close(self):
        """Stop the workers and release process resources. Idempotent."""
        with self._start_lock:
            if not self._started:
                return
            self._started = False
            self._closing.set()
            self._observations.put(_SHUTDOWN)
            for requests in (self._poll_requests, self._process_requests):
                requests.put(_SHUTDOWN)
            if self._telemetry_enabled:
                self._telemetry_requests.put(_SHUTDOWN)
            threads = list(self._threads.items())

        for name, thread in threads:
            if thread is threading.current_thread():
                continue
            timeout = self.worker_join_timeout
            if name == "palworld-process":
                timeout = self.process_worker_join_timeout
            thread.join(timeout=timeout)
            if thread.is_alive():
                logging.warning(f"Thread {thread.name} did not stop in time")

        self._flush_pending_roster_writes()

        close_process_manager = getattr(self.process_manager, "close", None)
        if close_process_manager is not None:
            close_process_manager()

    def _flush_pending_roster_writes(self):
        """Write the newest roster the process worker did not reach.

        Runs after the workers are joined, so this thread is the only writer
        and player-file writes stay in commit order: a committed roster is
        never lost when the app stops. A worker still busy past its join
        timeout can finish an older write afterwards, which is the same
        trade-off a late launch or stop already makes.
        """
        writer = getattr(self.player_manager, "write_player_data", None)
        if writer is None:
            return
        latest = None
        deferred = []
        while True:
            try:
                request = self._process_requests.get_nowait()
            except queue.Empty:
                break
            if isinstance(request, RosterPersistRequest):
                latest = request
            elif request is not _SHUTDOWN:
                deferred.append(request)
        for request in deferred:
            self._process_requests.put(request)
        if latest is None:
            return
        try:
            writer(latest.players)
        except Exception:
            logging.exception("Roster persistence failed")

    def submit_command(self, command) -> bool:
        if not self._started or self._closing.is_set():
            logging.warning("Controller is not running; command ignored")
            return False
        self._observations.put(command)
        if not command.done.wait(timeout=5):
            logging.error("Lifecycle command timed out")
            return False
        return command.result

    # ------------------------------------------------------------------
    # Lifecycle thread
    # ------------------------------------------------------------------

    def _supervisor_loop(self):
        while not self._closing.is_set():
            timeout = self.supervisor.next_timeout()
            try:
                item = self._observations.get(timeout=timeout)
            except queue.Empty:
                try:
                    requests = self.supervisor.on_tick()
                except Exception:
                    logging.exception("Lifecycle supervisor tick failed")
                    continue
            else:
                if item is _SHUTDOWN:
                    break
                try:
                    requests = self.supervisor.handle(item)
                except Exception:
                    logging.exception(
                        "Lifecycle supervisor failed to handle an observation"
                    )
                    continue
            for request in requests:
                self._dispatch(request)

    def _dispatch(self, request):
        if isinstance(request, PollRequest):
            self._poll_requests.put(request)
        elif isinstance(request, TelemetryRequest):
            self._telemetry_requests.put(request)
        elif isinstance(
            request,
            (LaunchRequest, StopRequest, ProcessScanRequest, RosterPersistRequest),
        ):
            self._process_requests.put(request)
        else:
            logging.warning(f"Ignoring unknown lifecycle request: {request!r}")

    # ------------------------------------------------------------------
    # Workers: blocking I/O only
    # ------------------------------------------------------------------

    def _detection_worker(self):
        while not self._closing.is_set():
            try:
                generation = self.supervisor.generation
                snapshot = self.process_manager.observe()
                self._observations.put(ProcessObservation(generation, snapshot))
            except Exception:
                logging.exception("Process detection failed")
            self._closing.wait(self._settings.palserver.pollingRate)

    def _poll_worker(self):
        while not self._closing.is_set():
            request = self._poll_requests.get()
            if request is _SHUTDOWN:
                break
            try:
                players = self.client.get_player_names(
                    expect_unavailable=self.supervisor.state != LifecycleState.RUNNING
                )
            except Exception:
                logging.exception("REST poll failed")
                players = None
            self._observations.put(
                RosterSample(request.generation, request.identity, request.seq, players)
            )

    def _process_worker(self):
        # Serialize process changes, including a restart after an observed exit
        # while the previous stop command is still returning. Roster writes
        # ride the same queue, so the player file follows commit order.
        while not self._closing.is_set():
            request = self._process_requests.get()
            if request is _SHUTDOWN:
                break

            if self._closing.is_set():
                self._process_requests.put(request)
                break

            if isinstance(request, LaunchRequest):
                self._run_launch(request)
            elif isinstance(request, StopRequest):
                self._run_stop(request)
            elif isinstance(request, ProcessScanRequest):
                self._run_process_scan(request)
            elif isinstance(request, RosterPersistRequest):
                self._run_roster_write(request)
            else:
                logging.warning(f"Ignoring unknown process request: {request!r}")

    def _run_launch(self, request: LaunchRequest):
        try:
            identity = self.process_manager.launch_process(
                self._settings.palserver.exePath,
                self._settings.palserver.exeArguments,
            )
        except Exception:
            logging.exception("Server launch failed")
            identity = None
        self._observations.put(LaunchResult(request.generation, identity))

    def _run_stop(self, request: StopRequest):
        try:
            stopped = self.process_manager.terminate_process(request.identity)
        except Exception:
            logging.exception("Server termination failed")
            stopped = False
        self._observations.put(
            StopResult(request.generation, request.identity, stopped)
        )

    def _run_process_scan(self, request: ProcessScanRequest):
        try:
            snapshot = self.process_manager.observe()
        except Exception:
            logging.exception("Process scan for a start failed")
            # Reporting no process lets the start proceed; a launch failure
            # returns to STOPPED, and detection keeps watching the process.
            snapshot = ProcessSnapshot(tracked=None, tracked_running=False, found=None)
        self._observations.put(ProcessScanResult(request.generation, snapshot))

    def _run_roster_write(self, request: RosterPersistRequest):
        writer = getattr(self.player_manager, "write_player_data", None)
        if writer is None:
            return
        try:
            writer(request.players)
        except Exception:
            logging.exception("Roster persistence failed")

    def _telemetry_worker(self):
        while not self._closing.is_set():
            request = self._telemetry_requests.get()
            if request is _SHUTDOWN or self._closing.is_set():
                break

            if request.generation != self.supervisor.generation:
                continue

            sample = self._fetch_telemetry(request)
            if sample is not None:
                self._observations.put(sample)

    def _fetch_telemetry(self, request):
        version = None
        server_name = None
        # A stop that committed while this request was in flight explains a
        # failed call: the API is expected to be absent.
        expected_absent = self.supervisor.state != LifecycleState.RUNNING
        if request.needs_version:
            try:
                version, server_name = self.client.get_server_info(
                    expect_unavailable=expected_absent
                )
            except Exception:
                logging.exception("Server info request failed")

        if self._closing.is_set():
            return None

        try:
            uptime = self.client.get_server_uptime(expect_unavailable=expected_absent)
        except Exception:
            logging.exception("Server uptime request failed")
            uptime = None

        return TelemetrySample(request, version, uptime, server_name=server_name)
