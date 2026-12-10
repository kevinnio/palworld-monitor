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
    ServerUpdateRequest,
    StartCommand,
    StopCommand,
)
from src.lifecycle.runtime import LifecycleRuntime
from src.lifecycle.supervisor import Supervisor
from src.player_manager import PlayerManager
from src.server_update import (
    ServerUpdateRequestResult,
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

    def test_an_empty_install_dir_derives_from_the_executable(
        self, update_env, settings, tmp_path
    ):
        runtime, supervisor, _client, _pm, _cwd = update_env
        exe = tmp_path / "steamapps" / "common" / "PalServer" / "PalServer.exe"
        exe.parent.mkdir(parents=True)
        exe.write_text("")
        settings.palserver.exePath = str(exe)

        command = ServerUpdateCommand()
        assert runtime.submit_command(command) is True
        wait_until(lambda: not _update_info(supervisor)["running"])

        argv = _argv_log(tmp_path)
        # SteamCMD writes the app's files straight into this folder, so it is
        # the one already holding PalServer.exe — not the `common` folder
        # beside it, which would get a second copy of the server.
        assert f"+force_install_dir\n{exe.parent}" in argv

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
    def test_an_update_pressed_while_players_are_online_queues_until_stop(
        self, update_env
    ):
        runtime, supervisor, _client, pm, tmp_path = update_env
        pm.launch_identity = ProcessIdentity(pid=4242, create_time=1.0)

        start = StartCommand()
        assert runtime.submit_command(start) is True
        wait_until(lambda: supervisor.state == LifecycleState.RUNNING)

        command = ServerUpdateCommand()
        assert runtime.submit_command(command) is True
        assert command.ok is True
        assert command.queued is True  # running: it queues, not runs
        assert _update_info(supervisor)["queued"] is True
        assert not (tmp_path / "argv").exists()

        stop = StopCommand()
        assert runtime.submit_command(stop) is True
        # Whoever stopped it, the queued update fires on reaching STOPPED.
        wait_until(
            lambda: (tmp_path / "argv").exists(), message="queued update never ran"
        )
        wait_until(lambda: not _update_info(supervisor)["running"])
        wait_until(lambda: _update_info(supervisor)["error"] is None)
        assert "+app_update" in _argv_log(tmp_path)

    def test_the_save_is_attempted_while_the_server_is_still_running(self, update_env):
        runtime, supervisor, client, pm, tmp_path = update_env
        pm.launch_identity = ProcessIdentity(pid=4444, create_time=1.0)
        assert runtime.submit_command(StartCommand()) is True
        wait_until(lambda: supervisor.state == LifecycleState.RUNNING)

        # Record the order the process worker ran things in: the save must
        # reach the still-up server before the stop takes REST down.
        order = []
        original_save = client.save_server

        def save():
            order.append("save")
            return original_save()

        original_terminate = pm.terminate_process

        def terminate(identity):
            order.append("stop")
            return original_terminate(identity)

        client.save_server = save
        pm.terminate_process = terminate

        assert runtime.submit_command(ServerUpdateCommand()) is True
        assert _update_info(supervisor)["queued"] is True
        assert runtime.submit_command(StopCommand()) is True

        wait_until(
            lambda: (tmp_path / "argv").exists(), message="queued update never ran"
        )
        wait_until(lambda: not _update_info(supervisor)["running"])
        wait_until(lambda: _update_info(supervisor)["error"] is None)
        assert order == ["save", "stop"]
        assert client.save_calls == 1

    def test_an_update_applied_on_a_stop_does_not_start_the_server_again(
        self, update_env
    ):
        runtime, supervisor, _client, pm, tmp_path = update_env
        pm.launch_identity = ProcessIdentity(pid=4343, create_time=1.0)

        assert runtime.submit_command(StartCommand()) is True
        wait_until(lambda: supervisor.state == LifecycleState.RUNNING)
        assert runtime.submit_command(ServerUpdateCommand()) is True
        assert _update_info(supervisor)["queued"] is True
        assert runtime.submit_command(StopCommand()) is True

        wait_until(
            lambda: (tmp_path / "argv").exists(), message="queued update never ran"
        )
        wait_until(lambda: not _update_info(supervisor)["running"])
        wait_until(lambda: _update_info(supervisor)["error"] is None)
        assert supervisor.state == LifecycleState.STOPPED
        assert len(pm.launch_calls) == 1  # started once, not again after the update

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

    def test_a_check_without_a_configured_steamcmd_arms_nothing(
        self, update_env, settings
    ):
        runtime, supervisor, _client, pm, _cwd = update_env
        settings.serverUpdate.steamcmdPath = ""
        settings.serverUpdate.autoUpdateOnStop = True
        pm.launch_identity = ProcessIdentity(pid=5152, create_time=1.0)
        assert runtime.submit_command(StartCommand()) is True
        wait_until(lambda: supervisor.state == LifecycleState.RUNNING)

        runtime.submit_observation(
            _check_message(
                ServerUpdateStatus(11823001, 12004871, verdict="update_available")
            )
        )
        wait_until(lambda: _update_info(supervisor)["verdict"] == "update_available")
        # An automatic update no steamcmd can run is never queued.
        assert _update_info(supervisor)["queued"] is False

    def test_a_request_without_steamcmd_is_refused_with_a_reason(
        self, update_env, settings
    ):
        runtime, _supervisor, _client, _pm, _cwd = update_env
        settings.serverUpdate.steamcmdPath = ""

        command = ServerUpdateCommand()
        runtime.submit_command(command)  # False: the command was refused
        assert command.done.is_set()
        assert command.ok is False
        assert "steamcmdPath" in command.reason

    def test_a_queued_update_is_not_launched_once_the_server_is_running(
        self, update_env, tmp_path
    ):
        """The shared worker re-checks the state before it runs steamcmd."""
        runtime, supervisor, _client, pm, _cwd = update_env
        pm.launch_identity = ProcessIdentity(pid=6161, create_time=1.0)
        assert runtime.submit_command(StartCommand()) is True
        wait_until(lambda: supervisor.state == LifecycleState.RUNNING)

        request = ServerUpdateRequest(
            generation=supervisor.generation,
            install_dir=str(tmp_path),
            steamcmd_path=STANDIN,
            validate=False,
        )
        runtime._process_requests.put(request)

        wait_until(
            lambda: "no longer stopped" in (_update_info(supervisor)["error"] or ""),
            message="the skipped update never reported a reason",
        )
        assert not (tmp_path / "argv").exists()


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
    def _login(self, server, settings):
        client = server.app.test_client()
        client.post(
            "/login",
            data={"username": settings.web.username, "password": settings.web.password},
        )
        return client

    def _server(self, controller, settings):
        server = WebServer(controller, settings=settings, bus=EventBus())
        server.app.secret_key = settings.security.sessionSecretKey
        server.app.config["WTF_CSRF_ENABLED"] = False
        return server

    def test_update_available_renders_the_card_and_offers_the_button(self, settings):
        settings.serverUpdate.enabled = True
        settings.serverUpdate.steamcmdPath = "/usr/bin/steamcmd"
        snapshot = {
            "revision": 1,
            "state": "STOPPED",
            "playerData": "unknown",
            "playerCount": 0,
            "players": [],
            "banned_players": [],
            "serverUpdate": {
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
            },
        }
        controller = type("C", (), {})()
        controller.get_snapshot = lambda: snapshot
        controller.can_sync_bans = False

        html = (
            self._login(self._server(controller, settings), settings)
            .get("/")
            .get_data(as_text=True)
        )

        assert 'id="serverUpdateCard"' in html
        assert "Build 12004871 is available." in html
        assert "installed 11823001" not in html
        button_tag = html.split('id="updateServerBtn"', 1)[1].split(">", 1)[0]
        assert "display: none;" not in button_tag

    def _render_update_card(self, settings, server_update):
        settings.serverUpdate.enabled = True
        settings.serverUpdate.steamcmdPath = "steamcmd"
        update = {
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
            **server_update,
        }
        snapshot = {
            "revision": 1,
            "state": "STOPPED",
            "playerData": "unknown",
            "playerCount": 0,
            "players": [],
            "banned_players": [],
            "serverUpdate": update,
        }
        controller = type("C", (), {})()
        controller.get_snapshot = lambda: snapshot
        controller.can_sync_bans = False
        return (
            self._login(self._server(controller, settings), settings)
            .get("/")
            .get_data(as_text=True)
        )

    @pytest.mark.parametrize(
        ("server_update", "expected"),
        [
            (
                {"verdict": "up_to_date", "latestBuild": 11823001},
                "Up to date (build 11823001).",
            ),
            (
                {"verdict": "installed_unknown", "installedBuild": None},
                "Installed build unreadable — the newest build is 12004871.",
            ),
            (
                {"verdict": "update_available"},
                "Build 12004871 is available.",
            ),
        ],
    )
    def test_the_build_card_copy_per_verdict(self, settings, server_update, expected):
        html = self._render_update_card(settings, server_update)
        paragraph = html.split('id="serverUpdateText"', 1)[1].split("</p>", 1)[0]

        assert expected in paragraph
        if server_update["verdict"] == "update_available":
            assert "installed" not in paragraph.lower()

    def test_a_snapshot_without_update_data_renders_checking_and_no_button(
        self, web_app_factory, settings
    ):
        settings.serverUpdate.enabled = True

        html = self._login(web_app_factory, settings).get("/").get_data(as_text=True)

        assert 'id="serverUpdateCard"' in html
        assert "Checking for updates…" in html
        button_tag = html.split('id="updateServerBtn"', 1)[1].split(">", 1)[0]
        assert "display: none;" in button_tag

    def test_an_update_is_not_offered_without_a_configured_steamcmd(self, settings):
        """The default install must not advertise an action that can only refuse."""
        settings.serverUpdate.enabled = True
        settings.serverUpdate.steamcmdPath = ""
        snapshot = {
            "revision": 1,
            "state": "STOPPED",
            "playerData": "unknown",
            "playerCount": 0,
            "players": [],
            "banned_players": [],
            "serverUpdate": {
                "enabled": True,
                "verdict": "update_available",
                "installedBuild": 11823001,
                "latestBuild": 12004871,
                "checkFailed": False,
                "offerUpdate": True,
                "steamcmdConfigured": False,
                "queued": False,
                "running": False,
                "progress": None,
                "error": None,
            },
        }
        controller = type("C", (), {})()
        controller.get_snapshot = lambda: snapshot
        controller.can_sync_bans = False

        html = (
            self._login(self._server(controller, settings), settings)
            .get("/")
            .get_data(as_text=True)
        )

        button_tag = html.split('id="updateServerBtn"', 1)[1].split(">", 1)[0]
        assert "display: none;" in button_tag

    def test_start_is_not_offered_while_a_build_update_runs(self, settings):
        settings.serverUpdate.enabled = True
        settings.serverUpdate.steamcmdPath = "steamcmd"
        snapshot = {
            "revision": 1,
            "state": "STOPPED",
            "playerData": "unknown",
            "playerCount": 0,
            "players": [],
            "banned_players": [],
            "serverUpdate": {
                "enabled": True,
                "verdict": "update_available",
                "installedBuild": 11823001,
                "latestBuild": 12004871,
                "checkFailed": False,
                "offerUpdate": True,
                "steamcmdConfigured": True,
                "queued": False,
                "running": True,
                "progress": None,
                "error": None,
            },
        }
        controller = type("C", (), {})()
        controller.get_snapshot = lambda: snapshot
        controller.can_sync_bans = False

        html = (
            self._login(self._server(controller, settings), settings)
            .get("/")
            .get_data(as_text=True)
        )

        start_tag = html.split('id="onBtn"', 1)[1].split(">", 1)[0]
        assert "display: none;" in start_tag

    def test_the_card_is_absent_when_the_feature_is_off(self, settings):
        settings.serverUpdate.enabled = False
        controller = type("C", (), {})()
        controller.get_snapshot = lambda: {
            "revision": 0,
            "state": "STOPPED",
            "playerData": "unknown",
            "playerCount": 0,
            "players": [],
            "banned_players": [],
            "serverUpdate": {"enabled": False},
        }
        controller.can_sync_bans = False

        html = (
            self._login(self._server(controller, settings), settings)
            .get("/")
            .get_data(as_text=True)
        )

        assert 'id="serverUpdateCard"' not in html

    def test_the_action_request_reports_queued_updates_in_one_line(
        self, auth_client, web_app_factory
    ):
        web_app_factory.palworld_controller.queue_server_update.return_value = (
            ServerUpdateRequestResult(ok=True, queued=True)
        )

        response = auth_client.post(
            "/action",
            data={"action": "updateServer"},
            content_type="application/x-www-form-urlencoded",
        )

        body = response.get_json()
        assert body["success"] is True
        assert "Update queued" in body["message"]

    def test_a_refused_request_answers_with_its_reason(
        self, auth_client, web_app_factory
    ):
        web_app_factory.palworld_controller.queue_server_update.return_value = (
            ServerUpdateRequestResult(ok=False, reason="an update is already queued")
        )

        response = auth_client.post(
            "/action",
            data={"action": "updateServer"},
            content_type="application/x-www-form-urlencoded",
        )

        body = response.get_json()
        assert body["success"] is False
        assert "an update is already queued" in body["message"]


class TestProgressOverSse:
    @pytest.mark.parametrize(
        "marker, expected_percent",
        [
            ("gate-update", 12.3),  # steamcmd printed a progress line
            ("stage-gate-update", 10.0),  # only the staged folder has data
        ],
    )
    def test_a_stalled_download_reaches_the_stream_and_finishes_after_release(
        self, settings, tmp_path, monkeypatch, marker, expected_percent
    ):
        monkeypatch.chdir(tmp_path)
        (tmp_path / marker).touch()
        settings.palserver.pollingRate = 0.05
        settings.palserver.exePath = str(tmp_path / "PalServer.exe")
        settings.autoStop.enabled = False
        settings.serverUpdate.steamcmdPath = STANDIN

        # The runtime binds the runner at construction: patch the module the
        # binding reads, then build the real controller on the shared fakes.
        monkeypatch.setattr("src.lifecycle.runtime.run_server_update", standin)

        from src.palworld_control import PalWorldController

        bus = EventBus()
        pm = FakeProcessManager()
        client = FakeClient()
        players = PlayerManager(
            settings=settings, bus=bus, data_file=str(tmp_path / "players.json")
        )
        bans = BanlistManager(
            settings=settings, bus=bus, banlist_path=str(tmp_path / "banlist.txt")
        )
        controller = PalWorldController(
            client, pm, players, bans, bus, settings, clock=FakeClock()
        )
        controller.start()
        server = WebServer(controller, settings=settings, bus=bus)
        server.app.secret_key = settings.security.sessionSecretKey
        server.app.config["WTF_CSRF_ENABLED"] = False
        events = queue.Queue()
        server._sse_clients.append(events)

        try:
            login = server.app.test_client()
            login.post(
                "/login",
                data={
                    "username": settings.web.username,
                    "password": settings.web.password,
                },
            )
            response = login.post(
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
            assert progress_event["progress"]["percent"] == pytest.approx(
                expected_percent
            )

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
    """A start the supervisor refuses during a download must say why.

    The dashboard stops offering Start while an update runs, but a page open
    before it began (or a scripted POST) still sends the action. The answer
    carries the refusal so the existing feedback line can show it.
    """

    REFUSAL = "The server cannot start while a PalServer build update is running."

    def _controller_and_page(self, settings, tmp_path, monkeypatch, *, gated):
        """A real controller behind the dashboard on the shared fakes."""
        monkeypatch.chdir(tmp_path)
        if gated:
            (tmp_path / "gate-update").touch()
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

    def test_a_start_during_a_download_answers_with_the_refusal(
        self, settings, tmp_path, monkeypatch
    ):
        controller, server, pm, page = self._controller_and_page(
            settings, tmp_path, monkeypatch, gated=True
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
            assert body["message"] == self.REFUSAL
            # The refusal is the supervisor's: the server stays down, untouched.
            assert controller.state == LifecycleState.STOPPED
            assert controller.generation == generation
            assert pm.launch_calls == []
        finally:
            (tmp_path / "release").touch()
            server.close()
            controller.close()

    def test_an_ordinary_start_still_answers_without_a_message(
        self, settings, tmp_path, monkeypatch
    ):
        controller, server, pm, page = self._controller_and_page(
            settings, tmp_path, monkeypatch, gated=False
        )
        try:
            pm.launch_identity = ProcessIdentity(2100, 21.0)
            accepted = page.post(
                "/action",
                data={"action": "startServer"},
                content_type="application/x-www-form-urlencoded",
            ).get_json()

            # The accepted start answers exactly as it did before: no feedback.
            assert "message" not in accepted
            assert "success" not in accepted
            assert accepted["data"]["state"] in (
                LifecycleState.STARTING,
                LifecycleState.RUNNING,
            )
            wait_until(lambda: pm.launch_calls)

            # A refusal for any other reason (already running) stays wordless.
            refused = page.post(
                "/action",
                data={"action": "startServer"},
                content_type="application/x-www-form-urlencoded",
            ).get_json()
            assert "message" not in refused
            assert "success" not in refused
        finally:
            server.close()
            controller.close()
