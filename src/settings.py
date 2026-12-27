# Copyright (c) 2024 Nomomo
# Copyright (c) 2026 Kevin Perez - Modified work
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.

"""The settings file: one definition per setting, and the names the app uses.

Every setting is declared once, in the section it belongs to, with its type, its
default and the range it accepts. The names mirror the file exactly: the file's
`autoStop.stopDelay` is `settings.autoStop.stopDelay` in the code, the row in
README's table, and the `--auto-stop-delay` flag. A setting has one name, at
every level, so a value can never be written where the app does not read it and
the app never reads a name the documentation does not list.

`Settings` holds one typed object per section, so a section always has every
field: a setting the file leaves out is a default declared here, never a
fallback at the place that reads it.
"""

import difflib
import logging
import math
import os
import platform
import re
import secrets
import shutil
from collections.abc import Callable
from dataclasses import dataclass

import yaml

from src import atomic_write

PALWORLD_EXE_ARGUMENTS = (
    "-useperfthreads -NoAsyncLoadingThread -UseMultithreadForDS "
    "-NumberOfWorkerThreadsServer=16 -restapi"
)

# Smallest log file that makes sense: below this the file rotates on almost
# every line and the backups churn instead of holding history.
MIN_LOG_SIZE_BYTES = 1024
# Upper bounds, so a typo (an extra zero) cannot make a rollover walk millions
# of names, or keep backups for decades.
MAX_LOG_BACKUP_COUNT = 1000
MAX_LOG_RETENTION_DAYS = 3650

# The auto-stop delay a first-run setup writes, and the number README.md
# documents for `autoStop.stopDelay`. An install that never writes the key must
# get the delay the documentation promises: see
# `test/test_settings.py::test_documented_auto_stop_delay_is_the_code_default`.
DEFAULT_AUTO_STOP_DELAY = 600


_SIZE_UNITS = {
    "": 1,
    "B": 1,
    "K": 1024,
    "KB": 1024,
    "M": 1024**2,
    "MB": 1024**2,
    "G": 1024**3,
    "GB": 1024**3,
}
_SIZE_PATTERN = re.compile(r"([0-9]+(?:\.[0-9]+)?)(B|KB|K|MB|M|GB|G)?")


