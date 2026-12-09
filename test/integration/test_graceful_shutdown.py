"""The app's own close sequence runs when the OS asks the process to stop.

`run_app()` is the lifetime of the app: it parks until a stop is asked for, with
the dashboard serving on its own thread or, with the dashboard off, in a plain
wait. A stop signal only records the signal and sets the event the park waits on;
the park returns and the `finally` that has always released the app closes it.
Nothing is raised out of the signal frame, so the park is not the only place a
signal can be honoured: one that arrives before the wait starts is still acted
on. These tests drive that function with a real controller on the shared fakes in
`test/support/`, which covers the whole path a `systemctl stop` takes: signal,
worker shutdown, exit status — and that the running Palworld server is left
alone, since the close sequence releases only the monitor's own resources.

Real signal delivery is exercised where the OS can deliver to a single process
(`SIGTERM`, POSIX). Windows delivers a console break to a whole process group, so
the rest call the installed handler the way the interpreter calls it.
"""

import logging
import os
import signal
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import src.main as main_module
from src.banlist_manager import BanlistManager
from src.events import EventBus
from src.lifecycle.messages import LifecycleState, ProcessIdentity
from src.palworld_control import PalWorldController
from src.player_manager import PlayerManager
from src.shutdown import (
    MAX_RECORDED_IGNORED_SIGNALS,
    STOP_SIGNAL_NAMES,
    install_signal_handlers,
)
from test.support import (
    CONTROLLER_THREAD_NAMES,
    FakeClient,
    FakeProcessManager,
    wait_until,
)


def active_controller_threads():
    return [
        thread
        for thread in threading.enumerate()
        if thread.name in CONTROLLER_THREAD_NAMES and thread.is_alive()
    ]


def deliver(signum):
    """Run the installed handler for *signum*, as the interpreter runs it."""
    handler = signal.getsignal(signum)
    assert callable(handler), f"no handler installed for {signal.Signals(signum).name}"
    handler(signum, None)


def deliver_later(signum, delay=0.1):
    """Run the installed handler from another thread, as a console break may."""
    sender = threading.Thread(
        target=lambda: (time.sleep(delay), deliver(signum)), daemon=True
    )
    sender.start()
    return sender


def running_server(controller, process_manager):
    """A tracked PalServer the controller has adopted and reports RUNNING."""
    identity = ProcessIdentity(1001, 10.0)
    process_manager.found = identity
    process_manager.alive.add(identity.pid)
    controller.start()
    wait_until(lambda: controller.state == LifecycleState.RUNNING)
    return identity


class FakeDashboard:
    """Stands in for the dashboard: serving until *serving_for* passes."""

    def __init__(self, controller, bus=None, settings=None, serving_for=0.3):
        self.starts = 0
        self.closed = False
        self._serving_until = time.monotonic() + serving_for
        self.events = []

    def start(self):
        self.starts += 1
        self.events.append("start")

    def is_serving(self):
        return time.monotonic() < self._serving_until

    def close(self):
        self.closed = True
        self.events.append("close")


@pytest.fixture(autouse=True)
def restore_signal_handlers():
    """`run_app()` installs handlers on the process; hand the previous ones back."""
    installed = {
        signum: signal.getsignal(signum)
        for signum in (getattr(signal, name, None) for name in STOP_SIGNAL_NAMES)
        if signum is not None
    }
    yield
    for signum, handler in installed.items():
        signal.signal(signum, handler)


@pytest.fixture
def app(settings, tmp_path, monkeypatch):
    """What `run_app()` wires: a real controller on fakes, headless, no auto-start."""
    settings.palserver.pollingRate = 0.01
    settings.autoStop.enabled = False
    settings.autoStart.enabled = False
    settings.web.enabled = False

    bus = EventBus()
    process_manager = FakeProcessManager()
    controller = PalWorldController(
        settings=settings,
        client=FakeClient(),
        process_manager=process_manager,
        player_manager=PlayerManager(
            settings=settings, bus=bus, data_file=str(tmp_path / "players.json")
        ),
        banlist_manager=BanlistManager(
            settings=settings, banlist_path=str(tmp_path / "banlist.txt"), bus=bus
        ),
        bus=bus,
    )
    controller._supervisor.server_starting_cooldown = 0
    controller._supervisor.server_stopping_cooldown = 0
    controller._supervisor.poll_interval = 0

    yield SimpleNamespace(
        controller=controller,
        process_manager=process_manager,
        bus=bus,
        settings=settings,
    )
    controller.close()


