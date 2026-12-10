"""Direct tests for synchronous supervisor message handling."""

import logging
import threading
from types import SimpleNamespace

import pytest

from src.banlist_manager import BanlistManager
from src.events import Event, EventBus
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
    ServerUpdateCheck,
    ServerUpdateCommand,
    ServerUpdateProgress,
    ServerUpdateResult,
    SaveRequest,
    StartCommand,
    StopCommand,
    StopRequest,
    StopResult,
    TelemetryRequest,
    TelemetrySample,
)
from src.lifecycle.supervisor import Supervisor
from src.player_manager import PlayerManager
from test.support import FakeClock, FakeProcessManager


@pytest.fixture
def env(settings, tmp_path, request):
    settings.palserver.pollingRate = 0.01
    settings.autoStop.enabled = False
    settings.autoStop.stopDelay = 60
    bus = EventBus()
    pm = FakeProcessManager()
    players = PlayerManager(
        settings=settings, bus=bus, data_file=str(tmp_path / "players.json")
    )
    bans = BanlistManager(
        settings=settings, bus=bus, banlist_path=str(tmp_path / "banlist.txt")
    )
    clock = FakeClock()
    supervisor = Supervisor(
        pm,
        players,
        bans,
        bus,
        settings=settings,
        clock=clock,
        telemetry_enabled=getattr(request, "param", False),
    )
    supervisor.poll_interval = 0
    supervisor.server_starting_cooldown = 0
    supervisor.server_stopping_cooldown = 0
    events = []
    bus.subscribe(
        Event.SERVER_STARTED, lambda d: events.append((Event.SERVER_STARTED, d))
    )
    bus.subscribe(
        Event.SERVER_STOPPED, lambda d: events.append((Event.SERVER_STOPPED, d))
    )
    bus.subscribe(
        Event.SERVER_STATUS, lambda d: events.append((Event.SERVER_STATUS, d))
    )
    bus.subscribe(
        Event.LIFECYCLE_CHANGED,
        lambda d: events.append((Event.LIFECYCLE_CHANGED, d)),
    )
    return SimpleNamespace(
        supervisor=supervisor,
        pm=pm,
        players=players,
        bus=bus,
        clock=clock,
        events=events,
    )


def start_running(env, identity=None):
    identity = identity or ProcessIdentity(1001, 10.0)
    env.pm.identity = identity
    env.pm.alive.add(identity.pid)
    env.pm.found = identity
    env.supervisor.handle(ProcessObservation(0, env.pm.observe()))
    assert env.supervisor.state == LifecycleState.RUNNING
    return identity


def events_of(env, event_type):
    return [data for kind, data in env.events if kind == event_type]