def parse_size(value):
    """Return a size setting in bytes: plain bytes, or "5 MB" / "500KB" / "1.5 GB".

    Sizes are written the way people think about disk space, and a bare number
    keeps working, so no unit is ever guessed from context.

    Raises:
        ValueError: If the value is not a size.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # A number is already bytes, but `.inf`, 1.9 and -1 are not sizes;
        # saying so here keeps validation from failing with an OverflowError.
        if not math.isfinite(value) or value != int(value) or value < 0:
            raise ValueError(f"not a size: {value!r}")
        return int(value)

    text = str(value).strip().upper().replace("_", "").replace(" ", "")
    match = _SIZE_PATTERN.fullmatch(text)
    if not match:
        raise ValueError(f"not a size: {value!r}")
    number, unit = match.groups()
    size = float(number) * _SIZE_UNITS[unit or ""]
    if not size.is_integer():
        raise ValueError(f"not a whole number of bytes: {value!r}")
    return int(size)


def _check_size(value, path):
    """An error for a value the size settings do not accept, else None."""
    try:
        size = parse_size(value)
    except (TypeError, ValueError, OverflowError) as exc:
        return f'{path} {exc} (write it as bytes, or a size like "5 MB")'
    if size < MIN_LOG_SIZE_BYTES:
        return f"{path} must be at least {MIN_LOG_SIZE_BYTES} bytes (got {value})"
    return None


def _check_log_dir(value, path):
    """An error for a log folder that cannot be used, else None.

    Leaving it unset means a `logs` folder in the app folder, which is what a
    normal install wants, so `None` is a valid value here.
    """
    if not isinstance(value, str):
        return f"{path} must be a path (got {value!r})"
    if not value.strip():
        return (
            f"{path} must be a path, not empty (leave it unset for the logs folder "
            "in the app folder)"
        )
    if os.path.exists(value) and not os.path.isdir(value):
        return f"{path} is not a directory: {value}"
    return None


@dataclass(frozen=True)
class Field:
    """One setting: the leaf name it has in the file, its type, default and range.

    *name* is both the key written under the section and the attribute the app
    reads, so the two cannot drift apart. *value_type* is the type the value must
    have (None when only *check* judges it, as a size does); *check* takes the
    value and the setting's path and returns an error message, or None.
    """

    name: str
    value_type: type | None = None
    default: object = None
    minimum: int | None = None
    maximum: int | None = None
    required: bool = False
    check: Callable | None = None

    def coerce(self, value):
        """Return *value* in this field's type, or raise ValueError saying what it is not.

        A number written as text ("port: \\"8211\\"") is what a hand-edited file
        produces, so it is taken for the number it spells; anything that does not
        spell its type is refused here and reported by name.
        """
        if self.value_type is None:
            return value
        if self.value_type is bool:
            if isinstance(value, bool):
                return value
            raise ValueError(f"must be true or false (got {value!r})")
        if self.value_type is int:
            if isinstance(value, bool):
                raise ValueError(f"must be a whole number (got {value!r})")
            if isinstance(value, int):
                return value
            if isinstance(value, float) and value.is_integer():
                return int(value)
            if isinstance(value, str):
                try:
                    return int(value.strip())
                except ValueError:
                    pass
            raise ValueError(f"is not a whole number: {value!r}")
        if self.value_type is str:
            if isinstance(value, str):
                return value
            raise ValueError(f"must be text (got {value!r})")
        raise ValueError(f"is not a value this app can use: {value!r}")


class Section:
    """The settings of one section, with the defaults its fields declare.

    A section object always holds every one of its fields, so reading a setting
    is a plain attribute read; a value the file supplied is stored as written and
    normalized by `validate`, which is also what reports it.
    """

    PATH = ""
    FIELDS: tuple[Field, ...] = ()
    FIELDS_BY_NAME: dict[str, Field] = {}

    def __init__(self):
        for field in self.FIELDS:
            setattr(self, field.name, field.default)

    @classmethod
    def field(cls, name):
        """The field named *name*, or None when this section has no such setting."""
        return cls.FIELDS_BY_NAME.get(name)

    def values(self) -> dict:
        """This section's settings, keyed as the file writes them."""
        return {field.name: getattr(self, field.name) for field in self.FIELDS}

    def validate(self, errors):
        """Append a line per setting of this section that cannot be used.

        Out-of-range and malformed values are reported, not dropped: the app
        starts with what the operator wrote, and the log says which line is wrong.
        A value that spells its type in text is normalized in place.
        """
        for field in self.FIELDS:
            path = f"{self.PATH}.{field.name}"
            value = getattr(self, field.name)
            if field.required and not value:
                errors.append(f"{path} is required")
                continue
            if value is None:
                continue  # unset: the default declared here stands
            try:
                value = field.coerce(value)
            except ValueError as exc:
                errors.append(f"{path} {exc}")
                continue
            setattr(self, field.name, value)
            message = self._check_range(field, value, path)
            if message:
                errors.append(message)
            elif field.check:
                message = field.check(value, path)
                if message:
                    errors.append(message)
        self._validate(errors)

    @staticmethod
    def _check_range(field, value, path):
        """An error for a number outside its allowed range, else None."""
        if field.minimum is not None and field.maximum is not None:
            if not field.minimum <= value <= field.maximum:
                return (
                    f"{path} must be between {field.minimum} and {field.maximum} "
                    f"(got {value})"
                )
        elif field.minimum is not None and value < field.minimum:
            return f"{path} must be at least {field.minimum} (got {value})"
        elif field.maximum is not None and value > field.maximum:
            return f"{path} must be at most {field.maximum} (got {value})"
        return None

    def _validate(self, errors):
        """Any rule this section's fields cannot express on their own."""


class PalServerSettings(Section):
    """The Palworld server: its path, its addresses, and how the app polls it."""

    PATH = "palserver"
    FIELDS = (
        Field("exePath", str, required=True),
        Field("host", str, default="localhost"),
        Field("port", int, default=8211, minimum=1, maximum=65535),
        Field("restPort", int, default=8212, minimum=1, maximum=65535),
        Field("adminPassword", str, required=True),
        Field("useLGSM", bool, default=False),
        Field("pollingRate", int, default=5, minimum=1, maximum=3600),
        Field("exeArguments", str, default=PALWORLD_EXE_ARGUMENTS),
    )

    def _validate(self, errors):
        """The server program the app launches must be a file that is there."""
        if self.useLGSM and platform.system().lower() != "linux":
            # The LGSM backend talks to the instance script through LinuxGSM's
            # own module and console. Spawning the script directly as a Linux
            # native process looks like a launch and commits a short-lived
            # script as the server, so the setting is refused instead.
            errors.append(
                "palserver.useLGSM is Linux only (this host is "
                f"{platform.system()}); manage the server natively instead"
            )

        exe_path = self.exePath
        if not isinstance(exe_path, str) or not exe_path:
            # A value that is not text at all is reported by its field check; the
            # path has nothing to look up here, and a lookup would only add a
            # crash on top of the message the operator already has.
            return
        what = "LGSM script" if self.useLGSM else "Palworld server executable"
        resolved = shutil.which(exe_path) or exe_path
        if not os.path.exists(resolved):
            errors.append(f"{what} does not exist at: {exe_path}")
        elif not os.path.isfile(resolved):
            errors.append(f"{what} path is not a file: {exe_path}")