class TestSignalHandlers:
    def test_the_guarded_call_runs_the_sequence_a_single_time(self):
        sequence = []
        stop = threading.Event()
        run_once = install_signal_handlers(stop.set, lambda: sequence.append("close"))

        assert run_once() is True
        assert run_once() is False
        assert sequence == ["close"]

    def test_a_signal_asks_for_the_stop_and_never_runs_the_sequence(self, caplog):
        """The handler's whole job: record the signal and wake the parked loop."""
        stop = threading.Event()
        sequence = []
        run_once = install_signal_handlers(stop.set, lambda: sequence.append("close"))

        deliver(signal.SIGINT)

        assert stop.is_set() is True
        assert sequence == []
        with caplog.at_level(logging.INFO):
            run_once()
        assert "SIGINT received; stopping Palworld Monitor" in caplog.text

    def test_a_signal_while_the_sequence_runs_is_ignored(self, caplog):
        sequence = []
        stop = threading.Event()

        def close():
            sequence.append("close")
            deliver(signal.SIGINT)  # a second signal, mid-sequence

        run_once = install_signal_handlers(stop.set, close)

        deliver(signal.SIGINT)
        with caplog.at_level(logging.INFO):
            assert run_once() is True
            assert run_once() is False

        assert sequence == ["close"]
        assert "SIGINT ignored: Palworld Monitor is already stopping" in caplog.text

    def test_repeated_signals_are_recorded_at_most_the_cap(self, caplog):
        """A held-down Ctrl+C cannot grow the ignored list without bound."""
        stop = threading.Event()
        run_once = install_signal_handlers(stop.set, lambda: None)

        deliver(signal.SIGINT)
        for _ in range(MAX_RECORDED_IGNORED_SIGNALS * 5):
            deliver(signal.SIGINT)

        with caplog.at_level(logging.INFO):
            run_once()

        assert caplog.text.count("ignored: Palworld Monitor is already stopping") == (
            MAX_RECORDED_IGNORED_SIGNALS
        )

    def test_signals_after_the_sequence_ran_are_not_recorded(self, caplog):
        stop = threading.Event()
        run_once = install_signal_handlers(stop.set, lambda: None)

        deliver(signal.SIGINT)
        with caplog.at_level(logging.INFO):
            run_once()
            caplog.clear()
            for _ in range(5):
                deliver(signal.SIGINT)

        assert caplog.text == ""


class TestStopSignalRunsTheCloseSequence:
    def test_stop_signal_leaves_the_running_server_running_and_exits_cleanly(
        self, app, caplog
    ):
        identity = running_server(app.controller, app.process_manager)
        deliver_later(signal.SIGINT)

        with caplog.at_level(logging.INFO):
            main_module.run_app(
                app.controller, app.process_manager, app.bus, app.settings
            )

        assert "SIGINT received; stopping Palworld Monitor" in caplog.text
        # The monitor releases its own resources only: no stop command is asked
        # for, and the server this run adopted stays exactly as it was.
        assert app.process_manager.terminate_calls == []
        assert app.process_manager.tracked_identity == identity
        assert identity.pid in app.process_manager.alive
        assert "stop command received" not in caplog.text
        assert app.process_manager.closed is True
        assert active_controller_threads() == []

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Windows signals reach a whole process group"
    )
    def test_sigterm_from_the_os_takes_the_same_path(self, app, caplog):
        identity = running_server(app.controller, app.process_manager)
        sender = threading.Thread(
            target=lambda: (time.sleep(0.2), os.kill(os.getpid(), signal.SIGTERM)),
            daemon=True,
        )
        sender.start()

        with caplog.at_level(logging.INFO):
            main_module.run_app(
                app.controller, app.process_manager, app.bus, app.settings
            )

        assert "SIGTERM received; stopping Palworld Monitor" in caplog.text
        assert app.process_manager.terminate_calls == []
        assert app.process_manager.tracked_identity == identity
        assert active_controller_threads() == []

    def test_a_second_stop_signal_during_shutdown_is_ignored(
        self, app, monkeypatch, caplog
    ):
        """The close sequence is still running when a second signal arrives: it does nothing."""
        running_server(app.controller, app.process_manager)
        close_started = threading.Event()
        finish_close = threading.Event()
        real_close = app.controller.close

        def close_that_takes_a_moment():
            """Hold the close open, so a signal arrives while it is in flight."""
            close_started.set()
            finish_close.wait(5)
            return real_close()

        def signal_during_the_close():
            close_started.wait(5)
            deliver(signal.SIGINT)
            finish_close.set()

        watcher = threading.Thread(target=signal_during_the_close, daemon=True)
        watcher.start()
        monkeypatch.setattr(app.controller, "close", close_that_takes_a_moment)

        deliver_later(signal.SIGINT)
        with caplog.at_level(logging.INFO):
            main_module.run_app(
                app.controller, app.process_manager, app.bus, app.settings
            )
        watcher.join(10)

        assert not watcher.is_alive()
        # The sequence completed exactly once, and stopped no server on the way.
        assert app.process_manager.closed is True
        assert app.process_manager.terminate_calls == []
        assert "SIGINT ignored: Palworld Monitor is already stopping" in caplog.text
        assert caplog.text.count("received; stopping Palworld Monitor") == 1