class TestSupervisor:
    @pytest.mark.parametrize("env", [True], indirect=True)
    def test_telemetry_retries_caches_version_and_clears_across_generations(self, env):
        start_running(env)
        supervisor = env.supervisor

        def telemetry_request():
            return next(
                r for r in supervisor.on_tick() if isinstance(r, TelemetryRequest)
            )

        first = telemetry_request()
        assert first.needs_version
        supervisor.handle(TelemetrySample(first, None, None))
        env.clock.advance(29)
        assert not any(isinstance(r, TelemetryRequest) for r in supervisor.on_tick())
        env.clock.advance(1)
        retry = telemetry_request()
        assert retry.needs_version
        supervisor.handle(
            TelemetrySample(retry, "v1.0.4", 0, server_name="Palpagos Island")
        )
        snapshot = supervisor.get_snapshot()
        assert snapshot["palServerVersion"] == "v1.0.4"
        assert snapshot["palServerName"] == "Palpagos Island"
        assert snapshot["uptimeSeconds"] == 0
        assert (
            events_of(env, Event.SERVER_STATUS)[-1]["revision"] == snapshot["revision"]
        )

        env.clock.advance(30)
        refresh = telemetry_request()
        assert not refresh.needs_version
        supervisor.handle(TelemetrySample(refresh, None, None))
        assert supervisor.get_snapshot()["palServerVersion"] == "v1.0.4"
        assert supervisor.get_snapshot()["palServerName"] == "Palpagos Island"
        assert supervisor.get_snapshot()["uptimeSeconds"] is None

        env.clock.advance(30)
        late = telemetry_request()
        stop = supervisor.handle(StopCommand())[0]
        stopped = env.pm.terminate_process(stop.identity)
        supervisor.handle(StopResult(stop.generation, stop.identity, stopped))
        assert supervisor.get_snapshot()["palServerVersion"] is None
        assert supervisor.get_snapshot()["palServerName"] is None
        assert supervisor.get_snapshot()["uptimeSeconds"] is None

        launch = supervisor.handle(StartCommand())[0]
        supervisor.handle(LaunchResult(launch.generation, ProcessIdentity(2001, 20.0)))
        supervisor.handle(
            TelemetrySample(late, "v1.0.4", 90, server_name="Palpagos Island")
        )
        assert supervisor.get_snapshot()["palServerVersion"] is None
        assert supervisor.get_snapshot()["palServerName"] is None
        assert supervisor.get_snapshot()["uptimeSeconds"] is None
        assert telemetry_request().needs_version

    @pytest.mark.parametrize("env", [True], indirect=True)
    def test_snapshot_reports_uptime_as_of_the_read_between_samples(self, env):
        """One REST sample per 30 s, but every snapshot states current uptime."""
        start_running(env)
        supervisor = env.supervisor

        request = next(
            r for r in supervisor.on_tick() if isinstance(r, TelemetryRequest)
        )
        supervisor.handle(
            TelemetrySample(request, "v1.0.4", 90, server_name="Palpagos Island")
        )
        assert supervisor.get_snapshot()["uptimeSeconds"] == 90

        # No new sample yet; a commit read 12 s later reports 102, not the
        # 12 s-old sample, and it did not wait for the REST cadence.
        env.clock.advance(12)
        assert not any(isinstance(r, TelemetryRequest) for r in supervisor.on_tick())
        assert supervisor.get_snapshot()["uptimeSeconds"] == 102
        # The stored sample is untouched: the age is derived at read time.
        assert supervisor._uptime_seconds == 90

        # At the next cadence the new sample re-bases the counter forwards.
        env.clock.advance(18)
        refresh = next(
            r for r in supervisor.on_tick() if isinstance(r, TelemetryRequest)
        )
        supervisor.handle(TelemetrySample(refresh, None, 130))
        assert supervisor.get_snapshot()["uptimeSeconds"] == 130

        # A restart clears the sample, so the next run legitimately starts over.
        stop = supervisor.handle(StopCommand())[0]
        env.pm.terminate_process(stop.identity)
        supervisor.handle(StopResult(stop.generation, stop.identity, True))
        assert supervisor.get_snapshot()["uptimeSeconds"] is None
        assert supervisor._uptime_sampled_at is None

    def test_snapshot_reports_auto_stop_countdown_only_while_empty(self, env, settings):
        settings.autoStop.enabled = True
        settings.autoStop.stopDelay = 120
        identity = start_running(env)
        generation = env.supervisor.generation

        assert env.supervisor.get_snapshot()["autoStopRemainingSeconds"] is None

        # Past the 30s startup guard, an empty roster arms the countdown.
        env.clock.advance(31)
        env.supervisor.handle(RosterSample(generation, identity, 1, []))
        assert env.supervisor.get_snapshot()["autoStopRemainingSeconds"] == 120

        env.clock.advance(45)
        assert env.supervisor.get_snapshot()["autoStopRemainingSeconds"] == 75

        # An unreadable roster clears the countdown: the server cannot confirm
        # it is empty, so no stop is being counted down to.
        env.supervisor.handle(RosterSample(generation, identity, 3, None))
        assert env.supervisor.get_snapshot()["playerData"] == "unavailable"
        assert env.supervisor.get_snapshot()["autoStopRemainingSeconds"] is None

        # A player joining cancels the countdown.
        env.supervisor.handle(
            RosterSample(generation, identity, 2, [["P1", "uid1", "111", "10"]])
        )
        assert env.supervisor.get_snapshot()["autoStopRemainingSeconds"] is None

    def test_startup_reconcile_publishes_stopped_for_auto_start(self, env):
        empty = ProcessSnapshot(tracked=None, tracked_running=False, found=None)

        env.supervisor.handle(ProcessObservation(0, empty))

        stopped = events_of(env, Event.SERVER_STOPPED)
        assert len(stopped) == 1
        assert stopped[0]["state"] == LifecycleState.STOPPED
        assert stopped[0]["pid"] is None

        # Reconciliation happens once, not on every empty scan.
        env.supervisor.handle(ProcessObservation(0, empty))
        assert len(events_of(env, Event.SERVER_STOPPED)) == 1

    def test_disabled_auto_stop_never_arms_or_stops(self, env, settings):
        """autoStop.enabled: false — an idle empty server stays up indefinitely."""
        settings.autoStop.enabled = False
        start_running(env)

        for seq in (1, 2, 3):
            env.clock.advance(settings.autoStop.stopDelay + 60)
            env.supervisor.handle(
                RosterSample(env.supervisor.generation, env.pm.identity, seq, [])
            )
            requests = env.supervisor.on_tick()

            assert not any(isinstance(item, StopRequest) for item in requests)
            assert env.supervisor.auto_stop_deadline is None

        assert env.supervisor.state == LifecycleState.RUNNING
        assert env.pm.terminate_calls == []

    def test_start_requests_the_guard_scan_then_a_launch(self, env):
        command = StartCommand()
        requests = env.supervisor.handle(command)

        assert command.result is True
        assert command.reason is None
        assert len(requests) == 1
        assert isinstance(requests[0], ProcessScanRequest)
        assert env.supervisor.state == LifecycleState.STARTING
        assert events_of(env, Event.LIFECYCLE_CHANGED)[0]["state"] == (
            LifecycleState.STARTING
        )

        scan = requests[0]
        launch = env.supervisor.handle(
            ProcessScanResult(
                scan.generation,
                ProcessSnapshot(tracked=None, tracked_running=False, found=None),
            )
        )[0]
        assert isinstance(launch, LaunchRequest)

        identity = ProcessIdentity(2001, 20.0)
        env.pm.set_known_identity(identity)
        env.supervisor.handle(LaunchResult(launch.generation, identity))

        assert env.supervisor.state == LifecycleState.RUNNING
        assert events_of(env, Event.SERVER_STARTED)[0]["pid"] == identity.pid
        ticks = env.supervisor.on_tick()
        assert len(ticks) == 1
        assert isinstance(ticks[0], PollRequest)

    def test_start_scan_adopts_a_live_tracked_process(self, env):
        tracked = ProcessIdentity(1001, 10.0)
        env.pm.identity = tracked
        env.pm.alive.add(tracked.pid)

        scan = env.supervisor.handle(StartCommand())[0]
        requests = env.supervisor.handle(
            ProcessScanResult(
                scan.generation,
                ProcessSnapshot(tracked=tracked, tracked_running=True, found=tracked),
            )
        )

        assert env.supervisor.state == LifecycleState.RUNNING
        assert env.pm.launch_calls == []
        assert env.pm.tracked_identity == tracked
        assert requests == []
        assert events_of(env, Event.SERVER_STOPPED) == []
        assert events_of(env, Event.SERVER_STARTED)[-1]["pid"] == tracked.pid

    def test_start_scan_refuses_unconfirmed_live_tracked_pid(self, env):
        tracked = ProcessIdentity(1001, 10.0)
        env.pm.identity = tracked
        env.pm.alive.add(tracked.pid)

        scan = env.supervisor.handle(StartCommand())[0]
        requests = env.supervisor.handle(
            ProcessScanResult(
                scan.generation,
                ProcessSnapshot(tracked=tracked, tracked_running=True, found=None),
            )
        )

        assert env.supervisor.state == LifecycleState.STOPPED
        assert env.pm.launch_calls == []
        assert env.pm.tracked_identity == tracked
        assert isinstance(requests[0], RosterPersistRequest)

    def test_a_late_start_scan_answer_is_discarded(self, env):
        scan = env.supervisor.handle(StartCommand())[0]
        # The start is resolved by a confirmed exit, so its scan is stale.
        env.supervisor.handle(LaunchResult(scan.generation, None))
        assert env.supervisor.state == LifecycleState.STOPPED

        assert (
            env.supervisor.handle(
                ProcessScanResult(
                    scan.generation,
                    ProcessSnapshot(tracked=None, tracked_running=False, found=None),
                )
            )
            == []
        )
        assert env.supervisor.state == LifecycleState.STOPPED

    def test_roster_commit_updates_snapshot(self, env):
        start_running(env)
        generation = env.supervisor.generation
        identity = env.pm.identity

        env.supervisor.handle(
            RosterSample(
                generation,
                identity,
                1,
                [["P1", "uid1", "111", "10"]],
            )
        )

        snapshot = env.supervisor.get_snapshot()
        assert snapshot["state"] == LifecycleState.RUNNING
        assert snapshot["playerData"] == "ok"
        assert snapshot["playerCount"] == 1
        assert snapshot["players"][0]["steam_id"] == "111"
        assert events_of(env, Event.SERVER_STATUS)[-1]["playerCount"] == 1

    def test_stale_process_observation_cannot_adopt_after_down(self, env):
        identity = start_running(env)
        old_generation = env.supervisor.generation
        stale_snapshot = ProcessSnapshot(
            tracked=identity, tracked_running=True, found=identity
        )

        stop = StopCommand()
        requests = env.supervisor.handle(stop)
        assert isinstance(requests[0], StopRequest)
        env.supervisor.handle(StopResult(requests[0].generation, identity, True))
        assert env.supervisor.state == LifecycleState.STOPPED
        started_before = len(events_of(env, Event.SERVER_STARTED))

        env.supervisor.handle(ProcessObservation(old_generation, stale_snapshot))

        assert env.supervisor.state == LifecycleState.STOPPED
        assert len(events_of(env, Event.SERVER_STARTED)) == started_before

    def test_reused_live_pid_is_not_adopted_without_a_matching_scan(self, env):
        reused = ProcessIdentity(999, 1.0)
        env.pm.identity = reused
        env.pm.alive.add(reused.pid)
        env.pm.found = None

        env.supervisor.handle(ProcessObservation(0, env.pm.observe()))

        assert env.pm.tracked_identity is None
        assert env.supervisor.state == LifecycleState.STOPPED
        assert events_of(env, Event.SERVER_STARTED) == []
        assert reused.pid in env.pm.alive

        actual = ProcessIdentity(2002, 20.0)
        env.pm.found = actual
        env.pm.alive.add(actual.pid)
        env.supervisor.handle(ProcessObservation(0, env.pm.observe()))

        assert env.pm.tracked_identity == actual
        assert env.supervisor.state == LifecycleState.RUNNING
        assert reused.pid in env.pm.alive
        assert env.pm.terminate_calls == []

    def test_failed_stop_returns_to_running_and_requests_poll(self, env):
        identity = start_running(env)
        stop = StopCommand()
        requests = env.supervisor.handle(stop)
        assert isinstance(requests[0], StopRequest)

        env.supervisor.handle(StopResult(requests[0].generation, identity, False))

        assert env.supervisor.state == LifecycleState.RUNNING
        assert events_of(env, Event.LIFECYCLE_CHANGED)[-1]["state"] == (
            LifecycleState.RUNNING
        )
        ticks = env.supervisor.on_tick()
        assert len(ticks) == 1
        assert isinstance(ticks[0], PollRequest)

    def test_pending_stop_waits_for_exit(self, env):
        identity = start_running(env)
        requests = env.supervisor.handle(StopCommand())
        assert isinstance(requests[0], StopRequest)

        env.supervisor.handle(StopResult(requests[0].generation, identity, None))
        assert env.supervisor.state == LifecycleState.STOPPING

        env.pm.alive.discard(identity.pid)
        env.pm.found = None
        env.supervisor.handle(
            ProcessObservation(env.supervisor.generation, env.pm.observe())
        )
        assert env.supervisor.state == LifecycleState.STOPPED

    def test_start_guard_adopts_a_process_the_scan_found(self, env):
        found = ProcessIdentity(2002, 20.0)
        env.pm.found = found
        env.pm.alive.add(found.pid)

        command = StartCommand()
        scan = env.supervisor.handle(command)[0]

        assert isinstance(scan, ProcessScanRequest)
        assert env.supervisor.state == LifecycleState.STARTING

        requests = env.supervisor.handle(
            ProcessScanResult(
                scan.generation,
                ProcessSnapshot(tracked=None, tracked_running=False, found=found),
            )
        )

        assert requests == []
        assert env.pm.tracked_identity == found
        assert env.supervisor.state == LifecycleState.RUNNING
        assert env.pm.launch_calls == []
        assert events_of(env, Event.SERVER_STOPPED) == []

    def test_auto_stop_logs_the_stop_it_commits_once(self, env, settings, caplog):
        """The auto-stop path says what it is doing, once, with its reason."""
        settings.autoStop.enabled = True
        settings.autoStop.stopDelay = 60
        env.supervisor.poll_interval = 0.01
        identity = start_running(env)
        generation = env.supervisor.generation

        env.clock.advance(31)  # past the startup guard
        env.supervisor.handle(RosterSample(generation, identity, 1, []))
        assert env.supervisor.state == LifecycleState.RUNNING

        env.clock.advance(60)  # the stop delay elapses
        env.supervisor.handle(RosterSample(generation, identity, 2, []))

        with caplog.at_level(logging.INFO):
            requests = env.supervisor.on_tick()

        assert any(isinstance(request, StopRequest) for request in requests)
        assert env.supervisor.state == LifecycleState.STOPPING
        lines = [
            record
            for record in caplog.records
            if "stop command received" in record.getMessage()
        ]
        assert len(lines) == 1
        assert lines[0].levelno == logging.INFO
        assert lines[0].getMessage() == (
            "Palworld server stop command received: "
            "auto-stop after 60s with an empty roster"
        )

        # Nothing left to tick can commit the same stop again.
        env.supervisor.on_tick()
        assert caplog.text.count("stop command received") == 1

    def test_auto_stop_revalidation_logs_the_stop_it_commits(
        self, env, settings, caplog
    ):
        """The stop the policy commits after a revalidation says the same thing."""
        settings.autoStop.enabled = True
        settings.autoStop.stopDelay = 60
        env.supervisor.poll_interval = 0.01
        identity = start_running(env)
        generation = env.supervisor.generation

        env.clock.advance(31)
        env.supervisor.handle(RosterSample(generation, identity, 1, []))
        env.clock.advance(60)

        # The deadline passes without a fresh sample, so the policy asks for one.
        assert not any(
            isinstance(request, StopRequest) for request in env.supervisor.on_tick()
        )
        assert env.supervisor.state == LifecycleState.RUNNING

        with caplog.at_level(logging.INFO):
            env.supervisor.handle(RosterSample(generation, identity, 2, []))

        assert env.supervisor.state == LifecycleState.STOPPING
        lines = [
            record
            for record in caplog.records
            if "stop command received" in record.getMessage()
        ]
        assert len(lines) == 1
        assert lines[0].getMessage() == (
            "Palworld server stop command received: "
            "auto-stop after 60s with an empty roster"
        )

    def test_committed_transitions_are_logged_once_each_not_per_poll(self, env, caplog):
        """Every committed state change is one INFO line, and polls add none."""
        supervisor = env.supervisor
        empty = ProcessSnapshot(tracked=None, tracked_running=False, found=None)

        with caplog.at_level(logging.INFO):
            scan = supervisor.handle(StartCommand())[0]
            launch = supervisor.handle(ProcessScanResult(scan.generation, empty))[0]
            identity = ProcessIdentity(2001, 20.0)
            env.pm.set_known_identity(identity)
            env.pm.alive.add(identity.pid)
            env.pm.found = identity
            supervisor.handle(LaunchResult(launch.generation, identity))

            poll = next(
                request
                for request in supervisor.on_tick()
                if isinstance(request, PollRequest)
            )
            supervisor.handle(RosterSample(poll.generation, identity, poll.seq, []))
            # More polls of the same commit must not add transition lines.
            for seq in range(2, 5):
                supervisor.handle(RosterSample(poll.generation, identity, seq, []))

            stop = supervisor.handle(StopCommand())[0]
            supervisor.handle(StopResult(stop.generation, identity, True))

        transitions = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("Lifecycle transition:")
        ]
        assert transitions == [
            "Lifecycle transition: STOPPED -> STARTING (generation 1)",
            "Lifecycle transition: STARTING -> RUNNING",
            "Lifecycle transition: RUNNING -> STOPPING",
            "Lifecycle transition: STOPPING -> STOPPED (generation 2)",
        ]
        assert all(
            record.levelno == logging.INFO
            for record in caplog.records
            if record.getMessage().startswith("Lifecycle transition:")
        )

    def test_banlist_read_runs_outside_state_lock(self, env):
        import threading

        start_running(env)
        lock_free_observations = []

        def check_lock_from_other_thread():
            acquired = env.supervisor._state_lock.acquire(blocking=False)
            if acquired:
                env.supervisor._state_lock.release()
            lock_free_observations.append(acquired)

        real_get_banned = env.supervisor.banlist_manager.get_banned_players

        def probe_banlist():
            worker = threading.Thread(target=check_lock_from_other_thread)
            worker.start()
            worker.join(timeout=1)
            return real_get_banned()

        env.supervisor.banlist_manager.get_banned_players = probe_banlist
        env.supervisor.get_snapshot()
        env.supervisor.handle(
            RosterSample(
                env.supervisor.generation,
                env.pm.identity,
                1,
                [],
            )
        )

        assert lock_free_observations == [True, True]


