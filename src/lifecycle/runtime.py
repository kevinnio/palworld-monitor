"""Lifecycle runtime: queues, workers, command waiting and thread lifecycle.

Workers perform blocking I/O and submit messages. Only the single lifecycle
thread calls the supervisor; this module never mutates lifecycle state itself.

The launch/stop worker is the one worker that takes deferred work: process
launches and stops, the process scan a start is guarded by, and roster writes.
Running all of them on that single worker serialises process changes and keeps
player-file writes in commit order.
"""

import contextlib
import logging
import queue
import selectors
import socket
import threading
import time

from src.lifecycle.messages import (
    LaunchRequest,
    LaunchResult,
    LifecycleState,
    PollRequest,
    ProcessObservation,
    ProcessScanRequest,
    ProcessScanResult,
    ProcessSnapshot,
    PidFileRequest,
    RosterPersistRequest,
    RosterSample,
    SaveRequest,
    ServerUpdateProgress,
    ServerUpdateRequest,
    ServerUpdateResult,
    StopRequest,
    StopResult,
    TelemetryRequest,
    TelemetrySample,
)
from src.lifecycle.supervisor import Supervisor
from src.server_update import run_server_update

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
        update_runner=None,
    ):
        self._settings = settings
        self.supervisor = supervisor
        self.client = client
        self.process_manager = process_manager
        self.player_manager = player_manager
        # The build-update run: the real steamcmd invocation by default, an
        # injectable runner so tests can drive a stand-in binary.
        self._update_runner = update_runner or run_server_update

        self._observations: queue.Queue = queue.Queue()
        self._poll_requests: queue.Queue = queue.Queue()
        self._process_requests: queue.Queue = queue.Queue()
        self._telemetry_requests: queue.Queue = queue.Queue()
        self._telemetry_enabled = telemetry_enabled

        # The one auxiliary worker: telemetry, the one-shot release check, the
        # periodic build check and optional housekeeping all share it, so a
        # headless runtime starts no aux thread at all and a full install
        # starts exactly one.
        self._aux_wake = threading.Event()
        self._monitor_update_check = None
        self._monitor_update_interval = None
        self._server_update_monitor = None
        self._housekeeping = None
        self._housekeeping_interval = None
        self._auto_start = None
        self._detection_wake_send = None
        self._detection_wake_recv = None

        self._closing = threading.Event()
        self._started = False
        self._start_lock = threading.Lock()
        self._inline_lifecycle = False
        self._threads: dict[str, threading.Thread] = {}
        # The in-flight steamcmd process, so close() can end a stalled
        # download instead of waiting out its join budget.
        self._update_process = None

        # Bound the time close() waits for a worker; the process worker gets
        # longer because one LGSM launch or stop must finish first.
        self.worker_join_timeout = _WORKER_JOIN_TIMEOUT
        self.process_worker_join_timeout = _PROCESS_WORKER_JOIN_TIMEOUT

    def start(self, inline_lifecycle=False):
        """Start the workers. Idempotent.

        With *inline_lifecycle* the caller's own thread runs the supervisor
        loop through :meth:`run_lifecycle_until`; no ``palworld-lifecycle``
        thread is spawned. The default keeps the threaded behavior tests and
        standalone controllers rely on.
        """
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
            self._inline_lifecycle = bool(inline_lifecycle)
            self._closing.clear()
            self._aux_wake.clear()
            self._threads = {}
            if not self._inline_lifecycle:
                self._threads["palworld-lifecycle"] = threading.Thread(
                    target=self._supervisor_loop,
                    name="palworld-lifecycle",
                    daemon=True,
                )
            self._threads["palworld-detection"] = threading.Thread(
                target=self._detection_worker,
                name="palworld-detection",
                daemon=True,
            )
            self._threads["palworld-poll"] = threading.Thread(
                target=self._poll_worker, name="palworld-poll", daemon=True
            )
            self._threads["palworld-process"] = threading.Thread(
                target=self._process_worker, name="palworld-process", daemon=True
            )
            if self._aux_enabled():
                self._add_aux_thread_locked()
            for thread in self._threads.values():
                thread.start()

    def set_monitor_update_check(self, callback, interval_seconds=None):
        """Run *callback* once on the aux worker, then every *interval_seconds*.

        One registration covers the release check's startup run and its later
        ones: the first call happens as the worker starts, the rest on that
        worker's own deadline. ``interval_seconds=None`` keeps it a one-shot.
        """
        self._monitor_update_check = callback
        self._monitor_update_interval = interval_seconds
        self._ensure_aux_thread()

    def set_server_update_monitor(self, monitor):
        """Drive *monitor*'s periodic build checks on the aux worker."""
        self._server_update_monitor = monitor
        if monitor is not None:
            monitor.attach_wake(self._aux_wake.set)
        self._ensure_aux_thread()

    def set_housekeeping(self, callback, interval_seconds):
        """Run *callback* every *interval_seconds* on the aux worker."""
        self._housekeeping = callback
        self._housekeeping_interval = interval_seconds
        self._ensure_aux_thread()

    def set_auto_start_manager(self, manager):
        """Fold the auto-start listener into the detection worker."""
        self._auto_start = manager
        if manager is not None:
            manager.attach_runtime(self._wake_detection)

    def _aux_enabled(self):
        return bool(
            self._telemetry_enabled
            or self._server_update_monitor is not None
            or self._monitor_update_check is not None
            or self._housekeeping is not None
        )

    def _add_aux_thread_locked(self):
        if "palworld-aux" in self._threads:
            return
        self._threads["palworld-aux"] = threading.Thread(
            target=self._aux_worker, name="palworld-aux", daemon=True
        )

    def _ensure_aux_thread(self):
        """Start the aux worker, or wake it, when a task is registered late."""
        with self._start_lock:
            if not self._started or not self._aux_enabled():
                return
            if "palworld-aux" in self._threads:
                self._aux_wake.set()
                return
            self._add_aux_thread_locked()
            self._threads["palworld-aux"].start()

    def run_lifecycle_until(self, stop_event, poll_callback=None):
        """Run the supervisor loop on the calling thread until *stop_event*.

        Returns True when this runtime owns the loop inline; False lets a
        caller with a threaded controller keep parking instead.
        """
        if not self._started or not self._inline_lifecycle:
            return False
        self._supervisor_loop(
            stop_event=stop_event, poll_callback=poll_callback, max_wait=0.5
        )
        return True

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
            self._telemetry_requests.put(_SHUTDOWN)
            self._aux_wake.set()
            threads = list(self._threads.items())

        # Wake the detection selector immediately so close() never stalls for
        # `pollingRate` (which can be minutes or exceed worker_join_timeout).
        self._wake_detection()

        # A download still in flight is ended, not waited out: the process is
        # registered before the worker reads any output, and the registration
        # itself ends a process that was spawned after this point, so killing
        # here covers both sides of the race and the join below returns.
        self._kill_update_process()
        if self._server_update_monitor is not None:
            stop_monitor = getattr(self._server_update_monitor, "stop", None)
            if stop_monitor is not None:
                stop_monitor()

        process_worker_alive = False
        for name, thread in threads:
            if thread is threading.current_thread():
                continue
            timeout = self.worker_join_timeout
            if name == "palworld-process":
                timeout = self.process_worker_join_timeout
            thread.join(timeout=timeout)
            if name == "palworld-process":
                process_worker_alive = thread.is_alive()
            if thread.is_alive():
                logging.warning(f"Thread {thread.name} did not stop in time")

        # A live worker drains queued roster writes in commit order after the
        # older write finishes. Flushing here too could let that older write
        # overwrite the newer one when the worker finally returns.
        if not process_worker_alive:
            self._flush_pending_roster_writes()

        close_process_manager = getattr(self.process_manager, "close", None)
        if close_process_manager is not None:
            close_process_manager()

    def _flush_pending_roster_writes(self):
        """Write the newest roster the process worker did not reach.

        This runs only after the process worker has stopped. A worker that is
        still busy is left to drain its queue in commit order instead, so an
        older write can never finish after a newer flush.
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

    def submit_observation(self, item) -> bool:
        """Hand a message to the lifecycle thread without waiting for an answer.

        Used by work that starts off the lifecycle thread and only has to be
        committed by it — a finished build check — so that thread stays the
        only writer and publisher of state. Work that needs a result goes
        through ``submit_command``.
        """
        if not self._started or self._closing.is_set():
            logging.warning("Controller is not running; observation ignored")
            return False
        self._observations.put(item)
        return True

    # ------------------------------------------------------------------
    # Lifecycle thread
    # ------------------------------------------------------------------

    def _supervisor_loop(self, stop_event=None, poll_callback=None, max_wait=None):
        while not self._closing.is_set():
            if stop_event is not None and stop_event.is_set():
                break
            if poll_callback is not None and not poll_callback():
                break
            timeout = self.supervisor.next_timeout()
            if max_wait is not None:
                # Bounded so a signal (or a dashboard check) is honoured even
                # while no observation is due. Windows delivers console events
                # on this same thread.
                timeout = max_wait if timeout is None else min(timeout, max_wait)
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
        if self._closing.is_set() and not isinstance(request, RosterPersistRequest):
            return
        if isinstance(request, PollRequest):
            self._poll_requests.put(request)
        elif isinstance(request, TelemetryRequest):
            self._telemetry_requests.put(request)
            self._aux_wake.set()
        elif isinstance(
            request,
            (
                LaunchRequest,
                StopRequest,
                ProcessScanRequest,
                PidFileRequest,
                RosterPersistRequest,
                SaveRequest,
                ServerUpdateRequest,
            ),
        ):
            self._process_requests.put(request)
        else:
            logging.warning(f"Ignoring unknown lifecycle request: {request!r}")

    # ------------------------------------------------------------------
    # Workers: blocking I/O only
    # ------------------------------------------------------------------

    def _detection_worker(self):
        """Observe the process and wait on the game port in the same thread.

        A selector owns both waits: the periodic process observation and, when
        auto-start is attached, the UDP game port plus the wake-up pair. No
        auto-start thread and no fixed poll interval for the socket.
        """
        selector = selectors.DefaultSelector()
        wake_read, wake_write = socket.socketpair()
        wake_read.setblocking(False)
        wake_write.setblocking(False)
        self._detection_wake_recv = wake_read
        self._detection_wake_send = wake_write
        selector.register(wake_read, selectors.EVENT_READ, "wake")
        registered_sock = None
        next_observe_at = time.monotonic()
        try:
            while not self._closing.is_set():
                auto = self._auto_start
                registered_sock = self._sync_auto_start(selector, auto, registered_sock)
                next_observe_at = self._detection_observation(next_observe_at)
                timeout = self._detection_timeout(next_observe_at, auto)
                try:
                    events = selector.select(timeout)
                except (KeyError, ValueError, OSError):
                    continue
                self._handle_detection_events(events, auto, wake_read)
        finally:
            if registered_sock is not None:
                with contextlib.suppress(KeyError, ValueError, OSError):
                    selector.unregister(registered_sock)
            selector.close()
            wake_read.close()
            wake_write.close()
            self._detection_wake_recv = None
            self._detection_wake_send = None

    @staticmethod
    def _sync_auto_start(selector, auto, registered_sock):
        """Bind the game port when due, then sync selector registration."""
        if auto is None:
            return registered_sock
        if (
            auto.sock is None
            and auto.bind_due(time.monotonic())
            and not auto.open_palworld_port_socket()
        ):
            auto.note_bind_failure(time.monotonic())
        sock = auto.sock
        if registered_sock is not None and registered_sock is not sock:
            with contextlib.suppress(KeyError, ValueError, OSError):
                selector.unregister(registered_sock)
            registered_sock = None
        if sock is not None and registered_sock is None:
            try:
                selector.register(sock, selectors.EVENT_READ, "udp")
                registered_sock = sock
            except (KeyError, ValueError, OSError):
                registered_sock = None
        return registered_sock

    def _detection_observation(self, next_observe_at):
        if time.monotonic() < next_observe_at:
            return next_observe_at
        try:
            generation = self.supervisor.generation
            snapshot = self.process_manager.observe()
            self._observations.put(ProcessObservation(generation, snapshot))
        except Exception:
            logging.exception("Process detection failed")
        return time.monotonic() + self._settings.palserver.pollingRate

    @staticmethod
    def _detection_timeout(next_observe_at, auto):
        deadlines = [next_observe_at]
        if auto is not None:
            bind_at = auto.bind_due_at()
            if bind_at is not None:
                deadlines.append(bind_at)
        return max(0.0, min(deadlines) - time.monotonic())

    def _handle_detection_events(self, events, auto, wake_read):
        for key, _mask in events:
            if key.data == "wake":
                self._drain_detection_wake(wake_read)
            elif key.data == "udp" and auto is not None:
                try:
                    auto.handle_readable_socket()
                except Exception:
                    logging.exception("Auto-start packet handling failed")

    def _wake_detection(self):
        sock = self._detection_wake_send
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.send(b"\0")

    @staticmethod
    def _drain_detection_wake(sock):
        while True:
            try:
                if not sock.recv(4096):
                    return
            except (BlockingIOError, OSError):
                return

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
        while True:
            request = self._process_requests.get()
            if request is _SHUTDOWN:
                if self._closing.is_set():
                    # The lifecycle thread can commit just as close begins.
                    # Drain those roster writes even if they were queued after
                    # the marker; never let an older write win afterwards.
                    while True:
                        try:
                            pending = self._process_requests.get_nowait()
                        except queue.Empty:
                            break
                        if isinstance(pending, RosterPersistRequest):
                            self._run_roster_write(pending)
                break

            if self._closing.is_set() and not isinstance(request, RosterPersistRequest):
                # Do not start new process operations during shutdown. Roster
                # writes already committed must still drain in queue order.
                continue

            if isinstance(request, LaunchRequest):
                self._run_launch(request)
            elif isinstance(request, StopRequest):
                self._run_stop(request)
            elif isinstance(request, ProcessScanRequest):
                self._run_process_scan(request)
            elif isinstance(request, PidFileRequest):
                self._run_pid_file(request)
            elif isinstance(request, RosterPersistRequest):
                self._run_roster_write(request)
            elif isinstance(request, SaveRequest):
                self._run_save(request)
            elif isinstance(request, ServerUpdateRequest):
                self._run_server_update(request)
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
        except Exception as exc:
            logging.exception("Process scan for a start failed")
            # Unknown is not empty: the supervisor must refuse this launch.
            snapshot = ProcessSnapshot(
                tracked=None,
                tracked_running=False,
                found=None,
                error=str(exc) or "process scan failed",
            )
        self._observations.put(ProcessScanResult(request.generation, snapshot))

    def _run_pid_file(self, request: PidFileRequest):
        try:
            self.process_manager.persist_identity(request.identity)
        except Exception:
            logging.exception("PID file persistence failed")

    def _run_roster_write(self, request: RosterPersistRequest):
        writer = getattr(self.player_manager, "write_player_data", None)
        if writer is None:
            return
        try:
            writer(request.players)
        except Exception:
            logging.exception("Roster persistence failed")

    def _run_server_update(self, request: ServerUpdateRequest):
        """One build update on the shared process worker, no new thread.

        Progress records go back through the observations queue so the
        supervisor — the only writer of state — commits and publishes them.
        The world save ran ahead of this, with the stop request that let the
        update fire (see ``_run_save``).

        The request is armed from ``STOPPED`` at one generation; the shared
        worker may reach it later, so the state and generation are checked
        again before steamcmd is launched. A server that came up in between
        must not have its files replaced under it.
        """
        if (
            self.supervisor.state != LifecycleState.STOPPED
            or self.supervisor.generation != request.generation
        ):
            logging.warning(
                "The server is no longer stopped; skipping the queued build update"
            )
            self._observations.put(
                ServerUpdateResult(
                    request.generation, False, "the server is no longer stopped"
                )
            )
            return

        def report(record):
            self._observations.put(
                ServerUpdateProgress(
                    request.generation,
                    record.phase,
                    record.percent,
                    record.bytes_done,
                    record.bytes_total,
                    record.elapsed_seconds,
                )
            )

        def register(process):
            self._update_process = process
            if self._closing.is_set():
                # close() began between the spawn and the registration: end
                # the download instead of leaking an orphan.
                self._kill_update_process(process)

        try:
            ok, error = self._update_runner(
                request.steamcmd_path,
                request.install_dir,
                validate=request.validate,
                progress=report,
                on_process=register,
                known_full_total=request.known_full_total,
                expected_build=request.expected_build,
            )
        except Exception:
            logging.exception("Server update failed")
            ok, error = False, "the update could not be started"
        finally:
            self._update_process = None
        self._observations.put(ServerUpdateResult(request.generation, ok, error))

    def _run_save(self, request: SaveRequest):
        """One world save while the server is still up, ahead of its stop.

        Pocketpair documents no final save on shutdown, and the update is the
        one place a lost world would be blamed on the monitor — so the save
        rides the process worker's order in front of the stop request, while
        REST can still confirm it. The save is only the update's own: a
        failure is non-fatal, the download carries on, and the log names that
        the save did not confirm.
        """
        try:
            confirmed = self.client.save_server()
        except Exception:
            confirmed = False
            logging.exception("Save before the server update raised")
        if confirmed:
            logging.info("Saved the world before the server update")
        else:
            logging.warning(
                "The save before the server update did not confirm; "
                "continuing with the download"
            )

    def _kill_update_process(self, process=None):
        process = process or self._update_process
        if process is None:
            return
        with contextlib.suppress(OSError):
            process.kill()

    def _aux_worker(self):
        """The one background worker for slow, non-lifecycle work.

        Telemetry, the monitor release check (at startup and every configured
        interval), the periodic build check and optional housekeeping share this
        thread. Telemetry requests wake it immediately; the release check, the
        build check and housekeeping use their own deadlines. It stays separate
        from ``palworld-poll``, so a blocked REST call here never delays roster
        polling.
        """
        monitor = self._server_update_monitor
        next_update_at = time.monotonic() if monitor is not None else None
        next_housekeeping_at = None
        if self._housekeeping is not None and self._housekeeping_interval:
            next_housekeeping_at = time.monotonic() + self._housekeeping_interval
        next_release_at = None
        release_check_done = False

        while not self._closing.is_set():
            # Clear before checking work so a wake arriving while work runs
            # stays set and prevents a lost wakeup on the wait below.
            self._aux_wake.clear()

            next_release_at, release_check_done = self._release_check_if_due(
                next_release_at, release_check_done
            )

            monitor = self._server_update_monitor
            if monitor is not None and next_update_at is None:
                next_update_at = time.monotonic()
            if self._housekeeping is not None and next_housekeeping_at is None:
                next_housekeeping_at = time.monotonic() + (
                    self._housekeeping_interval or 1
                )

            now = time.monotonic()
            if monitor is not None and (
                monitor.check_requested() or now >= next_update_at
            ):
                try:
                    monitor.run_one_check()
                except Exception:
                    logging.exception("PalServer build check failed")
                next_update_at = time.monotonic() + monitor.next_check_delay()

            if (
                self._housekeeping is not None
                and next_housekeeping_at is not None
                and time.monotonic() >= next_housekeeping_at
            ):
                try:
                    self._housekeeping()
                except Exception:
                    logging.exception("Lifecycle housekeeping failed")
                next_housekeeping_at = time.monotonic() + (
                    self._housekeeping_interval or 1
                )

            while True:
                try:
                    request = self._telemetry_requests.get_nowait()
                except queue.Empty:
                    break
                if request is _SHUTDOWN or self._closing.is_set():
                    return
                self._run_telemetry(request)

            if self._closing.is_set():
                break

            deadlines = [
                deadline
                for deadline in (next_release_at, next_update_at, next_housekeeping_at)
                if deadline is not None
            ]
            timeout = max(0.0, min(deadlines) - time.monotonic()) if deadlines else None
            self._aux_wake.wait(timeout=timeout)

    def _release_check_if_due(self, next_release_at, done):
        """Run the monitor release check on its deadline, once per cadence.

        The first call is due as the worker starts; later ones follow
        ``updateCheck.checkInterval``. Returns the deadline and whether the
        one-shot registration is spent.
        """
        callback = self._monitor_update_check
        if callback is None or done:
            return next_release_at, done
        if next_release_at is None:
            next_release_at = time.monotonic()
        if time.monotonic() < next_release_at:
            return next_release_at, done
        try:
            callback()
        except Exception:
            logging.exception("The monitor release check failed")
        if self._monitor_update_interval:
            return time.monotonic() + float(self._monitor_update_interval), False
        return None, True

    def _run_telemetry(self, request):
        if request.generation != self.supervisor.generation:
            return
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
