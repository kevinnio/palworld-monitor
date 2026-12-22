"""Integration tests for the PalServer build-update feature.

The apply path runs the steamcmd stand-in under ``sys.executable``, so it
works on every CI OS the same way the LGSM tests run their stand-in script.
The queue logic is exercised through the real supervisor and runtime with the
shared fakes in ``test/support/``; the dashboard through the real Flask
request pipeline.
"""

import json
import queue
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from src.banlist_manager import BanlistManager
from src.events import EventBus, Event
from src.lifecycle.messages import (
    LifecycleState,
    ProcessIdentity,
    ServerUpdateCheck,
    ServerUpdateCommand,
    StartCommand,
    StopCommand,
)
from src.lifecycle.runtime import LifecycleRuntime
from src.lifecycle.supervisor import Supervisor
from src.player_manager import PlayerManager
from src.server_update import (
    ServerUpdateStatus,
    run_server_update,
)
from src.web_server import WebServer
from test.support import (
    FakeClient,
    FakeClock,
    FakeProcessManager,
    wait_until,
)

STANDIN = str(Path(__file__).parent.parent / "fixtures" / "steamcmd" / "steamcmd.py")
# The staged-bytes tests need a total the stand-in never prints; a caller that
# knows the transfer size supplies one, exactly as the mirror's fresh-install
# size does for an empty install folder.
STANDIN_TOTAL = 1_000_000


def standin(steamcmd_path, install_dir, **kwargs):
    """``run_server_update`` with the stand-in launched by ``sys.executable``."""
    kwargs.setdefault("download_total", STANDIN_TOTAL)
    kwargs.setdefault("poll_interval", 0.02)
    return run_server_update(
        steamcmd_path,
        install_dir,
        launcher=[sys.executable, steamcmd_path],
        **kwargs,
    )


@pytest.fixture
def update_env(settings, tmp_path, monkeypatch):
    """A real supervisor + runtime with the stand-in as the update runner."""
    monkeypatch.chdir(tmp_path)
    settings.palserver.pollingRate = 0.05
    # A real install folder under the test's own directory: the steamcmd
    # stand-in stages files under it, so every test owns its download.
    settings.palserver.exePath = str(tmp_path / "PalServer.exe")
    settings.autoStop.enabled = False
    settings.serverUpdate.enabled = True
    settings.serverUpdate.steamcmdPath = STANDIN
    settings.serverUpdate.autoUpdateOnStop = False
    bus = EventBus()
    pm = FakeProcessManager()
    client = FakeClient()
    players = PlayerManager(
        settings=settings, bus=bus, data_file=str(tmp_path / "players.json")
    )
    bans = BanlistManager(
        settings=settings, bus=bus, banlist_path=str(tmp_path / "banlist.txt")
    )
    supervisor = Supervisor(
        pm,
        players,
        bans,
        bus,
        settings=settings,
        clock=FakeClock(),
    )
    supervisor.poll_interval = 0
    runtime = LifecycleRuntime(
        supervisor,
        client,
        pm,
        settings=settings,
        player_manager=players,
        update_runner=standin,
    )
    runtime.start()
    yield runtime, supervisor, client, pm, tmp_path
    runtime.close()


def _update_info(supervisor):
    return supervisor.get_snapshot()["serverUpdate"]


def _check_message(status):
    """A finished build check as the lifecycle thread receives it."""
    return ServerUpdateCheck(
        installed_build=status.installed_build,
        latest_build=status.latest_build,
        check_failed=status.check_failed,
        verdict=status.verdict,
        download_bytes=status.download_bytes,
    )


def _argv_log(tmp_path):
    argv = tmp_path / "argv"
    return argv.read_text(encoding="utf-8") if argv.exists() else ""