class TestDashboardPark:
    def test_a_signal_before_the_park_begins_is_honoured(
        self, app, settings, monkeypatch, caplog
    ):
        """A console event delivered during startup still closes the app."""
        settings.web.enabled = True

        class DashboardSignallingOnStart(FakeDashboard):
            def start(self):
                super().start()
                deliver(signal.SIGINT)

        monkeypatch.setattr(main_module, "WebServer", DashboardSignallingOnStart)
        monkeypatch.setattr(main_module, "print_web_link", lambda port: None)

        with caplog.at_level(logging.INFO):
            main_module.run_app(
                app.controller, app.process_manager, app.bus, app.settings
            )

        assert "SIGINT received; stopping Palworld Monitor" in caplog.text
        assert active_controller_threads() == []

    def test_the_close_sequence_runs_after_the_dashboard_stops(
        self, app, settings, monkeypatch
    ):
        """Closing the app is the last thing that happens, dashboard first."""
        settings.web.enabled = True
        dashboard = FakeDashboard(app.controller, serving_for=0)
        monkeypatch.setattr(main_module, "WebServer", lambda *a, **k: dashboard)
        monkeypatch.setattr(main_module, "print_web_link", lambda port: None)

        main_module.run_app(app.controller, app.process_manager, app.bus, app.settings)

        assert dashboard.starts == 1
        assert dashboard.closed is True
        assert dashboard.events == ["start", "close"]

    def test_the_dashboard_serving_keeps_the_app_open_until_a_signal(
        self, app, settings, monkeypatch
    ):
        settings.web.enabled = True
        dashboard = FakeDashboard(app.controller, serving_for=30)
        monkeypatch.setattr(main_module, "WebServer", lambda *a, **k: dashboard)
        monkeypatch.setattr(main_module, "print_web_link", lambda port: None)

        deliver_later(signal.SIGINT, delay=0.3)
        main_module.run_app(app.controller, app.process_manager, app.bus, app.settings)

        assert dashboard.closed is True


class TestRealDashboard:
    """The real listener on its own thread, stopped by the same signal path."""

    def test_the_dashboard_serves_until_a_signal_stops_the_app(
        self, app, settings, monkeypatch
    ):
        import socket
        import urllib.request

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        settings.web.enabled = True
        settings.web.port = port
        monkeypatch.setattr(main_module, "print_web_link", lambda web_port: None)

        served = {}

        def request_then_stop():
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/login", timeout=2
                    ) as response:
                        served["status"] = response.status
                        break
                except OSError:
                    time.sleep(0.1)
            deliver(signal.SIGINT)

        request = threading.Thread(target=request_then_stop, daemon=True)
        request.start()
        main_module.run_app(app.controller, app.process_manager, app.bus, settings)
        request.join(10)

        assert served.get("status") == 200
        assert active_controller_threads() == []
        # The listener is released with the app, so the port is free again.
        with pytest.raises(OSError):
            with socket.create_connection(("127.0.0.1", port), timeout=2):
                pass