COMMITTED_EVENTS = (
    Event.SERVER_STARTED,
    Event.SERVER_STOPPED,
    Event.SERVER_STATUS,
    Event.LIFECYCLE_CHANGED,
)


def drive_committed_lifecycle(env):
    """Walk every path that publishes a committed event, in the order they occur.

    Startup reconcile, a start guarded by a scan, a roster commit, a confirmed
    stop, then a start that adopts a live process and a stop the server refuses.
    """
    supervisor = env.supervisor
    empty = ProcessSnapshot(tracked=None, tracked_running=False, found=None)

    supervisor.handle(ProcessObservation(0, empty))

    scan = supervisor.handle(StartCommand())[0]
    assert isinstance(scan, ProcessScanRequest)
    launch = supervisor.handle(ProcessScanResult(scan.generation, empty))[0]
    assert isinstance(launch, LaunchRequest)
    identity = ProcessIdentity(2001, 20.0)
    env.pm.set_known_identity(identity)
    env.pm.alive.add(identity.pid)
    env.pm.found = identity
    supervisor.handle(LaunchResult(launch.generation, identity))

    poll = next(
        request for request in supervisor.on_tick() if isinstance(request, PollRequest)
    )
    supervisor.handle(
        RosterSample(poll.generation, identity, poll.seq, [["P1", "uid1", "111", "10"]])
    )

    stop = supervisor.handle(StopCommand())[0]
    assert isinstance(stop, StopRequest)
    supervisor.handle(StopResult(stop.generation, identity, True))

    adopted = ProcessIdentity(3001, 30.0)
    env.pm.found = adopted
    env.pm.alive.add(adopted.pid)
    scan = supervisor.handle(StartCommand())[0]
    supervisor.handle(
        ProcessScanResult(
            scan.generation,
            ProcessSnapshot(tracked=None, tracked_running=False, found=adopted),
        )
    )
    stop = supervisor.handle(StopCommand())[0]
    supervisor.handle(StopResult(stop.generation, adopted, False))
    assert supervisor.state == LifecycleState.RUNNING