class WebSettings(Section):
    """The dashboard: on or off, its port, its one account, and what it may control."""

    PATH = "web"
    FIELDS = (
        Field("enabled", bool, default=True),
        Field("port", int, default=8213, minimum=1, maximum=65535),
        Field("username", str, default="admin"),
        Field("password", str),
        Field("controlServer", bool, default=True),
        Field("showServerIP", bool, default=False),
    )

    def _validate(self, errors):
        """The dashboard's login is only reached when it serves."""
        if self.enabled and not self.password:
            errors.append("web.password is required when web.enabled is enabled")


class AutoStartSettings(Section):
    """Start the server when a player tries to connect to a server that is down."""

    PATH = "autoStart"
    FIELDS = (Field("enabled", bool, default=True),)


class AutoStopSettings(Section):
    """Stop the server when it is empty, after the delay it is given."""

    PATH = "autoStop"
    FIELDS = (
        Field("enabled", bool, default=True),
        Field("stopDelay", int, default=DEFAULT_AUTO_STOP_DELAY, minimum=0),
    )


class PlayerTrackingSettings(Section):
    """Track who is online, and keep the ban list in step with the server."""

    PATH = "playerTracking"
    FIELDS = (Field("enabled", bool, default=True),)


class UpdateCheckSettings(Section):
    """Check at startup and daily for a newer release of the monitor."""

    PATH = "updateCheck"
    FIELDS = (
        Field("enabled", bool, default=True),
        # Seconds between release checks on the background worker. A monitor
        # runs for weeks, so a startup-only check would almost never show the
        # notice; the floor keeps a mistyped value from polling GitHub.
        Field("checkInterval", int, default=86400, minimum=60),
    )


class ServerUpdateSettings(Section):
    """Watch for PalServer build upgrades and apply them from the dashboard."""

    PATH = "serverUpdate"
    FIELDS = (
        Field("enabled", bool, default=True),
        # Seconds between build checks on the background timer.
        Field("checkInterval", int, default=21600, minimum=60, maximum=604800),
        # Apply a detected update on the next stop instead of waiting for the
        # Update server button — off by default: manual is the default
        # behaviour, and the setting turns the automatic trigger on. An
        # update applied on a stop leaves the server down: auto-start brings
        # it back on the next connection.
        Field("autoUpdateOnStop", bool, default=False),
        # The steamcmd binary, resolved like `palserver.exePath`: empty means
        # no fallback and no apply, a set path must exist.
        Field("steamcmdPath", str, default=""),
        # Overrides the install folder `+force_install_dir` names: empty
        # (or absent) derives it from `palserver.exePath`, a set value is used
        # verbatim and must be an existing directory.
        Field("installDir", str, default=""),
    )

    def _validate(self, errors):
        """A configured steamcmd binary must be a file, a configured install
        folder a directory that is there — both resolved like exePath, so a
        bad path fails at startup instead of mid-download."""
        steamcmd_path = self.steamcmdPath
        if isinstance(steamcmd_path, str) and steamcmd_path.strip():
            resolved = shutil.which(steamcmd_path) or steamcmd_path
            if not os.path.exists(resolved):
                errors.append(f"steamcmd does not exist at: {steamcmd_path}")
            elif not os.path.isfile(resolved):
                errors.append(f"steamcmd path is not a file: {steamcmd_path}")

        # An automatic update has no other way to run steamcmd, so the
        # combination would only queue a download that must fail.
        if (
            self.enabled
            and self.autoUpdateOnStop
            and not (isinstance(steamcmd_path, str) and steamcmd_path.strip())
        ):
            errors.append(
                "serverUpdate.autoUpdateOnStop requires serverUpdate.steamcmdPath"
            )

        install_dir = self.installDir
        if isinstance(install_dir, str) and install_dir.strip():
            resolved = shutil.which(install_dir) or install_dir
            if not os.path.exists(resolved):
                errors.append(f"installDir does not exist at: {install_dir}")
            elif not os.path.isdir(resolved):
                errors.append(f"installDir is not a directory: {install_dir}")


