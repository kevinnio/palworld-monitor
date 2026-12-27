# Copyright (c) 2024 Nomomo
# Copyright (c) 2024 Kevin Perez - Modified work

import contextlib
import inspect
import logging
import os
import sys
import threading
from dataclasses import dataclass

from src.cli import parse_args, apply_overrides
from src.banlist_manager import BanlistManager
from src.events import EventBus
from src.palworld_control import PalWorldController
from src.player_manager import PlayerManager
from src.process_manager import create_process_manager
from src.settings import settings
from src.setup_wizard import (
    auto_detect_palserver,
    interactive_setup,
    print_web_link,
)

# `_absolute` is the logging module's, because the log folder is the path a user
# supplies for logging; the app folder resolves a user-supplied path the same way.
from src.logging_setup import (
    BACKUP_SWEEP_INTERVAL_SECONDS,
    _absolute,
    _log_config,
    configure_logging,
    sweep_log_backups,
)
from src.web_server import WebServer
from src.shutdown import install_signal_handlers
from src.auto_start import AutoStartManager
from src.update_check import MonitorUpdateCheck, release_check_interval
from src.server_update import ServerUpdateMonitor

SETTINGS_FILE_NAME = "settings.yaml"
APP_DIR_ENV = "PALWORLD_MONITOR_APP_DIR"
SETTINGS_ENV = "PALWORLD_MONITOR_SETTINGS"


def resolve_app_dir(cli_app_dir=None):
    """The folder the app owns: its settings, logs, player data, and pid files.

    Defaults to the folder holding the exe in a release and the project root
    when running from source — `src/` is source code, and a user's settings file
    is not, so it sits with the app in both layouts. `--app-dir` and the
    PALWORLD_MONITOR_APP_DIR environment move it for hosts that keep the app
    and its data apart (a LinuxGSM instance folder, a data partition).
    """
    configured = _absolute(cli_app_dir) or _absolute(os.environ.get(APP_DIR_ENV))
    if configured:
        return configured
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def enter_app_dir(app_dir):
    """Create the app folder, move the process into it, and check it is writable.

    The app's own files are written by relative path, so one `chdir` at startup
    is what makes "everything lives in the app folder" true for all of them. A
    folder that exists but is read-only would start with console-only logs and
    silently failed player saves, so it is rejected here instead.
    """
    os.makedirs(app_dir, exist_ok=True)
    os.chdir(app_dir)
    _ensure_writable(app_dir)


def _ensure_writable(app_dir):
    """Raise `OSError` when the app cannot create files in *app_dir*."""
    probe = os.path.join(app_dir, f".write-test-{os.getpid()}")
    try:
        with open(probe, "w", encoding="utf-8"):
            pass
    finally:
        with contextlib.suppress(OSError):
            os.remove(probe)


def _determine_settings_path(explicit_settings, app_dir):
    """Return `(settings_path, note)` for the settings file: `settings.yaml` in the app folder.

    `--settings` and PALWORLD_MONITOR_SETTINGS override it, already resolved by
    `resolve_startup_paths`. A settings file left in `src/` by an older install
    is still read, and *note* then tells the user to move it, so the app never
    silently starts with defaults.
    """
    if explicit_settings:
        return explicit_settings, None

    settings_path = os.path.join(app_dir, SETTINGS_FILE_NAME)
    legacy = os.path.abspath(
        os.path.join(os.path.dirname(__file__), SETTINGS_FILE_NAME)
    )
    missing = not os.path.exists(settings_path)
    if legacy != os.path.abspath(settings_path) and missing and os.path.exists(legacy):
        return legacy, f"Reading {legacy}; move it to {settings_path} and restart."
    return settings_path, None


@dataclass(frozen=True)
class StartupPaths:
    """The paths a run needs before anything else: app folder, logs, settings."""

    app_dir: str
    log_dir: str | None
    settings_path: str | None


def resolve_startup_paths(args):
    """Resolve the path flags while the process is still where the user typed them.

    Relative paths belong to the shell that ran the app, so they are resolved
    once here, before `enter_app_dir` moves the process into the app folder.
    """
    return StartupPaths(
        app_dir=resolve_app_dir(_absolute(args.appDir)),
        log_dir=_absolute(getattr(args, "logging.dir")),
        settings_path=_absolute(args.settings)
        or _absolute(os.environ.get(SETTINGS_ENV)),
    )


def enter_app_folder_and_start_logging(paths):
    """Move into the app folder, start logging there, and return `(app_dir, config)`.

    Logging starts before settings load, so startup and configuration errors
    reach the log file.
    """
    try:
        enter_app_dir(paths.app_dir)
    except OSError as exc:
        print(f"error: cannot use the app folder {paths.app_dir}: {exc}")
        print("point --app-dir at a folder you can write to, then restart.")
        sys.exit(1)

    config = _log_config(None, paths.app_dir, cli_log_dir=paths.log_dir)
    configure_logging(config)
    # The first line anyone looks for when they can't find their files.
    logging.info(f"App folder: {paths.app_dir}")
    return paths.app_dir, config