class TestApplyingAnUpdate:
    def test_a_stopped_server_updates_through_the_steamcmd_standin(self, update_env):
        runtime, supervisor, client, _pm, tmp_path = update_env

        command = ServerUpdateCommand()
        assert runtime.submit_command(command) is True
        assert command.ok is True
        assert command.queued is False  # the server is stopped: run now

        wait_until(lambda: not _update_info(supervisor)["running"])
        wait_until(lambda: _update_info(supervisor)["error"] is None)

        argv = _argv_log(tmp_path)
        assert "+force_install_dir" in argv
        assert "+app_update" in argv
        assert "2394010" in argv
        assert "+login" in argv
        assert argv.index("+force_install_dir") < argv.index("+login")
        assert "validate" not in argv  # a first attempt does not verify
        # No save: the server is already down, and the ordinary stop paths
        # are covered as they are — the save is the update's own.
        assert client.save_calls == 0

    def test_a_configured_install_dir_is_used_verbatim(self, update_env, settings):
        runtime, supervisor, _client, _pm, tmp_path = update_env
        configured = tmp_path / "chosen" / "install"
        configured.mkdir(parents=True)
        settings.serverUpdate.installDir = str(configured)
        # The exe would derive something else: make that unambiguous.
        settings.palserver.exePath = str(
            tmp_path / "steamapps" / "common" / "PalServer" / "PalServer.exe"
        )

        command = ServerUpdateCommand()
        assert runtime.submit_command(command) is True
        wait_until(lambda: not _update_info(supervisor)["running"])
        wait_until(lambda: _update_info(supervisor)["error"] is None)

        argv = _argv_log(tmp_path)
        assert f"+force_install_dir\n{configured}" in argv
        assert "PalServer" not in argv.replace(str(configured), "")

    def test_a_failed_run_lands_on_an_explainable_state_and_retries_with_validate(
        self, update_env, tmp_path
    ):
        runtime, supervisor, _client, _pm, _cwd = update_env
        (tmp_path / "fail-update").touch()

        command = ServerUpdateCommand()
        assert runtime.submit_command(command) is True
        wait_until(
            lambda: (
                not _update_info(supervisor)["running"]
                and _update_info(supervisor)["error"] is not None
            )
        )
        info = _update_info(supervisor)
        assert "code 1" in info["error"]
        assert not info["queued"]

        # A retry after a failure verifies the files steamcmd wrote.
        (tmp_path / "fail-update").unlink()
        command = ServerUpdateCommand()
        assert runtime.submit_command(command) is True
        wait_until(
            lambda: (
                not _update_info(supervisor)["running"]
                and "validate" in _argv_log(tmp_path)
            )
        )

    def test_a_save_that_does_not_confirm_is_non_fatal(self, update_env):
        runtime, supervisor, client, pm, tmp_path = update_env
        pm.launch_identity = ProcessIdentity(pid=4545, create_time=1.0)
        assert runtime.submit_command(StartCommand()) is True
        wait_until(lambda: supervisor.state == LifecycleState.RUNNING)
        client.save_confirmed = False

        assert runtime.submit_command(ServerUpdateCommand()) is True
        assert runtime.submit_command(StopCommand()) is True

        wait_until(
            lambda: (tmp_path / "argv").exists(), message="download never started"
        )
        wait_until(lambda: not _update_info(supervisor)["running"])
        wait_until(lambda: _update_info(supervisor)["error"] is None)
        assert client.save_calls == 1  # attempted while the server was up
        assert (tmp_path / "argv").exists()  # the download ran anyway


class TestClosingMidDownload:
    def test_close_ends_a_stalled_download_and_stops_the_poller(
        self, update_env, tmp_path
    ):
        runtime, supervisor, _client, _pm, _cwd = update_env
        (tmp_path / "stage-gate-update").touch()

        command = ServerUpdateCommand()
        assert runtime.submit_command(command) is True
        wait_until(
            lambda: (
                (_update_info(supervisor)["progress"] or {}).get("bytesDone") == 100_000
            ),
            message="the staged download never reported",
        )

        started = time.monotonic()
        runtime.close()
        assert time.monotonic() - started < 10, "close() waited out the download"
        assert not any(
            thread.name == "palworld-process" and thread.is_alive()
            for thread in threading.enumerate()
        )

        # The stand-in writes its second chunk only after the gate opens. It
        # never does, so the process was killed rather than left running and
        # the staged-byte poller stopped with it.
        (tmp_path / "release").touch()
        time.sleep(0.5)
        staged = tmp_path / "steamapps" / "downloading" / "2394010"
        assert len(list(staged.glob("chunk_*.bin"))) == 1