class SecuritySettings(Section):
    """The dashboard's session and login limits."""

    PATH = "security"
    FIELDS = (
        Field("sessionSecretKey", str),
        Field("sessionTimeout", int, default=3600, minimum=1),
        Field("maxLoginAttempts", int, default=5, minimum=1),
        Field("lockoutDuration", int, default=300, minimum=1),
        Field("rateLimitEnabled", bool, default=True),
        Field("rateLimitRequests", int, default=100, minimum=1),
        Field("rateLimitWindow", int, default=60, minimum=1),
    )


class LoggingSettings(Section):
    """Mirroring the console to a file, and the caps that keep that file bounded.

    The defaults cover a normal install, so a host that wants the app's own
    defaults writes nothing here; the caps are what keep an unattended run's log
    folder in the low tens of MB.
    """

    PATH = "logging"
    FIELDS = (
        # `None` means a "logs" folder in the app folder (next to the exe in a
        # release, the project root from source).
        Field("dir", str, check=_check_log_dir),
        Field("maxSize", default="5 MB", check=_check_size),
        Field("backupCount", int, default=10, minimum=0, maximum=MAX_LOG_BACKUP_COUNT),
        Field("rotate", bool, default=True),
        Field("compress", bool, default=True),
        # 0 keeps every rotated backup the count cap allows.
        Field(
            "retentionDays",
            int,
            default=30,
            minimum=0,
            maximum=MAX_LOG_RETENTION_DAYS,
        ),
    )


SECTION_CLASSES = (
    PalServerSettings,
    WebSettings,
    AutoStartSettings,
    AutoStopSettings,
    PlayerTrackingSettings,
    UpdateCheckSettings,
    ServerUpdateSettings,
    SecuritySettings,
    LoggingSettings,
)

# Every section by the name it has in the file. The loader accepts these and
# nothing else at the top level.
SECTIONS: dict[str, type[Section]] = {cls.PATH: cls for cls in SECTION_CLASSES}

for _cls in SECTION_CLASSES:
    _cls.FIELDS_BY_NAME = {field.name: field for field in _cls.FIELDS}


# Where a value must be written, for every setting the app reads: the path in the
# file, which is the attribute in the code, the README table and the CLI flag.
def _documented_paths() -> dict[str, Field]:
    paths = {}
    for cls in SECTION_CLASSES:
        for field in cls.FIELDS:
            paths[f"{cls.PATH}.{field.name}"] = field
    return paths


DOCUMENTED_SETTINGS = _documented_paths()


def _check_setting_names_are_not_section_names():
    """Refuse, at import, a setting whose name is a section's name.

    A top-level name means a section, so a setting that shares one (`logging.dir`
    and a top-level `dir`, an `autoStop` field named `web`) would make a file
    ambiguous: the same word would mean a section in one place and a setting in
    another. A name that is not a legal attribute is the same kind of accident.
    """
    section_names = set(SECTIONS)
    for cls in SECTION_CLASSES:
        for field in cls.FIELDS:
            if not field.name.isidentifier():
                raise ValueError(f"{cls.PATH}.{field.name}: not a usable name")
            if field.name in section_names:
                raise ValueError(
                    f"{cls.PATH}.{field.name}: a setting cannot be named after a section"
                )


_check_setting_names_are_not_section_names()


# Key paths an older settings.yaml writes for settings that are in their own
# section now, mapped to where the setting lives today. Reading one of them is a
# one-time upgrade: `_upgrade_legacy_layout` moves the value and rewrites the
# file in the current layout, so the next load sees a current file.
LEGACY_KEY_PATHS = {
    "features.playerTracking": "playerTracking.enabled",
    "features.autoStart": "autoStart.enabled",
    "features.autoStop": "autoStop.enabled",
    "features.updateCheck": "updateCheck.enabled",
}


def _split_path(path):
    """The section and leaf of a key path: `"autoStop.stopDelay"` → the two parts."""
    section, _, leaf = path.partition(".")
    return section, leaf


def _folded(name):
    """A key name with what a user varies by accident removed: case, `_`, `-`, spaces."""
    return re.sub(r"[-_\s]", "", str(name)).lower()


