"""Runtime tests: blocking I/O, stale responses and worker cleanup."""

import json
import threading
import time

import pytest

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
        assert not any(t.name == "palworld-telemetry" for t in threading.enumerate())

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
