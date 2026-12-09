"""CLI argument parsing and application to settings."""

import argparse
import logging

from src.settings import DOCUMENTED_SETTINGS

# Each flag's `dest` is the settings path it writes, spelled exactly as the file
# writes it (`--auto-stop-delay` → `autoStop.stopDelay`), so a flag and a
# settings file can never mean two names for one setting. `_check_flag_paths`
# refuses a flag whose path the schema does not define.
_sensitives = {"web.password", "palserver.adminPassword", "security.sessionSecretKey"}

# Where the app finds its files, not settings values, so never applied.
_PATH_FLAGS = frozenset({"settings", "appDir"})


def build_parser():
    """Return an ArgumentParser for palworld-monitor CLI flags."""
    parser = argparse.ArgumentParser(
        description="Palworld dedicated server monitor with auto start/stop and web admin."
    )
    parser.add_argument("--settings", metavar="PATH", help="Path to settings.yaml")
    parser.add_argument(
        "--app-dir",
        dest="appDir",
        metavar="PATH",
        help="Folder the app keeps its files in: settings.yaml, logs, player data "
        "(default: the folder holding the exe, the project root from source)",
    )

    # Palworld server
    parser.add_argument(
        "--exe-path",
        dest="palserver.exePath",
        metavar="PATH",
        help="Path to PalServer.exe",
    )
    parser.add_argument(
        "--admin-password",
        dest="palserver.adminPassword",
        metavar="PASS",
        help="Palworld REST admin password",
    )
    parser.add_argument(
        "--host",
        dest="palserver.host",
        metavar="HOST",
        help="Palworld server host",
    )
    parser.add_argument(
        "--server-port",
        dest="palserver.port",
        type=int,
        metavar="PORT",
        help="Palworld game server port",
    )
    parser.add_argument(
        "--polling-rate",
        dest="palserver.pollingRate",
        type=int,
        metavar="SEC",
        help="Seconds between status polls",
    )
    parser.add_argument(
        "--use-lgsm",
        dest="palserver.useLGSM",
        action="store_true",
        default=None,
        help="Start/stop through a LinuxGSM script (--exe-path points to the LGSM script) "
        "instead of launching PalServer directly",
    )

    # Web server
    parser.add_argument(
        "--no-web",
        dest="web.enabled",
        action="store_false",
        default=None,
        help="Disable the web admin UI",
    )
    parser.add_argument(
        "--web-port",
        dest="web.port",
        type=int,
        metavar="PORT",
        help="Web admin UI port",
    )
    parser.add_argument(
        "--web-username",
        dest="web.username",
        metavar="USER",
        help="Web admin username",
    )
    parser.add_argument(
        "--web-password",
        dest="web.password",
        metavar="PASS",
        help="Web admin password",
    )

    # Features
    parser.add_argument(
        "--no-auto-start",
        dest="autoStart.enabled",
        action="store_false",
        default=None,
        help="Disable auto-start on UDP probe",
    )
    parser.add_argument(
        "--no-auto-stop",
        dest="autoStop.enabled",
        action="store_false",
        default=None,
        help="Disable auto-stop when server is empty",
    )
    parser.add_argument(
        "--auto-stop-delay",
        dest="autoStop.stopDelay",
        type=int,
        metavar="SEC",
        help="Seconds of an empty server before auto-stop",
    )
    parser.add_argument(
        "--no-update-check",
        dest="updateCheck.enabled",
        action="store_false",
        default=None,
        help="Disable the startup check for a newer release",
    )
    parser.add_argument(
        "--no-server-update",
        dest="serverUpdate.enabled",
        action="store_false",
        default=None,
        help="Disable the PalServer build check and the update controls",
    )

    # Logging
    parser.add_argument(
        "--log-dir",
        dest="logging.dir",
        metavar="PATH",
        help="Folder for log files (default: logs/ inside the app folder)",
    )

    _check_flag_paths(parser)
    return parser


def _check_flag_paths(parser):
    """Refuse a flag whose `dest` is not a settings path the schema defines.

    Flags name settings paths, so a flag written against a name the settings file
    does not use is a bug in this file, and it is caught here at import.
    """
    unknown = [
        action.dest
        for action in parser._actions
        if "." in action.dest and action.dest not in DOCUMENTED_SETTINGS
    ]
    if unknown:
        raise ValueError(f"flags name settings the schema has no field for: {unknown}")


def parse_args(argv=None):
    """Parse CLI arguments.  *argv* overrides sys.argv for testing."""
    return build_parser().parse_args(argv)


def apply_overrides(args, settings):
    """Apply non-None CLI args as settings overrides.

    `settings` and `appDir` are where the app finds its files, not settings
    values, so they are not applied. A flag's `dest` is the settings path it
    writes, so each override lands on the section field the file names, on the
    instance the composition root holds, which every component reads.
    """
    for name, value in vars(args).items():
        if value is None or name in _PATH_FLAGS:
            continue
        section, _, leaf = name.partition(".")
        setattr(getattr(settings, section), leaf, value)
        display = "***" if name in _sensitives else repr(value)
        logging.info(f"CLI override: {name}={display}")