def _index_accepted_keys():
    """Point at every accepted key by the names a user might write for it.

    A documented path is indexed by itself, and every leaf name is indexed
    separately: a setting written under the wrong section (`stopDelay` under
    `palserver:`) is found by its own name.
    """
    by_name = {}
    by_leaf = {}
    for documented in DOCUMENTED_SETTINGS:
        by_name[_folded(documented)] = documented
        leaf = _folded(documented.split(".")[-1])
        by_leaf.setdefault(leaf, set()).add(documented)
    for legacy, current in LEGACY_KEY_PATHS.items():
        by_name[_folded(legacy)] = current
        by_leaf.setdefault(_folded(_split_path(legacy)[1]), set()).add(current)
    return by_name, by_leaf


_ACCEPTED_KEYS_BY_NAME, _ACCEPTED_KEYS_BY_LEAF = _index_accepted_keys()
_ACCEPTED_LEAF_NAMES = list(_ACCEPTED_KEYS_BY_LEAF)


def _accepted_key_for_leaf(leaf):
    """The one accepted key whose own name is *leaf*, or None when several sections use it."""
    matches = _ACCEPTED_KEYS_BY_LEAF.get(leaf, ())
    return next(iter(matches)) if len(matches) == 1 else None


def _suggest_key(path):
    """The accepted key *path* is a misspelling of, or None when none resembles it.

    Ordered from a certain answer to a near miss: the same key with only its case
    or separators varied, then a key accepted in exactly one place, then a name
    close to it. Names only are compared, and only the key's own name for the
    near miss — sharing a section is not a hint that a key belongs there.
    """
    folded = _folded(path)
    if folded in _ACCEPTED_KEYS_BY_NAME:
        return _ACCEPTED_KEYS_BY_NAME[folded]
    leaf = folded.rsplit(".", 1)[-1]
    suggestion = _accepted_key_for_leaf(leaf)
    if suggestion:
        return suggestion
    near = difflib.get_close_matches(leaf, _ACCEPTED_LEAF_NAMES, n=1, cutoff=0.8)
    return _accepted_key_for_leaf(near[0]) if near else None


@dataclass(frozen=True)
class IgnoredSettingKey:
    """A key in a settings file whose value the loader dropped.

    *path* is the key exactly as it was written, sections joined by dots.
    *suggestion* is the accepted key it looks like, or None when the accepted
    keys offer no obvious rename for it.
    """

    path: str
    suggestion: str | None = None


def _ignored_keys_below(path, value):
    """The leaves under *path*, one report each: everything the loader drops there.

    An unknown section is reported by the leaf the user meant (`server.exePath`
    for `palserver.exePath`), so the line names a key they can move.
    """
    if not isinstance(value, dict) or not value:
        return [IgnoredSettingKey(path)]
    leaves = []
    for key, nested in value.items():
        leaves.extend(_ignored_keys_below(f"{path}.{key}", nested))
    return leaves


def _read_settings_file(data):
    """Apply what the schema accepts, and report what it drops: one walk, one decision.

    Returns the values to apply, keyed by their documented path, and the report of
    every key in the file whose value is not applied. A key is applied when its
    section is known, its leaf is a field of that section, and its value is a
    plain value and not a nested mapping; every other key in the file is reported.
    Because both come out of the same walk, what is applied and what is reported
    cannot disagree: a valid setting is never reported, and a reported key is
    never fatal.
    """
    applied = {}
    ignored = []
    for key, value in data.items():
        cls = SECTIONS.get(key)
        if cls is None:
            ignored.extend(_ignored_keys_below(key, value))
            continue
        if not isinstance(value, dict):
            # `logging: true` — a section holds settings, not a value.
            ignored.append(IgnoredSettingKey(key))
            continue
        for leaf, leaf_value in value.items():
            if cls.field(leaf) is None or isinstance(leaf_value, dict):
                ignored.extend(_ignored_keys_below(f"{key}.{leaf}", leaf_value))
                continue
            applied[f"{cls.PATH}.{leaf}"] = leaf_value
    return applied, [
        IgnoredSettingKey(item.path, _suggest_key(item.path)) for item in ignored
    ]


# Every line `_report_ignored_keys` writes starts with this, so a user searching
# the log for what they got wrong finds all of it under one phrase.
IGNORED_KEY_MESSAGE_PREFIX = "Ignoring settings key"