class TestPublishOutsideStateLock:
    """No committed event is published while the state lock is held.

    The dashboard answers a committed event by reading a snapshot, and it holds
    its own broadcast lock while doing so; a snapshot read takes the state lock.
    An event published under the state lock therefore deadlocks a dashboard
    request against the thread that published it.

    The probe runs on a fresh thread for every publish: the supervisor's lock is
    re-entrant for the thread that holds it, so a probe on the publishing thread
    would report a lock held by that same thread as free.
    """

    def test_no_event_is_published_while_the_state_lock_is_held(self, env):
        supervisor = env.supervisor
        observations = []

        def probe_state_lock(held):
            # A fresh thread cannot take the lock only while a thread holds it.
            acquired = supervisor._state_lock.acquire(blocking=False)
            held.append(not acquired)
            if acquired:
                supervisor._state_lock.release()

        def publish_spy(data):
            held = []
            worker = threading.Thread(target=probe_state_lock, args=(held,))
            worker.start()
            worker.join(timeout=5)
            # A probe that never reached the lock cannot report it free.
            observations.append((data.get("state"), held[0] if held else True))

        for event in COMMITTED_EVENTS:
            env.bus.subscribe(event, publish_spy)

        drive_committed_lifecycle(env)

        observed = {kind for kind, _ in env.events}
        assert observed == set(COMMITTED_EVENTS), f"no publish for: {observed}"
        assert observations, "the publish spy never ran"

        states = [state for state, is_held in observations if is_held]
        assert states == [], f"published while the state lock was held: {states}"