def main():
    args = parse_args()

    print(
        r"""
 ____   _    _ __        _____  ____  _     ____
|  _ \ / \  | |\ \      / / _ \|  _ \| |   |  _ \
| |_) / _ \ | | \ \ /\ / / | | | |_) | |   | | | |
|  __/ ___ \| |__\ V  V /| |_| |  _ <| |___| |_| |
|_| /_/   \_\_____\_/\_/  \___/|_| \_\_____|____/

 __  __  ___  _   _ ___ _____ ___  ____
|  \/  |/ _ \| \ | |_ _|_   _/ _ \|  _ \
| |\/| | | | |  \| || |  | || | | | |_) |
| |  | | |_| | |\  || |  | || |_| |  _ <
|_|  |_|\___/|_| \_|___| |_| \___/|_| \_\
""",
        flush=True,
    )

    paths = resolve_startup_paths(args)
    # apply_overrides reads the raw flags; give it the resolved log folder so a
    # relative --log-dir means one folder in both logging phases.
    setattr(args, "logging.dir", paths.log_dir)

    app_dir, active_log_config = enter_app_folder_and_start_logging(paths)
    settings_path, settings_note = _determine_settings_path(
        paths.settings_path, app_dir
    )
    if settings_note:
        logging.warning(settings_note)
    logging.getLogger("werkzeug").setLevel(logging.ERROR)

    # First run: no settings file → interactive setup
    if not os.path.exists(settings_path):
        try:
            detected = auto_detect_palserver()
            interactive_setup(
                settings_path,
                detected,
                use_lgsm=bool(getattr(args, "palserver.useLGSM")),
            )
        except EOFError:
            print("error: no terminal available for interactive setup.")
            print(
                f"copy src/settings.yaml.example -> {settings_path} and edit it, then restart."
            )
            sys.exit(1)

    logging.info(f"Loading settings from {settings_path}")
    settings.readSettings(settings_path)

    # Apply CLI flag overrides (after file, before validation)
    apply_overrides(args, settings)

    # Logging settings are part of the config, so switch to them now that the
    # file and CLI overrides are known. Same values, same handlers: nothing to do.
    configured_log_config = _log_config(settings, app_dir, cli_log_dir=paths.log_dir)
    if configured_log_config != active_log_config:
        configure_logging(configured_log_config)

    # Validate settings at startup
    try:
        settings.validate_settings()
    except ValueError as e:
        logging.error(e)
        logging.error("Please fix the settings and try with valid configuration.")
        sys.exit(1)
    print("Settings loaded successfully.")

    # Client selection
    from src.api_clients import RestClient

    client = RestClient(settings)

    bus = EventBus()
    process_manager = create_process_manager(settings)
    palworld_controller = PalWorldController(
        client=client,
        process_manager=process_manager,
        player_manager=PlayerManager(bus=bus, settings=settings),
        banlist_manager=BanlistManager(bus=bus, settings=settings, client=client),
        bus=bus,
        settings=settings,
        telemetry_enabled=settings.web.enabled,
    )

    # Everything slow shares the one lifecycle aux worker, so these are
    # registered before the controller starts rather than each opening a
    # thread of its own. The release check joins them from `run_app()`, once the
    # dashboard it reports to exists.
    if settings.serverUpdate.enabled:
        update_monitor = ServerUpdateMonitor(
            settings, palworld_controller.report_server_update_status
        )
        palworld_controller.set_server_update_monitor(update_monitor)

    # Keep log backups aging out on a quiet server without a dedicated sweep thread.
    palworld_controller.set_housekeeping(
        sweep_log_backups, BACKUP_SWEEP_INTERVAL_SECONDS
    )

    # The lifecycle loop runs on this thread for the app's lifetime; the
    # workers (detection, roster polling, process I/O, aux) stay on theirs.
    palworld_controller.start(inline_lifecycle=True)

    run_app(palworld_controller, process_manager, bus, settings)


def wire_release_check(palworld_controller, settings, web_server=None):
    """Register the monitor release check on the runtime's aux worker.

    The first check runs as that worker starts and the rest every
    `updateCheck.checkInterval`, so the notice adds no thread of its own. A
    dashboard, when there is one, receives the notice; headless, the check only
    logs it. Returns the checker so the close sequence can stop it publishing.
    """
    if not settings.updateCheck.enabled:
        return None
    on_notice = None
    if web_server is not None:
        on_notice = web_server.set_monitor_update
    release_check = MonitorUpdateCheck(settings, on_notice)
    palworld_controller.set_monitor_update_check(
        release_check.run_once, release_check_interval(settings)
    )
    return release_check


def _can_bind_auto_start(process_manager) -> bool:
    """Only bind when a scan confirms that no PalServer owns the game port."""
    try:
        return process_manager.find_process_identity("PalServer") is None
    except Exception as exc:
        logging.warning(
            "Process discovery failed; auto-start remains disarmed: %s", exc
        )
        return False


