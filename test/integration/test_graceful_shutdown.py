"""The app's own close sequence runs when the OS asks the process to stop.

`run_app()` is the lifetime of the app: it parks in the dashboard, or in a plain
wait when the dashboard is off. A stop signal is delivered on the main thread and
raises out of that park, so the `finally` that has always released the app does
the rest. These tests drive that function with a real controller on the fake
process manager from `test_palworld_control.py`, which covers the whole path a
`systemctl stop` takes: signal, worker shutdown, exit status — and that the
running Palworld server is left alone, since the close sequence releases only
the monitor's own resources.

Real signal delivery is exercised where the OS can deliver to a single process
(`SIGTERM`, POSIX). Windows delivers a console break to a whole process group, so
there the installed handler is called the way the interpreter calls it: on the
main thread, between bytecodes.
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
from src.shutdown import STOP_SIGNAL_NAMES, install_signal_handlers
from test.integration.test_palworld_control import FakeClient, FakeProcessManager
from test.support import wait_until

CONTROLLER_THREAD_NAMES = {
    "palworld-lifecycle",
    "palworld-detection",
    "palworld-poll",
    "palworld-process",
}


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


def park_and_signal(monkeypatch, signum, ticks=2):
    """Deliver *signum* to the main thread once the headless park has ticked.

    Only that one tick delivers: the sleeps after it belong to the close
    sequence, which polls the real clock.
    """
    ticks_seen = []

    def park(seconds):
        ticks_seen.append(seconds)
        if len(ticks_seen) == ticks:
            deliver(signum)

    monkeypatch.setattr(main_module.time, "sleep", park)
    return ticks_seen


def signal_the_os_later(signum, delay=0.3):
    """Send *signum* to this process from a thread, once the park is running."""
    sender = threading.Thread(
        target=lambda: (time.sleep(delay), os.kill(os.getpid(), signum)), daemon=True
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


class TestCloseSequenceRunsOnce:
    def test_the_guarded_call_runs_the_sequence_a_single_time(self):
        sequence = []
        run_once = install_signal_handlers(lambda: sequence.append("close"))

        assert run_once() is True
        assert run_once() is False
        assert sequence == ["close"]

    def test_a_signal_while_the_sequence_runs_is_ignored(self, caplog):
        sequence = []

        def close():
            sequence.append("close")
            deliver(signal.SIGINT)  # a second signal, mid-sequence

        run_once = install_signal_handlers(close)

        with caplog.at_level(logging.INFO):
            assert run_once() is True
            assert run_once() is False

        assert sequence == ["close"]
        assert "SIGINT ignored: Palworld Monitor is already stopping" in caplog.text

    def test_the_dashboard_returning_closes_once_and_a_signal_during_that_is_ignored(
        self, app, settings, monkeypatch, caplog
    ):
        """The dashboard ending is one exit; a signal arriving in that close does nothing."""
        settings.web.enabled = True
        identity = running_server(app.controller, app.process_manager)
        close_started = threading.Event()
        finish_close = threading.Event()
        real_close = app.controller.close

        def close_that_takes_a_moment():
            """Hold the close open, so a signal arrives while it is in flight."""
            close_started.set()
            finish_close.wait(5)
            return real_close()

        class DashboardThatStops:
            """Stands in for the web server: `run()` returns, as when it shuts down."""

            def __init__(self, controller, bus=None, settings=None):
                self.closed = False

            def run(self):
                pass

            def close(self):
                self.closed = True

        def signal_during_the_close():
            close_started.wait(5)
            deliver(signal.SIGINT)
            finish_close.set()

        watcher = threading.Thread(target=signal_during_the_close, daemon=True)
        watcher.start()
        monkeypatch.setattr(app.controller, "close", close_that_takes_a_moment)
        monkeypatch.setattr(main_module, "WebServer", DashboardThatStops)
        monkeypatch.setattr(main_module, "print_web_link", lambda port: None)

        with caplog.at_level(logging.INFO):
            main_module.run_app(
                app.controller, app.process_manager, app.bus, app.settings
            )
        watcher.join(10)

        assert not watcher.is_alive()
        assert app.process_manager.closed is True
        assert app.process_manager.terminate_calls == []
        assert app.process_manager.tracked_identity == identity
        assert active_controller_threads() == []
        assert "SIGINT ignored: Palworld Monitor is already stopping" in caplog.text
        assert "received; stopping Palworld Monitor" not in caplog.text


class TestStopSignalRunsTheCloseSequence:
    def test_stop_signal_leaves_the_running_server_running_and_exits_cleanly(
        self, app, monkeypatch, caplog
    ):
        identity = running_server(app.controller, app.process_manager)
        park_and_signal(monkeypatch, signal.SIGINT)

        with caplog.at_level(logging.INFO):
            with pytest.raises(SystemExit) as raised:
                main_module.run_app(
                    app.controller, app.process_manager, app.bus, app.settings
                )

        assert raised.value.code == 0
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
        signal_the_os_later(signal.SIGTERM)

        with caplog.at_level(logging.INFO):
            with pytest.raises(SystemExit) as raised:
                main_module.run_app(
                    app.controller, app.process_manager, app.bus, app.settings
                )

        assert raised.value.code == 0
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
        park_and_signal(monkeypatch, signal.SIGINT)

        with caplog.at_level(logging.INFO):
            with pytest.raises(SystemExit) as raised:
                main_module.run_app(
                    app.controller, app.process_manager, app.bus, app.settings
                )
        watcher.join(10)

        assert raised.value.code == 0
        assert not watcher.is_alive()
        # The sequence completed exactly once, and stopped no server on the way.
        assert app.process_manager.closed is True
        assert app.process_manager.terminate_calls == []
        assert "SIGINT ignored: Palworld Monitor is already stopping" in caplog.text
        assert caplog.text.count("received; stopping Palworld Monitor") == 1

    def test_signal_unwinds_before_running_close_sequence(
        self, app, settings, monkeypatch
    ):
        """The signal handler only raises SystemExit; cleanup runs after the server unwinds."""
        settings.web.enabled = True
        events = []

        class RecordingDashboard:
            def __init__(self, controller, bus=None, settings=None):
                pass

            def run(self):
                try:
                    deliver(signal.SIGINT)
                finally:
                    events.append("web_unwound")

            def close(self):
                events.append("web_close")

        monkeypatch.setattr(main_module, "WebServer", RecordingDashboard)
        monkeypatch.setattr(main_module, "print_web_link", lambda port: None)

        with pytest.raises(SystemExit) as raised:
            main_module.run_app(
                app.controller, app.process_manager, app.bus, app.settings
            )

        assert raised.value.code == 0
        assert events == ["web_unwound", "web_close"]
