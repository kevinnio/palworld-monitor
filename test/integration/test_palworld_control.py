"""Integration and facade tests for PalWorldController."""

import threading
import time

import pytest

from src.banlist_manager import BanlistManager
from src.events import Event, EventBus
from src.lifecycle.messages import LifecycleState, ProcessIdentity
from src.palworld_control import PalWorldController
from src.player_manager import PlayerManager
from test.support import (
    CONTROLLER_THREAD_NAMES,
    FakeClient,
    FakeClock,
    FakeProcessManager,
    wait_until,
)


class Harness:
    def __init__(
        self, bus, client, process_manager, players, bans, clock, controller, settings
    ):
        self.bus = bus
        self.client = client
        self.pm = process_manager
        self.players = players
        self.bans = bans
        self.clock = clock
        self.controller = controller
        self.settings = settings
        self.events = []
        bus.subscribe(
            Event.SERVER_STARTED,
            lambda data: self.events.append((Event.SERVER_STARTED, data)),
        )
        bus.subscribe(
            Event.SERVER_STOPPED,
            lambda data: self.events.append((Event.SERVER_STOPPED, data)),
        )
        bus.subscribe(
            Event.SERVER_STATUS,
            lambda data: self.events.append((Event.SERVER_STATUS, data)),
        )
        bus.subscribe(
            Event.LIFECYCLE_CHANGED,
            lambda data: self.events.append((Event.LIFECYCLE_CHANGED, data)),
        )

    def start(self):
        self.controller.start()

    def close(self):
        self.controller.close()

    def start_with_process(self, identity=None):
        identity = identity or ProcessIdentity(1001, 10.0)
        self.pm.found = identity
        self.pm.alive.add(identity.pid)
        self.start()
        wait_until(lambda: self.controller.state == LifecycleState.RUNNING)
        return identity

    def events_of(self, event_type):
        return [data for kind, data in self.events if kind == event_type]


@pytest.fixture
def harness(settings, tmp_path):
    settings.palserver.pollingRate = 0.01
    settings.autoStop.enabled = False
    settings.autoStop.stopDelay = 60
    settings.playerTracking.enabled = True

    bus = EventBus()
    client = FakeClient()
    process_manager = FakeProcessManager()
    players = PlayerManager(
        settings=settings, bus=bus, data_file=str(tmp_path / "players.json")
    )
    bans = BanlistManager(
        settings=settings, banlist_path=str(tmp_path / "banlist.txt"), bus=bus
    )
    clock = FakeClock()
    controller = PalWorldController(
        settings=settings,
        client=client,
        process_manager=process_manager,
        player_manager=players,
        banlist_manager=bans,
        bus=bus,
        clock=clock,
    )
    controller._supervisor.server_starting_cooldown = 0
    controller._supervisor.server_stopping_cooldown = 0
    controller._supervisor.poll_interval = 0

    h = Harness(
        bus, client, process_manager, players, bans, clock, controller, settings
    )
    yield h
    h.close()


