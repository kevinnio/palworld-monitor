"""Runtime tests: blocking I/O, stale responses and worker cleanup."""

import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from src.auto_start import AutoStartManager
from src.banlist_manager import BanlistManager
from src.events import EventBus
from src.lifecycle.messages import (
    LifecycleState,
    ProcessIdentity,
    RosterPersistRequest,
    StartCommand,
    StopCommand,
)
from src.lifecycle.runtime import LifecycleRuntime
from src.lifecycle.supervisor import Supervisor
from src.player_manager import PlayerManager
from test.support import (
    CONTROLLER_THREAD_NAMES,
    FakeClient,
    FakeClock,
    FakeProcessManager,
    wait_until,
)


@pytest.fixture
def runtime_env(settings, tmp_path, request):
    settings.palserver.pollingRate = 0.01
    settings.autoStop.enabled = False
    bus = EventBus()
    pm = FakeProcessManager()
    client = FakeClient()
    players = PlayerManager(
        settings=settings, bus=bus, data_file=str(tmp_path / "players.json")
    )
    bans = BanlistManager(
        settings=settings, bus=bus, banlist_path=str(tmp_path / "banlist.txt")
    )
    clock = FakeClock()
    telemetry_enabled = getattr(request, "param", False)
    supervisor = Supervisor(
        pm,
        players,
        bans,
        bus,
        settings=settings,
        clock=clock,
        telemetry_enabled=telemetry_enabled,
    )
    supervisor.poll_interval = 0
    runtime = LifecycleRuntime(
        supervisor,
        client,
        pm,
        settings=settings,
        telemetry_enabled=telemetry_enabled,
        player_manager=players,
    )
    yield runtime, supervisor, client, pm, bus
    runtime.close()


