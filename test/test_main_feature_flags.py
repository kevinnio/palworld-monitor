"""Startup behavior for the feature flags.

`main()` is the only place that reads `autoStart.enabled` and `web.enabled`, so
these tests run the real auto-start manager and record whether the app actually
binds the game port.
"""

import socket
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import src.main as main_module
from src.auto_start import AutoStartManager
from src.events import EventBus
from src.lifecycle.messages import LifecycleState


def _free_port():
    """A UDP port the host is not using, for a listener nothing competes for."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class RecordingAutoStart(AutoStartManager):
    """The real manager, recording how often it manages to bind the game port."""

    instances = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.port_opens = 0
        type(self).instances.append(self)

    def open_palworld_port_socket(self):
        opened = super().open_palworld_port_socket()
        self.port_opens += int(bool(opened))
        return opened


class FakeWebServer:
    """Stands in for the dashboard; serves until the listener had its chance."""

    def __init__(self, *args, **kwargs):
        self.starts = 0
        self.closed = False
        self._serving = False

    def start(self):
        self.starts += 1
        deadline = time.time() + 1
        while time.time() < deadline and not any(
            manager.sock is not None for manager in RecordingAutoStart.instances
        ):
            time.sleep(0.01)
        self._serving = False

    def is_serving(self):
        return self._serving

    def set_monitor_update(self, notice):
        self.monitor_update = notice

    def close(self):
        self.closed = True


@pytest.fixture
def startup(settings, tmp_path, monkeypatch):
    """`main()` with its I/O faked; returns the pieces it should wire."""
    settings_path = tmp_path / "settings.yaml"
    settings_path.write_text("", encoding="utf-8")
    # A port nobody is listening on, and an executable that exists: enough for
    # `main()` to validate, and the listener never fights a real server.
    settings.palserver.port = _free_port()
    server_exe = tmp_path / "PalServer.exe"
    server_exe.write_text("", encoding="utf-8")
    settings.palserver.exePath = str(server_exe)
    settings.web.port = 8213

    fakes = SimpleNamespace(
        manager=MagicMock(),
        controller=MagicMock(),
        web_server=FakeWebServer(),
        web_server_cls=MagicMock(),
        release_check=MagicMock(),
    )
    fakes.manager.find_process_identity.return_value = None
    fakes.controller.state = LifecycleState.STOPPED
    fakes.controller.start_server.return_value = False
    fakes.web_server_cls.return_value = fakes.web_server
    fakes.bus = EventBus()

    monkeypatch.setattr(RecordingAutoStart, "instances", [])
    monkeypatch.setattr(
        main_module,
        "parse_args",
        lambda: SimpleNamespace(
            **{
                "appDir": None,
                "logging.dir": None,
                "settings": None,
                "palserver.useLGSM": False,
            }
        ),
    )
    monkeypatch.setattr(main_module, "settings", settings)
    monkeypatch.setattr(main_module, "EventBus", lambda: fakes.bus)
    monkeypatch.setattr(main_module, "apply_overrides", lambda args, settings: None)
    monkeypatch.setattr(main_module, "enter_app_dir", lambda app_dir: None)
    monkeypatch.setattr(main_module, "configure_logging", lambda config: config)
    monkeypatch.setattr(
        main_module,
        "_determine_settings_path",
        lambda explicit, app_dir: (str(settings_path), None),
    )
    monkeypatch.setattr(
        main_module, "create_process_manager", lambda settings: fakes.manager
    )
    monkeypatch.setattr(
        main_module, "PalWorldController", lambda **kwargs: fakes.controller
    )
    monkeypatch.setattr(main_module, "PlayerManager", MagicMock)
    monkeypatch.setattr(main_module, "BanlistManager", MagicMock)
    monkeypatch.setattr(main_module, "WebServer", fakes.web_server_cls)
    monkeypatch.setattr(main_module, "AutoStartManager", RecordingAutoStart)
    monkeypatch.setattr(main_module, "print_web_link", lambda port: None)
    monkeypatch.setattr(
        main_module,
        "MonitorUpdateCheck",
        lambda settings, on_notice=None: fakes.release_check,
    )
    printed = []
    monkeypatch.setattr(
        "builtins.print", lambda *a, **k: printed.append(" ".join(map(str, a)))
    )
    fakes.printed = printed
    monkeypatch.setattr("src.api_clients.RestClient", MagicMock)

    return fakes


class TestAutoStartFlag:
    def test_disabled_never_listens_on_the_game_port(self, startup, settings):
        """autoStart.enabled: false — no listener, so a connect attempt starts nothing."""
        settings.autoStart.enabled = False

        main_module.main()

        assert RecordingAutoStart.instances == []
        startup.manager.find_process_identity.assert_not_called()

    def test_enabled_listens_when_no_server_process_exists(self, startup, settings):
        """autoStart.enabled: true — the listener binds the game port."""
        settings.autoStart.enabled = True

        main_module.main()

        assert len(RecordingAutoStart.instances) == 1
        manager = RecordingAutoStart.instances[0]
        assert manager.port_opens == 1
        # main() releases the port again before it returns.
        assert manager.sock is None
        assert manager.listen_thread is None

    def test_enabled_does_not_bind_over_an_undiscovered_server(self, startup, settings):
        """A server main() cannot see yet owns the port; do not fight it."""
        settings.autoStart.enabled = True
        startup.manager.find_process_identity.return_value = MagicMock()

        main_module.main()

        assert len(RecordingAutoStart.instances) == 1
        assert RecordingAutoStart.instances[0].port_opens == 0


class TestWebFlag:
    def test_disabled_starts_no_web_server_and_keeps_monitoring(
        self, startup, settings, monkeypatch
    ):
        """web.enabled: false — no dashboard, and the app parks instead of exiting."""
        settings.web.enabled = False
        parked = []

        def park_until_stopped(stop_requested):
            parked.append(True)
            stop_requested.set()  # as a stop signal does

        monkeypatch.setattr(main_module, "wait_for_shutdown", park_until_stopped)

        main_module.main()

        startup.web_server_cls.assert_not_called()
        assert parked == [True]
        assert RecordingAutoStart.instances[0].listen_thread is None
        startup.controller.close.assert_called_once()

    def test_enabled_serves_the_dashboard(self, startup, settings):
        settings.web.enabled = True

        main_module.main()

        startup.web_server_cls.assert_called_once()
        assert startup.web_server.starts == 1
        assert startup.web_server.closed is True


class TestSettingsMessages:
    """The console says the settings are good only once they have been checked."""

    def test_a_valid_start_announces_the_settings_once(self, startup, settings):
        startup.printed.clear()

        main_module.main()

        assert startup.printed.count("Settings loaded successfully.") == 1

    def test_a_rejected_settings_file_never_announces_success(self, startup, settings):
        settings.palserver.exePath = ""
        startup.printed.clear()

        with pytest.raises(SystemExit) as raised:
            main_module.main()

        assert raised.value.code == 1
        assert "Settings loaded successfully." not in startup.printed


class TestUpdateCheckFlag:
    def test_enabled_registers_the_check_once(self, startup, settings):
        """updateCheck.enabled: true — one release check on the aux worker."""
        settings.updateCheck.enabled = True

        main_module.main()

        startup.controller.set_monitor_update_check.assert_called_once_with(
            startup.release_check.run_once,
            float(settings.updateCheck.checkInterval),
        )
        startup.release_check.close.assert_called_once()

    def test_disabled_never_registers_the_check(self, startup, settings):
        """updateCheck.enabled: false — no release check at boot."""
        settings.updateCheck.enabled = False

        main_module.main()

        startup.controller.set_monitor_update_check.assert_not_called()