def run_app(
    palworld_controller: PalWorldController,
    process_manager,
    bus: EventBus,
    settings,
):
    """Keep the process alive for the app's lifetime, then release what was built.

    The dashboard serves on its own thread when it is enabled; with it off, the
    app holds the process open itself, since every worker thread is a daemon.
    Either way the main thread waits here until a stop is asked for: a stop
    signal sets the event, and the dashboard's own thread ending ends the wait.
    A stop signal never raises out of this function — see `src/shutdown.py` for
    why — so the one close sequence below runs from `finally` in normal
    execution context, in the order `main()` has always used. It releases only
    the monitor's own resources. The Palworld server is not among them: it
    outlives the monitor.
    """
    auto_start_manager = None
    if settings.autoStart.enabled:
        auto_start_manager = AutoStartManager(
            palworld_controller, bus=bus, settings=settings
        )
        palworld_controller.set_auto_start_manager(auto_start_manager)
        # The supervisor reports STOPPED until its first scan; never bind the
        # game port while an undiscovered server may already hold it.
        if _can_bind_auto_start(process_manager):
            auto_start_manager.listen_palworld_access()

    web_server = None
    release_check = None
    stop_requested = threading.Event()

    def close_app():
        """Release the app in the order it owns, leaving the game server alone.

        Mark the release check finished first, so a notice that lands while the
        app is closing cannot reach a dashboard that is going away; then stop
        refreshing the dashboard, hand the game port back so a client reaches
        the server directly, and stop the lifecycle workers, which waits for a
        start or a stop already in flight. Stopping PalServer is the server's
        own business: auto-stop does that while the monitor is running, and a
        server left running after the monitor goes is the operator's choice, not
        something a monitor exit decides.
        """
        if release_check is not None:
            release_check.close()
        if web_server is not None:
            web_server.close()
        if auto_start_manager is not None:
            auto_start_manager.close()
        palworld_controller.close()

    # A signal, or the dashboard ending, releases the app — never both, and
    # never twice. The handler only sets `stop_requested`, so a signal arriving
    # before the wait below is entered is honoured by it, not lost.
    close_app_once = install_signal_handlers(stop_requested.set, close_app)

    try:
        if settings.web.enabled:
            print_web_link(settings.web.port)
            dashboard_stopped = threading.Event()

            def on_dashboard_exit():
                if not stop_requested.is_set():
                    dashboard_stopped.set()
                    stop_requested.set()

            def dashboard_serving():
                if not dashboard_stopped.is_set() and web_server.is_serving():
                    return True
                dashboard_stopped.set()
                return False

            web_server = WebServer(palworld_controller, bus=bus, settings=settings)
            # The release check is web state: a notice it finds goes straight to
            # the dashboard, which merges it into the snapshots it serves.
            release_check = wire_release_check(
                palworld_controller, settings, web_server
            )
            _start_web_server(web_server, on_dashboard_exit)
            if not drive_lifecycle(
                palworld_controller, stop_requested, dashboard_serving
            ):
                wait_until_closed(stop_requested, web_server)
            if dashboard_stopped.is_set():
                logging.error("The dashboard stopped serving; stopping the monitor.")
        else:
            release_check = wire_release_check(palworld_controller, settings)
            logging.info("Web server disabled; monitoring headless. Ctrl+C to stop.")
            if not drive_lifecycle(palworld_controller, stop_requested):
                wait_for_shutdown(stop_requested)
    finally:
        close_app_once()


def _start_web_server(web_server, on_exit):
    """Start *web_server*, passing *on_exit* when its ``start`` accepts it."""
    accepts_on_exit = False
    with contextlib.suppress(TypeError, ValueError):
        accepts_on_exit = "on_exit" in inspect.signature(web_server.start).parameters
    if accepts_on_exit:
        web_server.start(on_exit=on_exit)
    else:
        web_server.start()


def drive_lifecycle(palworld_controller, stop_requested, poll_callback=None):
    """Run the supervisor on this thread when the controller was started inline.

    Returns False for a controller that keeps its own lifecycle thread (or a
    stand-in without the method), so `run_app()` falls back to parking.
    """
    runner = getattr(palworld_controller, "run_lifecycle_until", None)
    if runner is None:
        return False
    return runner(stop_requested, poll_callback) is True


def wait_until_closed(stop_requested: threading.Event, web_server):
    """Park until a stop is asked for or the dashboard stops serving."""
    while not stop_requested.wait(0.5):
        if not web_server.is_serving():
            logging.error("The dashboard stopped serving; stopping the monitor.")
            return


def wait_for_shutdown(stop_requested: threading.Event):
    """Hold the process open with the web UI disabled.

    The lifecycle, detection and auto-start threads are daemons, so returning
    from `main()` would end the monitor and with it auto-start/auto-stop.
    Ctrl+C, and `systemctl stop`, end it through the app's close sequence.
    """
    while not stop_requested.wait(0.5):
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logging.exception("Error from src.main routine")
        sys.exit(1)