class TestTheUpdateQueue:
    def test_queued_update_saves_before_stop_runs_and_stays_stopped(self, update_env):
        runtime, supervisor, client, pm, tmp_path = update_env
        pm.launch_identity = ProcessIdentity(pid=4242, create_time=1.0)
        assert runtime.submit_command(StartCommand()) is True
        wait_until(lambda: supervisor.state == LifecycleState.RUNNING)

        order = []
        original_save = client.save_server
        original_terminate = pm.terminate_process

        def save():
            order.append("save")
            return original_save()

        def terminate(identity):
            order.append("stop")
            return original_terminate(identity)

        client.save_server = save
        pm.terminate_process = terminate

        command = ServerUpdateCommand()
        assert runtime.submit_command(command) is True
        assert command.ok is True
        assert command.queued is True  # running: it queues, not runs
        assert _update_info(supervisor)["queued"] is True
        assert not (tmp_path / "argv").exists()

        assert runtime.submit_command(StopCommand()) is True
        wait_until(
            lambda: (tmp_path / "argv").exists(), message="queued update never ran"
        )
        wait_until(lambda: not _update_info(supervisor)["running"])
        wait_until(lambda: _update_info(supervisor)["error"] is None)

        assert order == ["save", "stop"]
        assert client.save_calls == 1
        assert "+app_update" in _argv_log(tmp_path)
        assert supervisor.state == LifecycleState.STOPPED
        assert len(pm.launch_calls) == 1  # stays stopped after the update

    def test_a_detected_update_arms_the_queue_only_while_auto_update_is_on(
        self, update_env, settings
    ):
        runtime, supervisor, _client, pm, _cwd = update_env
        available = ServerUpdateStatus(11823001, 12004871, verdict="update_available")
        pm.launch_identity = ProcessIdentity(pid=5151, create_time=1.0)
        assert runtime.submit_command(StartCommand()) is True
        wait_until(lambda: supervisor.state == LifecycleState.RUNNING)

        settings.serverUpdate.autoUpdateOnStop = True
        # The check lands on the lifecycle thread, like every other commit.
        assert runtime.submit_observation(_check_message(available)) is True
        wait_until(
            lambda: _update_info(supervisor)["queued"] is True,
            message="a detected update was never armed",
        )

        # Turning the setting off afterwards does not disarm what armed.
        settings.serverUpdate.autoUpdateOnStop = False
        assert (
            runtime.submit_observation(
                _check_message(
                    ServerUpdateStatus(11823001, 12004871, verdict="up_to_date")
                )
            )
            is True
        )
        wait_until(lambda: _update_info(supervisor)["verdict"] == "up_to_date")
        assert _update_info(supervisor)["queued"] is True