class TestUpdateObservationsReturnWork:
    """``handle()`` extends what a branch returned, so every branch returns a list.

    A download sample and the run's result are the two observations that ask
    for no outbound work; both used to fall off the end of their handler and
    take ``handle()`` down with an ``AttributeError`` on ``None.extend``.
    """

    def _arm_a_running_update(self, env, settings):
        settings.serverUpdate.steamcmdPath = "steamcmd"
        command = ServerUpdateCommand()
        requests = env.supervisor.handle(command)

        assert command.ok is True
        assert command.queued is False  # the server is stopped: it runs now
        assert len(requests) == 1
        return requests[0]

    def test_a_download_sample_is_answered_with_a_list(self, env, settings):
        request = self._arm_a_running_update(env, settings)

        requests = env.supervisor.handle(
            ServerUpdateProgress(request.generation, "downloading", 12.5, 100, 200)
        )

        assert requests == []
        info = env.supervisor.get_snapshot()["serverUpdate"]
        assert info["running"] is True
        assert info["progress"]["percent"] == 12.5

    def test_a_stale_download_sample_is_answered_with_a_list(self, env, settings):
        request = self._arm_a_running_update(env, settings)

        requests = env.supervisor.handle(
            ServerUpdateProgress(request.generation + 7, "downloading", 12.5, 1, 2)
        )

        assert requests == []
        assert env.supervisor.get_snapshot()["serverUpdate"]["progress"] is None

    def test_the_result_of_a_download_is_answered_with_a_list(self, env, settings):
        request = self._arm_a_running_update(env, settings)

        requests = env.supervisor.handle(
            ServerUpdateResult(request.generation, True, None)
        )

        assert requests == []
        info = env.supervisor.get_snapshot()["serverUpdate"]
        assert info["running"] is False
        assert info["error"] is None

    def test_a_failed_result_is_answered_with_a_list(self, env, settings):
        request = self._arm_a_running_update(env, settings)

        requests = env.supervisor.handle(
            ServerUpdateResult(request.generation, False, "steamcmd exited with code 3")
        )

        assert requests == []
        info = env.supervisor.get_snapshot()["serverUpdate"]
        assert info["running"] is False
        assert info["error"] == "steamcmd exited with code 3"

    def test_the_stop_that_fires_a_queued_update_is_announced(self, env, settings):
        """The queue turning into a download has to reach the dashboard.

        Nothing else announces it until steamcmd's first progress record, which
        a real run can hold back for the whole download.
        """
        settings.serverUpdate.steamcmdPath = "steamcmd"
        start_running(env)
        published = []
        env.bus.subscribe(Event.SERVER_UPDATE, lambda data: published.append(data))

        command = ServerUpdateCommand()
        env.supervisor.handle(command)
        assert command.queued is True

        stop_requests = env.supervisor.handle(StopCommand())
        assert any(isinstance(item, SaveRequest) for item in stop_requests)
        stop = next(item for item in stop_requests if isinstance(item, StopRequest))
        env.supervisor.handle(StopResult(stop.generation, stop.identity, True))

        info = env.supervisor.get_snapshot()["serverUpdate"]
        assert info["queued"] is False
        assert info["running"] is True
        # The announcement of the queueing press came first; the one that
        # matters is the transition itself.
        assert published[-1]["queued"] is False
        assert published[-1]["running"] is True