class TestLifecycleRuntime:
    @pytest.mark.parametrize("runtime_env", [True], indirect=True)
    def test_blocked_telemetry_does_not_delay_roster_polling(self, runtime_env):
        runtime, supervisor, client, pm, _bus = runtime_env
        entered = threading.Event()
        release = threading.Event()

        def get_server_uptime(**_kwargs):
            entered.set()
            release.wait(5)
            return 90

        client.get_server_info = lambda **_kwargs: ("v1.0.4", "Palpagos")
        client.get_server_uptime = get_server_uptime
        pm.found = ProcessIdentity(1001, 10.0)
        pm.alive.add(pm.found.pid)
        runtime.start()
        try:
            assert entered.wait(2)
            client.players = [["Astra", "uid1", "111", "10"]]
            wait_until(lambda: supervisor.get_snapshot()["playerCount"] == 1)
            assert supervisor.get_snapshot()["uptimeSeconds"] is None
        finally:
            release.set()
        wait_until(lambda: supervisor.get_snapshot()["uptimeSeconds"] == 90)
        assert supervisor.get_snapshot()["palServerVersion"] == "v1.0.4"
        assert supervisor.get_snapshot()["palServerName"] == "Palpagos"
        runtime.close()
        assert not any(t.name == "palworld-aux" for t in threading.enumerate())

    @pytest.mark.parametrize("runtime_env", [True], indirect=True)
    def test_telemetry_update_check_and_build_monitor_share_one_aux_thread(
        self, runtime_env
    ):
        runtime, _supervisor, _client, _pm, _bus = runtime_env
        updates = []
        monitor = SimpleNamespace(
            attach_wake=lambda callback: None,
            check_requested=lambda: False,
            run_one_check=lambda: updates.append(True),
            next_check_delay=lambda: 60,
        )
        runtime.set_monitor_update_check(lambda: updates.append("release"), 60)
        runtime.set_server_update_monitor(monitor)
        runtime.start()

        wait_until(lambda: len(updates) >= 2)
        running = {
            thread.name
            for thread in threading.enumerate()
            if thread.name.startswith("palworld-")
        }
        assert running == CONTROLLER_THREAD_NAMES | {"palworld-aux"}
        assert "palworld-telemetry" not in running
        assert "server-update-check" not in running
        assert "update-check" not in running

        runtime.close()
        assert not any(t.name == "palworld-aux" for t in threading.enumerate())

    def test_the_release_check_repeats_on_its_configured_interval(self, runtime_env):
        """One registration covers the startup run and the later ones."""
        runtime, _supervisor, _client, _pm, _bus = runtime_env
        checks = []
        runtime.set_monitor_update_check(lambda: checks.append(1), 0.02)
        runtime.start()
        try:
            wait_until(lambda: len(checks) >= 2)
        finally:
            runtime.close()

        assert len(checks) >= 2
        assert not any(t.name == "palworld-aux" for t in threading.enumerate())

    def test_close_is_not_held_by_an_in_flight_release_check(self, runtime_env):
        """A stalled request is bounded by the join budget, not the HTTP timeout."""
        runtime, _supervisor, _client, _pm, _bus = runtime_env
        entered = threading.Event()
        release = threading.Event()

        def check():
            entered.set()
            release.wait(10)

        runtime.set_monitor_update_check(check, 60)
        runtime.worker_join_timeout = 0.2
        runtime.start()
        try:
            assert entered.wait(2)
            started = time.monotonic()
            runtime.close()
            elapsed = time.monotonic() - started
        finally:
            release.set()

        assert elapsed < 2.0
        wait_until(
            lambda: not any(t.name == "palworld-aux" for t in threading.enumerate())
        )

    @pytest.mark.parametrize("runtime_env", [True], indirect=True)
    def test_snapshot_uptime_advances_between_rest_samples(self, runtime_env):
        """Uptime keeps moving between the 30 s telemetry fetches.

        The dashboard's other half is in `script.js`: it keeps the highest value
        it has shown in a run and starts over when the live stream reconnects,
        since a run that ended while disconnected is indistinguishable from a
        delayed snapshot. That reset has no Python harness; the project's only
        browser coverage is the e2e suite.
        """
        runtime, supervisor, client, pm, _bus = runtime_env
        uptime_calls = []

        def get_server_uptime(**_kwargs):
            uptime_calls.append(1)
            return 90

        client.get_server_info = lambda **_kwargs: ("v1.0.4", "Palpagos")
        client.get_server_uptime = get_server_uptime
        pm.found = ProcessIdentity(1001, 10.0)
        pm.alive.add(pm.found.pid)
        runtime.start()
        try:
            wait_until(lambda: supervisor.get_snapshot()["uptimeSeconds"] == 90)

            # Roster commits keep landing, but no second REST fetch is due.
            supervisor._clock.advance(7)
            wait_until(lambda: supervisor.get_snapshot()["uptimeSeconds"] == 97)
            assert len(uptime_calls) == 1
        finally:
            runtime.close()

    def test_starts_only_four_threads(self, runtime_env):
        runtime, _supervisor, _client, _pm, _bus = runtime_env
        runtime.start()

        running = {
            thread.name
            for thread in threading.enumerate()
            if thread.name.startswith("palworld-")
        }
        assert running == CONTROLLER_THREAD_NAMES

    def test_inline_lifecycle_runs_on_the_calling_thread(self, runtime_env):
        """No lifecycle thread; the caller drives transitions and stops cleanly."""
        runtime, supervisor, _client, pm, _bus = runtime_env
        pm.launch_identity = ProcessIdentity(2001, 10.0)
        runtime.start(inline_lifecycle=True)
        assert "palworld-lifecycle" not in {
            thread.name for thread in threading.enumerate()
        }

        stop = threading.Event()

        def drive():
            assert runtime.submit_command(StartCommand()) is True
            wait_until(lambda: supervisor.state == LifecycleState.RUNNING)
            stop.set()

        threading.Thread(target=drive, daemon=True).start()
        runtime.run_lifecycle_until(stop)

        assert stop.is_set()
        assert supervisor.state == LifecycleState.RUNNING
        runtime.close()

    def test_attached_auto_start_uses_no_thread_and_starts_on_a_probe(
        self, runtime_env, settings
    ):
        """The detection worker owns the UDP wait: no listener thread."""
        runtime, _supervisor, _client, _pm, bus = runtime_env
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("0.0.0.0", 0))
            settings.palserver.port = probe.getsockname()[1]
        starts = []

        class Controller:
            state = LifecycleState.STOPPED

            def start_server(self):
                starts.append(True)
                return True

        manager = AutoStartManager(Controller(), bus, settings)
        runtime.set_auto_start_manager(manager)
        runtime.start()
        try:
            manager.listen_palworld_access()
            assert manager.listen_thread is None
            wait_until(lambda: manager.sock is not None, message="port never bound")

            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                client.sendto(
                    b"\x09\x08\x00probe", ("127.0.0.1", settings.palserver.port)
                )

            wait_until(lambda: bool(starts), message="the probe never started it")
            assert manager.sock is None
        finally:
            manager.close()
            runtime.close()

    def test_attached_auto_start_registers_socket_immediately_on_long_polling_rate(
        self, runtime_env, settings
    ):
        """A newly bound UDP socket must be selected immediately, not after pollingRate."""
        runtime, _supervisor, _client, _pm, bus = runtime_env
        settings.palserver.pollingRate = 60
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("0.0.0.0", 0))
            settings.palserver.port = probe.getsockname()[1]
        starts = []

        class Controller:
            state = LifecycleState.STOPPED

            def start_server(self):
                starts.append(True)
                return True

        manager = AutoStartManager(Controller(), bus, settings)
        runtime.set_auto_start_manager(manager)
        runtime.start()
        try:
            manager.listen_palworld_access()
            wait_until(lambda: manager.sock is not None, message="port never bound")

            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                client.sendto(
                    b"\x09\x08\x00probe", ("127.0.0.1", settings.palserver.port)
                )

            wait_until(
                lambda: bool(starts),
                timeout=1.5,
                message="the probe waited on pollingRate instead of immediate select",
            )
        finally:
            manager.close()
            runtime.close()

    def test_close_wakes_detection_worker_immediately_on_long_polling_rate(
        self, runtime_env, settings
    ):
        """Closing the runtime wakes the detection selector instead of waiting pollingRate."""
        runtime, _supervisor, _client, _pm, _bus = runtime_env
        settings.palserver.pollingRate = 60
        runtime.start()
        wait_until(lambda: runtime._detection_wake_send is not None)

        started = time.perf_counter()
        runtime.close()
        elapsed = time.perf_counter() - started
        assert elapsed < 1.5, f"close() stalled for {elapsed:.2f}s waiting on detection"
        assert "palworld-detection" not in {
            thread.name for thread in threading.enumerate()
        }

    def test_blocked_rest_response_after_stop_is_discarded(self, runtime_env):
        runtime, supervisor, client, pm, _bus = runtime_env
        identity = ProcessIdentity(1001, 10.0)
        pm.found = identity
        pm.alive.add(identity.pid)
        runtime.start()
        wait_until(lambda: supervisor.state == LifecycleState.RUNNING)
        wait_until(lambda: supervisor.get_snapshot()["playerData"] == "ok")

        client.block = threading.Event()
        client.entered.clear()
        wait_until(lambda: client.entered.is_set())

        assert runtime.submit_command(StopCommand()) is True
        wait_until(lambda: supervisor.state == LifecycleState.STOPPED)

        client.players = [["Ghost", "uid9", "999", "50"]]
        client.block.set()
        time.sleep(0.1)

        snapshot = supervisor.get_snapshot()
        assert snapshot["state"] == LifecycleState.STOPPED
        assert snapshot["playerCount"] == 0
        assert snapshot["players"] == []

    def test_repeated_start_close_leaves_no_threads_or_subscriptions(self, runtime_env):
        runtime, _supervisor, _client, _pm, bus = runtime_env
        baseline = bus.subscriber_count()

        for _ in range(3):
            runtime.start()
            runtime.close()

        assert bus.subscriber_count() == baseline
        assert not any(
            thread.name in CONTROLLER_THREAD_NAMES for thread in threading.enumerate()
        )

    def test_commands_work_after_restart(self, runtime_env):
        runtime, supervisor, _client, pm, _bus = runtime_env
        supervisor.server_starting_cooldown = 0
        supervisor.server_stopping_cooldown = 0

        for pid in range(1001, 1004):
            pm.launch_identity = ProcessIdentity(pid, 10.0)
            runtime.start()
            try:
                assert runtime.submit_command(StartCommand()) is True
                wait_until(lambda: supervisor.state == LifecycleState.RUNNING)
                assert runtime.submit_command(StopCommand()) is True
                wait_until(lambda: supervisor.state == LifecycleState.STOPPED)
            finally:
                runtime.close()

    def test_cannot_restart_while_a_worker_is_still_blocked(self, runtime_env):
        runtime, supervisor, client, pm, _bus = runtime_env
        runtime.worker_join_timeout = 0.01
        pm.found = ProcessIdentity(1001, 10.0)
        pm.alive.add(pm.found.pid)
        client.block = threading.Event()
        runtime.start()
        assert client.entered.wait(1)

        try:
            runtime.close()
            with pytest.raises(RuntimeError, match="still shutting down"):
                runtime.start()
        finally:
            client.block.set()
            wait_until(
                lambda: (
                    not {thread.name for thread in threading.enumerate()}
                    & CONTROLLER_THREAD_NAMES
                )
            )

        runtime.start()
        wait_until(lambda: supervisor.get_snapshot()["playerData"] == "ok")

    def test_process_worker_survives_launch_and_stop_errors(
        self, runtime_env, monkeypatch
    ):
        runtime, supervisor, _client, pm, _bus = runtime_env
        supervisor.server_starting_cooldown = 0
        supervisor.server_stopping_cooldown = 0
        pm.launch_identity = ProcessIdentity(1001, 10.0)

        def fail(*_args):
            raise OSError("process operation failed")

        runtime.start()
        with monkeypatch.context() as patch:
            patch.setattr(pm, "launch_process", fail)
            assert runtime.submit_command(StartCommand()) is True
            wait_until(lambda: supervisor.state == LifecycleState.STOPPED)

        assert runtime.submit_command(StartCommand()) is True
        wait_until(lambda: supervisor.state == LifecycleState.RUNNING)
        with monkeypatch.context() as patch:
            patch.setattr(pm, "terminate_process", fail)
            assert runtime.submit_command(StopCommand()) is True
            wait_until(lambda: supervisor.state == LifecycleState.RUNNING)

        assert runtime.submit_command(StopCommand()) is True
        wait_until(lambda: supervisor.state == LifecycleState.STOPPED)

    def test_detection_confirms_delayed_lgsm_shutdown(
        self, runtime_env, monkeypatch, tmp_path, settings
    ):
        from src.process_manager import LGSMProcessManager

        runtime, supervisor, _client, _pm, _bus = runtime_env
        monkeypatch.setattr(
            LGSMProcessManager, "pid_file_name", lambda _: str(tmp_path / "server.pid")
        )
        manager = LGSMProcessManager(
            settings,
        )
        identity = ProcessIdentity(1001, 10.0)
        alive = {identity.pid}
        monkeypatch.setattr(manager, "_run_lgsm_command", lambda *_args: True)
        monkeypatch.setattr(
            manager, "identity_is_running", lambda i: i is not None and i.pid in alive
        )
        monkeypatch.setattr(
            manager, "find_process_identity", lambda _name: identity if alive else None
        )
        runtime.process_manager = supervisor.process_manager = manager
        runtime.start()
        wait_until(lambda: supervisor.state == LifecycleState.RUNNING)

        assert runtime.submit_command(StopCommand()) is True
        wait_until(lambda: supervisor.state == LifecycleState.STOPPING)
        assert manager.tracked_identity == identity

        alive.clear()
        wait_until(lambda: supervisor.state == LifecycleState.STOPPED)
        assert manager.tracked_identity is None
        assert not (tmp_path / "server.pid").exists()

    def test_command_before_start_is_rejected(self, runtime_env):
        runtime, _supervisor, _client, _pm, _bus = runtime_env
        assert runtime.submit_command(StopCommand()) is False

    def test_close_waits_for_an_in_flight_process_command(
        self, runtime_env, monkeypatch
    ):
        runtime, supervisor, _client, pm, _bus = runtime_env
        supervisor.server_starting_cooldown = 0
        runtime.worker_join_timeout = 0.01
        entered = threading.Event()
        release = threading.Event()

        def slow_launch(*_args):
            entered.set()
            release.wait(30)
            return ProcessIdentity(1001, 10.0)

        monkeypatch.setattr(pm, "launch_process", slow_launch)
        runtime.start()
        threading.Thread(
            target=runtime.submit_command, args=(StartCommand(),), daemon=True
        ).start()
        assert entered.wait(2)

        closer = threading.Thread(target=runtime.close, daemon=True)
        closer.start()
        try:
            time.sleep(0.2)
            # The launch is still running, so close must not have returned.
            assert closer.is_alive()
        finally:
            release.set()

        closer.join(5)
        assert not closer.is_alive()
        assert "palworld-process" not in {
            thread.name for thread in threading.enumerate()
        }

    def test_snapshot_and_commands_are_not_blocked_by_roster_io(
        self, runtime_env, monkeypatch
    ):
        """A stuck player-file write cannot stall a read or a command."""
        runtime, supervisor, client, pm, _bus = runtime_env
        players = supervisor.player_manager
        entered = threading.Event()
        release = threading.Event()

        def blocked_write(_payload):
            entered.set()
            release.wait(5)

        monkeypatch.setattr(players, "write_player_data", blocked_write)
        identity = ProcessIdentity(1001, 10.0)
        pm.found = identity
        pm.alive.add(identity.pid)
        runtime.start()
        try:
            wait_until(lambda: supervisor.state == LifecycleState.RUNNING)
            assert entered.wait(2)

            # The roster is authoritative in memory even while the write is stuck.
            client.players = [["Astra", "uid1", "111", "10"]]
            wait_until(lambda: supervisor.get_snapshot()["playerCount"] == 1)

            started = time.perf_counter()
            snapshot = supervisor.get_snapshot()
            elapsed = time.perf_counter() - started
            assert snapshot["state"] == LifecycleState.RUNNING
            assert snapshot["playerCount"] == 1
            assert [p["steam_id"] for p in snapshot["players"]] == ["111"]
            assert elapsed < 1.0, f"snapshot waited {elapsed:.2f}s for a file write"

            started = time.perf_counter()
            accepted = runtime.submit_command(StopCommand())
            elapsed = time.perf_counter() - started
            assert accepted is True
            assert supervisor.state == LifecycleState.STOPPING
            assert elapsed < 1.0, f"command waited {elapsed:.2f}s for a file write"
        finally:
            release.set()

    def test_close_flushes_a_pending_roster_write(self, runtime_env, monkeypatch):
        """A committed roster reaches the file even when the worker is stuck."""
        runtime, supervisor, client, pm, _bus = runtime_env
        players = supervisor.player_manager
        real_write = players.write_player_data
        entered = threading.Event()
        release = threading.Event()
        blocked_once = []

        def gated_write(payload):
            entered.set()
            if not blocked_once:
                blocked_once.append(True)
                release.wait(5)
            real_write(payload)

        monkeypatch.setattr(players, "write_player_data", gated_write)
        identity = ProcessIdentity(1001, 10.0)
        pm.found = identity
        pm.alive.add(identity.pid)
        runtime.start()
        # A stuck write must not make close() wait the full process-join budget.
        runtime.process_worker_join_timeout = 2.0
        try:
            wait_until(lambda: supervisor.state == LifecycleState.RUNNING)
            assert entered.wait(2)

            client.players = [["Astra", "uid1", "111", "10"]]
            wait_until(lambda: supervisor.get_snapshot()["playerCount"] == 1)
            wait_until(lambda: bool(self._pending_roster_writes(runtime)))

            closer = threading.Thread(target=runtime.close, daemon=True)
            closer.start()
            closer.join(10)
            assert not closer.is_alive(), "close() did not return"

            # Read the file while the worker is still stuck in the first write:
            # the flush ran from close(), so the newest committed roster is on
            # disk. Releasing below lets that worker finish its older write.
            with open(players.data_file, encoding="utf-8") as handle:
                saved = json.load(handle)
            assert saved["players"]["111"]["name"] == "Astra"
            assert saved["players"]["111"]["currently_online"] is True
            assert not self._pending_roster_writes(runtime)
        finally:
            release.set()
            wait_until(
                lambda: (
                    (
                        {thread.name for thread in threading.enumerate()}
                        & CONTROLLER_THREAD_NAMES
                    )
                    == set()
                )
            )

    @staticmethod
    def _pending_roster_writes(runtime):
        return [
            item
            for item in list(runtime._process_requests.queue)
            if isinstance(item, RosterPersistRequest)
        ]