def _free_udp_port():
    """A UDP port nothing is listening on, for a listener test to own."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("0.0.0.0", 0))
        return probe.getsockname()[1]


class TestAutoStartPortHold:
    """The real listener on a port this test owns: not recorded no-op calls."""

    def _manager(self, settings, controller):
        from src.auto_start import AutoStartManager

        bus = EventBus()
        return AutoStartManager(controller, bus, settings), bus

    def test_the_queue_holds_the_game_port_and_a_spent_queue_re_arms_it(self, settings):
        settings.palserver.port = _free_udp_port()

        class _Controller:
            state = LifecycleState.STOPPED

        manager, bus = self._manager(settings, _Controller())
        try:
            manager.listen_palworld_access()
            wait_until(
                lambda: manager.sock is not None, message="the listener never armed"
            )
            assert manager.sock.getsockname()[1] == settings.palserver.port

            bus.publish(
                Event.SERVER_UPDATE,
                {"queued": True, "running": False, "revision": 1},
            )
            wait_until(
                lambda: manager.sock is None,
                message="the queue did not release the game port",
            )

            # Still released while the download runs.
            bus.publish(
                Event.SERVER_UPDATE,
                {"queued": False, "running": True, "revision": 2},
            )
            assert manager.sock is None

            # Spent: the server is down, so the listener arms again and holds
            # the port the next connection is detected on.
            bus.publish(
                Event.SERVER_UPDATE,
                {"queued": False, "running": False, "revision": 3},
            )
            wait_until(
                lambda: manager.sock is not None,
                message="a spent queue never re-armed the listener",
            )
            assert manager.sock.getsockname()[1] == settings.palserver.port
        finally:
            manager.close()

    def test_an_older_update_event_cannot_re_arm_the_listener_mid_download(
        self, settings
    ):
        settings.palserver.port = _free_udp_port()

        class _Controller:
            state = LifecycleState.STOPPED

        manager, bus = self._manager(settings, _Controller())
        try:
            bus.publish(
                Event.SERVER_UPDATE,
                {"queued": False, "running": True, "revision": 10},
            )
            # An older commit landing late must be ignored: acting on it would
            # bind the game port again while steamcmd is still downloading.
            bus.publish(
                Event.SERVER_UPDATE,
                {"queued": False, "running": False, "revision": 9},
            )
            time.sleep(0.3)
            assert manager.sock is None
        finally:
            manager.close()


class TestDashboardSurface:
    def _render(self, settings, server_update):
        snapshot = {
            "revision": 1,
            "state": "STOPPED",
            "playerData": "unknown",
            "playerCount": 0,
            "players": [],
            "banned_players": [],
            "serverUpdate": server_update,
        }
        controller = type("C", (), {"can_sync_bans": False})()
        controller.get_snapshot = lambda: snapshot
        server = WebServer(controller, settings=settings, bus=EventBus())
        server.app.secret_key = settings.security.sessionSecretKey
        server.app.config["WTF_CSRF_ENABLED"] = False
        client = server.app.test_client()
        client.post(
            "/login",
            data={"username": settings.web.username, "password": settings.web.password},
        )
        return client.get("/").get_data(as_text=True)

    @staticmethod
    def _update_payload(**overrides):
        base = {
            "enabled": True,
            "verdict": "update_available",
            "installedBuild": 11823001,
            "latestBuild": 12004871,
            "checkFailed": False,
            "offerUpdate": True,
            "steamcmdConfigured": True,
            "queued": False,
            "running": False,
            "progress": None,
            "error": None,
        }
        base.update(overrides)
        return base

    @staticmethod
    def _is_hidden(html, element_id):
        tag = html.split(f'id="{element_id}"', 1)[1].split(">", 1)[0]
        return "display: none;" in tag

    def test_update_available_renders_the_card_and_offers_the_button(self, settings):
        settings.serverUpdate.enabled = True
        settings.serverUpdate.steamcmdPath = "/usr/bin/steamcmd"
        html = self._render(settings, self._update_payload())

        assert 'id="serverUpdateCard"' in html
        assert "Installed build 11823001 — build 12004871 is available." in html
        assert not self._is_hidden(html, "updateServerBtn")

    @pytest.mark.parametrize(
        ("server_update", "visible", "expected"),
        [
            (
                {"verdict": "up_to_date", "latestBuild": 11823001},
                False,
                "Up to date (build 11823001).",
            ),
            (
                {"verdict": "installed_unknown", "installedBuild": None},
                True,
                "Installed build unreadable — the newest build is 12004871.",
            ),
            (
                {"verdict": "update_available"},
                True,
                "Installed build 11823001 — build 12004871 is available.",
            ),
            (
                {"verdict": "update_available", "installedBuild": None},
                True,
                "Build 12004871 is available.",
            ),
            (
                {"verdict": None, "checkFailed": True},
                True,
                "The build check failed.",
            ),
            (
                {"verdict": None, "checkFailed": False},
                False,
                "Checking for updates…",
            ),
        ],
    )
    def test_the_build_card_copy_per_verdict(
        self, settings, server_update, visible, expected
    ):
        settings.serverUpdate.enabled = True
        settings.serverUpdate.steamcmdPath = "steamcmd"
        html = self._render(settings, self._update_payload(**server_update))
        assert self._is_hidden(html, "serverUpdateCard") is (not visible)
        paragraph = html.split('id="serverUpdateText"', 1)[1].split("</p>", 1)[0]

        assert expected in paragraph
        if server_update["verdict"] == "update_available":
            assert (
                "11823001" in paragraph or server_update.get("installedBuild") is None
            )

    def test_an_update_is_not_offered_without_a_configured_steamcmd(self, settings):
        settings.serverUpdate.enabled = True
        settings.serverUpdate.steamcmdPath = ""
        html = self._render(settings, self._update_payload(steamcmdConfigured=False))

        assert self._is_hidden(html, "updateServerBtn")

    def test_start_is_not_offered_while_a_build_update_runs(self, settings):
        settings.serverUpdate.enabled = True
        settings.serverUpdate.steamcmdPath = "steamcmd"
        html = self._render(settings, self._update_payload(running=True))

        assert self._is_hidden(html, "onBtn")

    def test_the_card_is_absent_when_the_feature_is_off(self, settings):
        settings.serverUpdate.enabled = False
        html = self._render(settings, {"enabled": False})

        assert 'id="serverUpdateCard"' not in html


def _controller_and_dashboard(settings, tmp_path, monkeypatch, marker):
    """A real controller behind the dashboard on the shared fakes."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / marker).touch()
    settings.palserver.pollingRate = 0.05
    settings.palserver.exePath = str(tmp_path / "PalServer.exe")
    settings.autoStop.enabled = False
    settings.serverUpdate.enabled = True
    settings.serverUpdate.steamcmdPath = STANDIN
    settings.serverUpdate.autoUpdateOnStop = False
    # The runtime binds the runner at construction: patch the module the
    # binding reads, then build the real controller on the shared fakes.
    monkeypatch.setattr("src.lifecycle.runtime.run_server_update", standin)

    from src.palworld_control import PalWorldController

    bus = EventBus()
    pm = FakeProcessManager()
    players = PlayerManager(
        settings=settings, bus=bus, data_file=str(tmp_path / "players.json")
    )
    bans = BanlistManager(
        settings=settings, bus=bus, banlist_path=str(tmp_path / "banlist.txt")
    )
    controller = PalWorldController(
        FakeClient(), pm, players, bans, bus, settings, clock=FakeClock()
    )
    controller.start()
    server = WebServer(controller, settings=settings, bus=bus)
    server.app.secret_key = settings.security.sessionSecretKey
    server.app.config["WTF_CSRF_ENABLED"] = False
    page = server.app.test_client()
    page.post(
        "/login",
        data={"username": settings.web.username, "password": settings.web.password},
    )
    return controller, server, pm, page