class TestUpdateGuards:
    """What a running update refuses: an adoption and a start over steamcmd."""

    def _start_an_update(self, env, settings):
        settings.serverUpdate.steamcmdPath = "steamcmd"
        command = ServerUpdateCommand()
        requests = env.supervisor.handle(command)
        assert command.ok is True
        assert len(requests) == 1
        assert env.supervisor.get_snapshot()["serverUpdate"]["running"] is True
        return requests[0]

    def test_a_server_that_appears_mid_update_is_not_adopted(self, env, settings):
        self._start_an_update(env, settings)
        generation = env.supervisor.generation

        outsider = ProcessIdentity(2002, 20.0)
        env.pm.found = outsider
        env.pm.alive.add(outsider.pid)
        env.supervisor.handle(ProcessObservation(generation, env.pm.observe()))

        # Adopting it would commit RUNNING, bump the generation and discard
        # the whole download's progress; the state stays honestly STOPPED.
        assert env.supervisor.state == LifecycleState.STOPPED
        assert env.supervisor.generation == generation
        assert env.pm.tracked_identity is None
        assert events_of(env, Event.SERVER_STARTED) == []

    def test_a_start_pressed_during_an_update_is_refused(self, env, settings):
        self._start_an_update(env, settings)
        generation = env.supervisor.generation

        command = StartCommand()
        requests = env.supervisor.handle(command)

        assert command.result is False
        assert command.reason == "a PalServer build update is running"
        assert requests == []  # no process scan, no launch
        assert env.supervisor.state == LifecycleState.STOPPED
        assert env.supervisor.generation == generation
        assert env.pm.launch_calls == []

    def test_a_start_accepted_before_an_update_is_not_launched_over_it(
        self, env, settings
    ):
        """The scan a start is waiting on answers after an update began."""
        command = StartCommand()
        scan = env.supervisor.handle(command)
        assert command.result is True
        request = next(item for item in scan if isinstance(item, ProcessScanRequest))
        generation = env.supervisor.generation

        # Force the update flag on: an update must never be armed while
        # STARTING, so this is the belt-and-braces path.
        env.supervisor._update_running = True
        env.supervisor.handle(
            ProcessScanResult(
                request.generation,
                ProcessSnapshot(tracked=None, tracked_running=False, found=None),
            )
        )

        assert env.supervisor.state == LifecycleState.STOPPED
        assert env.supervisor.generation == generation + 1
        assert env.pm.launch_calls == []

    def test_a_finished_check_is_committed_on_handle(self, env, settings):
        """The check result is a message, so only the lifecycle thread commits it."""
        settings.serverUpdate.enabled = True
        settings.serverUpdate.autoUpdateOnStop = False
        check = ServerUpdateCheck(
            installed_build=1, latest_build=2, verdict="update_available"
        )

        requests = env.supervisor.handle(check)

        assert requests == []
        info = env.supervisor.get_snapshot()["serverUpdate"]
        assert info["verdict"] == "update_available"
        assert info["installedBuild"] == 1
        # Manual default: a detection alone never arms a download.
        assert info["queued"] is False
        assert info["running"] is False