def _report_ignored_keys(ignored):
    """Say, one line per key, what the loader dropped from a settings file.

    Names only, never values: a settings file is where the admin password and the
    web password live, and these lines go to the console and the log file.
    """
    for item in ignored:
        message = f"{IGNORED_KEY_MESSAGE_PREFIX} '{item.path}': its value is not used."
        if item.suggestion:
            message += f" Did you mean '{item.suggestion}'?"
        logging.warning(message)


def _report_moved_keys(moved):
    """Say, one line per key, where an older file's setting lives now."""
    for legacy, current in moved:
        logging.warning(f"moved: {legacy} -> {current}")


class Settings:
    """Application settings, one object per section, named as the file names them."""

    def __init__(self):
        for cls in SECTION_CLASSES:
            setattr(self, cls.PATH, cls())

    def _ensure_session_secret_key(self, settings_file_path):
        """Load the dashboard's signing key, or make one and keep it next to the file."""
        key_file = os.path.join(
            os.path.dirname(settings_file_path), "session_secret.key"
        )
        try:
            if os.path.exists(key_file):
                with open(key_file, "r") as f:
                    saved = f.read().strip()
                if saved and len(saved) == 64:
                    self.security.sessionSecretKey = saved
                    return
        except OSError:
            pass

        if self.security.sessionSecretKey:
            return

        self.security.sessionSecretKey = secrets.token_hex(32)
        try:
            atomic_write.replace_text(key_file, [self.security.sessionSecretKey])
            logging.info(
                "Auto-generated security.sessionSecretKey and saved to session_secret.key"
            )
        except OSError:
            pass

    def _upgrade_legacy_layout(self, data, file_path):
        """Move an older file's settings to the sections they live in now, in place.

        Returns the data to load. A file written with `features:` settings gets
        each value moved to its section, the file is rewritten once in the current
        layout, and every move is logged (`moved: features.autoStop ->
        autoStop.enabled`), so the operator sees the line their setting is on
        now. A value already written in the current layout wins and the legacy one
        is dropped with a `superseded:` line. A file with nothing to move is
        never rewritten, and no legacy mapping is applied to it.
        """
        moved = []
        superseded = []
        changed = False
        for legacy, current in LEGACY_KEY_PATHS.items():
            legacy_section, legacy_leaf = _split_path(legacy)
            container = data.get(legacy_section)
            if not isinstance(container, dict) or legacy_leaf not in container:
                continue
            value = container[legacy_leaf]
            del container[legacy_leaf]
            if not container:
                del data[legacy_section]
            target_section, target_leaf = _split_path(current)
            if not isinstance(data.get(target_section), dict):
                data[target_section] = {}
            if target_leaf in data[target_section]:
                superseded.append((legacy, current))
            else:
                data[target_section][target_leaf] = value
                moved.append((legacy, current))
            changed = True

        if not changed:
            return data

        _report_moved_keys(moved)
        for legacy, current in superseded:
            logging.warning(f"superseded: {legacy} (the value at {current} is used)")
        try:
            content = yaml.safe_dump(data, sort_keys=False, default_flow_style=False)
            atomic_write.replace_text(file_path, [content])
        except OSError as exc:
            logging.warning(
                f"Could not rewrite {file_path} in the current format: {exc}"
            )
        return data

    def readSettings(self, file_path):
        try:
            with open(file_path, "r") as file:
                file_data = yaml.safe_load(file)
                if file_data is None:
                    file_data = {}

            # Close the input before replacing it; Windows cannot rename over
            # a file that is still open in another handle.
            file_data = self._upgrade_legacy_layout(file_data, file_path)
            applied, ignored = _read_settings_file(file_data)

            for path, value in applied.items():
                section, leaf = _split_path(path)
                setattr(getattr(self, section), leaf, value)
            _report_ignored_keys(ignored)
        except FileNotFoundError:
            logging.warning(f"Settings file not found: {file_path}")
        except yaml.YAMLError as e:
            logging.warning(f"Error: Invalid YAML format in {file_path}: {e}")
        except Exception:
            logging.exception("Error from readSettings")

        self._ensure_session_secret_key(file_path)

    def validate_settings(self):
        """Validate that mandatory settings are set and the server program is there.

        Every section reports its own fields, so the message names the path the
        value was written at — the same path README lists and the file writes.

        Raises:
            ValueError: If mandatory settings are missing or the server program is
                not a file.
        """
        errors = []
        for cls in SECTION_CLASSES:
            getattr(self, cls.PATH).validate(errors)

        if errors:
            error_message = "Settings validation failed:\n" + "\n".join(
                f"  - {error}" for error in errors
            )
            raise ValueError(error_message)


settings = Settings()