class TestProgressOverSse:
    def test_a_stalled_download_reaches_the_stream_and_finishes_after_release(
        self, settings, tmp_path, monkeypatch
    ):
        controller, server, _pm, page = _controller_and_dashboard(
            settings, tmp_path, monkeypatch, "stage-gate-update"
        )
        events = queue.Queue()
        server._sse_clients.append(events)

        try:
            response = page.post(
                "/action",
                data={"action": "updateServer"},
                content_type="application/x-www-form-urlencoded",
            )
            assert response.get_json()["success"] is True

            progress_event = None
            deadline = time.monotonic() + 15
            while progress_event is None and time.monotonic() < deadline:
                try:
                    event = json.loads(events.get(timeout=1).removeprefix("data: "))
                except queue.Empty:
                    continue
                info = event["data"].get("serverUpdate") or {}
                if info.get("running") and info.get("progress"):
                    progress_event = info
            assert progress_event is not None, "no progress event reached the stream"
            assert progress_event["progress"]["phase"] == "downloading"
            assert progress_event["progress"]["percent"] == pytest.approx(10.0)

            (tmp_path / "release").touch()
            wait_until(
                lambda: not controller.get_snapshot()["serverUpdate"]["running"],
                timeout=15,
            )
            wait_until(
                lambda: controller.get_snapshot()["serverUpdate"]["error"] is None
            )
        finally:
            server.close()
            controller.close()


class TestStartRefusedDuringAnUpdate:
    def test_a_start_during_a_download_answers_with_the_refusal(
        self, settings, tmp_path, monkeypatch
    ):
        controller, server, pm, page = _controller_and_dashboard(
            settings, tmp_path, monkeypatch, "gate-update"
        )
        try:
            started = page.post(
                "/action",
                data={"action": "updateServer"},
                content_type="application/x-www-form-urlencoded",
            )
            assert started.get_json()["success"] is True
            wait_until(
                lambda: controller.get_snapshot()["serverUpdate"]["running"],
                timeout=15,
            )
            generation = controller.generation

            response = page.post(
                "/action",
                data={"action": "startServer"},
                content_type="application/x-www-form-urlencoded",
            )

            body = response.get_json()
            assert body["success"] is False
            assert body.get("message")
            assert "update" in body["message"].lower()
            # The refusal is the supervisor's: the server stays down, untouched.
            assert controller.state == LifecycleState.STOPPED
            assert controller.generation == generation
            assert pm.launch_calls == []
        finally:
            (tmp_path / "release").touch()
            server.close()
            controller.close()