class TestPalWorldController:
    def test_constructor_does_not_start_workers(self, harness):
        assert not any(
            thread.name in CONTROLLER_THREAD_NAMES for thread in threading.enumerate()
        )
        assert harness.controller.start_server().ok is False

    def test_stale_pid_startup_reconciles_and_does_not_block_start(self, harness):
        harness.players.update_players_from_server([["P1", "uid1", "111", "10"]])
        assert harness.players.get_player_count() == 1
        harness.pm.identity = ProcessIdentity(999, 1.0)
        harness.pm.launch_identity = ProcessIdentity(2001, 20.0)
        harness.start()

        wait_until(lambda: harness.pm.tracked_identity is None)
        wait_until(lambda: harness.players.get_player_count() == 0)
        snapshot = harness.controller.get_snapshot()
        assert snapshot["state"] == LifecycleState.STOPPED
        assert snapshot["playerData"] == "unknown"
        assert all(not player["currently_online"] for player in snapshot["players"])

        assert harness.controller.start_server().ok is True
        wait_until(lambda: harness.controller.state == LifecycleState.RUNNING)

        harness.close()
        assert harness.pm.closed is True

    def test_auto_stop_waits_for_a_fresh_empty_sample_to_confirm(self, harness):
        harness.settings.autoStop.enabled = True
        harness.client.players = []
        harness.start_with_process()
        wait_until(lambda: harness.controller.get_snapshot()["playerData"] == "ok")
        harness.clock.advance(31)
        wait_until(
            lambda: harness.controller._supervisor.auto_stop_deadline is not None
        )

        harness.client.entered.clear()
        harness.client.block = threading.Event()
        wait_until(lambda: harness.client.entered.is_set())
        harness.clock.advance(harness.settings.autoStop.stopDelay + 1)
        time.sleep(0.1)
        assert harness.controller.state == LifecycleState.RUNNING

        harness.client.block.set()
        wait_until(lambda: harness.controller.state == LifecycleState.STOPPED)

    def test_tracking_is_recorded_before_the_started_notification(self, harness):
        identity = ProcessIdentity(2001, 20.0)
        harness.pm.launch_identity = identity
        tracked_at_notification = []
        harness.bus.subscribe(
            Event.SERVER_STARTED,
            lambda data: tracked_at_notification.append(harness.pm.tracked_identity),
        )
        harness.start()

        assert harness.controller.start_server().ok is True
        wait_until(lambda: harness.controller.state == LifecycleState.RUNNING)

        assert tracked_at_notification == [identity]

    def test_failed_launch_returns_to_stopped_without_started_notification(
        self, harness
    ):
        harness.pm.launch_identity = None
        harness.start()

        assert harness.controller.start_server().ok is True
        wait_until(lambda: harness.controller.state == LifecycleState.STOPPED)
        assert harness.events_of(Event.SERVER_STARTED) == []

    def test_stop_commits_down_and_releases_players_before_notification(self, harness):
        harness.client.players = [["P1", "uid1", "111", "10"]]
        identity = harness.start_with_process()
        wait_until(lambda: harness.controller.get_snapshot()["playerData"] == "ok")

        online_at_stop_notification = []
        harness.bus.subscribe(
            Event.SERVER_STOPPED,
            lambda data: online_at_stop_notification.append(
                harness.players.get_player_count()
            ),
        )

        assert harness.controller.stop_server() is True
        wait_until(lambda: harness.controller.state == LifecycleState.STOPPED)

        snapshot = harness.controller.get_snapshot()
        assert snapshot["state"] == LifecycleState.STOPPED
        assert snapshot["playerData"] == "unknown"
        assert snapshot["playerCount"] == 0
        assert [player["steam_id"] for player in snapshot["players"]] == ["111"]
        assert snapshot["players"][0]["currently_online"] is False
        assert online_at_stop_notification == [0]
        assert harness.pm.tracked_identity is None
        assert harness.events_of(Event.SERVER_STOPPED)[0]["pid"] == identity.pid
        states = [data["state"] for data in harness.events_of(Event.LIFECYCLE_CHANGED)]
        assert states[-1] == LifecycleState.STOPPING

    def test_stop_and_restart_discards_the_previous_generations_roster(self, harness):
        harness.client.players = [["P1", "uid1", "111", "10"]]
        harness.start_with_process(ProcessIdentity(1001, 10.0))
        wait_until(lambda: harness.controller.get_snapshot()["playerData"] == "ok")

        harness.client.block = threading.Event()
        harness.client.entered.clear()
        wait_until(lambda: harness.client.entered.is_set())

        assert harness.controller.stop_server() is True
        wait_until(lambda: harness.controller.state == LifecycleState.STOPPED)

        harness.pm.launch_identity = ProcessIdentity(2002, 20.0)
        harness.client.players = []
        assert harness.controller.start_server().ok is True
        wait_until(lambda: harness.controller.state == LifecycleState.RUNNING)

        harness.client.block.set()
        wait_until(lambda: harness.controller.get_snapshot()["playerData"] == "ok")
        time.sleep(0.1)

        snapshot = harness.controller.get_snapshot()
        assert snapshot["state"] == LifecycleState.RUNNING
        assert snapshot["playerCount"] == 0
        assert all(not player["currently_online"] for player in snapshot["players"])
        assert harness.players.get_player_count() == 0

    def test_restart_waits_for_old_stop_and_discards_its_stale_result(self, harness):
        first = harness.start_with_process(ProcessIdentity(1001, 10.0))

        harness.pm.terminate_block = threading.Event()
        harness.pm.terminate_mutates = False
        assert harness.controller.stop_server() is True
        wait_until(lambda: harness.controller.state == LifecycleState.STOPPING)
        assert harness.pm.terminate_entered.wait(1)

        # The old process exits on its own and the supervisor commits DOWN.
        harness.pm.alive.discard(first.pid)
        harness.pm.found = None
        wait_until(lambda: harness.controller.state == LifecycleState.STOPPED)

        harness.pm.launch_identity = ProcessIdentity(2002, 20.0)
        assert harness.controller.start_server().ok is True
        assert harness.controller.state == LifecycleState.STARTING
        assert harness.pm.launch_calls == []

        # The shared worker finishes the old stop before launching a replacement.
        harness.pm.terminate_block.set()
        wait_until(lambda: harness.controller.state == LifecycleState.RUNNING)

        assert harness.controller.state == LifecycleState.RUNNING
        assert len(harness.events_of(Event.SERVER_STOPPED)) == 1

    def test_external_replacement_is_adopted_as_a_new_generation(self, harness):
        first = harness.start_with_process(ProcessIdentity(1001, 10.0))

        replacement = ProcessIdentity(2002, 20.0)
        harness.pm.alive.discard(first.pid)
        harness.pm.alive.add(replacement.pid)
        harness.pm.found = replacement

        wait_until(lambda: harness.controller.state == LifecycleState.RUNNING)
        wait_until(lambda: harness.pm.tracked_identity == replacement)
        assert harness.controller.generation != 1
        assert harness.events_of(Event.SERVER_STOPPED)[0]["pid"] == first.pid
        assert harness.events_of(Event.SERVER_STARTED)[-1]["pid"] == replacement.pid
