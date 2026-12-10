"""
Tests for the settings schema, the loader, and the names they publish.

The schema in `src/settings.py` is the one place a setting is declared, so these
tests check that the names it publishes are the names the rest of the project
uses: the attributes the app reads, the keys the settings file writes, the rows
of README's table, and the CLI flags.
"""

import copy
import logging
import os
import re
import shutil
import sys
import tempfile
from contextlib import contextmanager

import pytest
import yaml

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import src.settings as settings_module
from src.cli import build_parser
from src.settings import (
    DEFAULT_AUTO_STOP_DELAY,
    DOCUMENTED_SETTINGS,
    Field,
    IGNORED_KEY_MESSAGE_PREFIX,
    LEGACY_KEY_PATHS,
    LoggingSettings,
    MAX_LOG_BACKUP_COUNT,
    MAX_LOG_RETENTION_DAYS,
    MIN_LOG_SIZE_BYTES,
    SECTIONS,
    Settings,
    parse_size,
)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
EXAMPLE_SETTINGS_PATH = os.path.join(ROOT, "src", "settings.yaml.example")
README_PATH = os.path.join(ROOT, "README.md")

# The keys validation demands, so a test file reaches the point where the loader
# reads and reports keys instead of stopping at a missing required one.
REQUIRED_SETTINGS = {
    "palserver": {"exePath": "/path/to/PalServer.exe", "adminPassword": "admin123"},
    "web": {"password": "webpass123"},
}


@contextmanager
def temp_server_exe():
    """A real file to point `palserver.exePath` at."""
    with tempfile.NamedTemporaryFile(delete=False) as server_exe:
        path = server_exe.name
    try:
        yield path
    finally:
        os.unlink(path)


def write_settings_yaml(folder, data):
    """Write *data* as settings.yaml in *folder* and return its path."""
    path = os.path.join(str(folder), "settings.yaml")
    with open(path, "w", encoding="utf-8") as handle:
        yaml.safe_dump(data, handle, sort_keys=False)
    return path


def settings_with(section, key, value):
    """The required settings, plus one more key under *section*."""
    data = copy.deepcopy(REQUIRED_SETTINGS)
    data[section] = {**(data.get(section) or {}), key: value}
    return data


def load(settings, path, caplog):
    """Read *path* into *settings*; return every log line the read produced."""
    with caplog.at_level(logging.WARNING):
        settings.readSettings(path)
    return [record.getMessage() for record in caplog.records]


def read_file_as_settings(path, caplog):
    """Load *path* into a fresh settings instance; return it and every log line."""
    settings = Settings()
    return settings, load(settings, path, caplog)


def read_and_report(data, tmp_path, caplog):
    """Read *data* as a settings file, and return the ignored-key lines it produced."""
    path = write_settings_yaml(tmp_path, data)
    _settings, messages = read_file_as_settings(path, caplog)
    return _settings, [
        message
        for message in messages
        if message.startswith(IGNORED_KEY_MESSAGE_PREFIX)
    ]


def lines_naming(lines, key_path):
    """The reported lines that name *key_path* exactly."""
    quoted = f"'{key_path}'"
    return [line for line in lines if quoted in line]


def reported_paths(lines):
    """The key paths the ignored-key lines name, in the order they were reported."""
    return [
        match.group(1)
        for line in lines
        for match in [re.search(r"'([^']+)'", line)]
        if match
    ]


def value_at(settings, path):
    """The value a settings instance holds at *path*, the file's own spelling of it."""
    section, leaf = path.split(".", 1)
    return getattr(getattr(settings, section), leaf)


def parse_example():
    """The shipped example file, as the loader would see it."""
    with open(EXAMPLE_SETTINGS_PATH, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


# One unusable value per rule the schema states: below a range, above a range,
# the wrong type, and the two settings judged by a rule rather than a type.
def _bad_value_cases():
    cases = []
    for path, field in sorted(DOCUMENTED_SETTINGS.items()):
        if field.value_type is int:
            if field.minimum is not None:
                cases.append((path, field.minimum - 1))
            if field.maximum is not None:
                cases.append((path, field.maximum + 1))
            cases.append((path, "not a number"))
        elif field.value_type is bool:
            cases.append((path, "yes"))
        elif field.value_type is str:
            cases.append((path, 42))
    cases.append(("logging.maxSize", "five megabytes"))
    cases.append(("logging.maxSize", 12))
    cases.append(("logging.dir", "   "))
    return cases


_BAD_VALUE_CASES = _bad_value_cases()


class TestSectionSchema:
    """The shape of the schema: one definition per setting, in its own section."""

    def test_every_section_the_file_may_name_has_its_own_class(self):
        """Sections are exactly the ones the file is written with, no umbrella."""
        assert set(SECTIONS) == {
            "palserver",
            "web",
            "autoStart",
            "autoStop",
            "playerTracking",
            "updateCheck",
            "serverUpdate",
            "security",
            "logging",
        }
        assert "features" not in SECTIONS

    def test_every_setting_is_reachable_at_the_path_its_field_declares(self):
        """`autoStop.stopDelay` in the file is `settings.autoStop.stopDelay` in code."""
        settings = Settings()
        for path, field in DOCUMENTED_SETTINGS.items():
            section, leaf = path.split(".", 1)
            assert getattr(getattr(settings, section), leaf) == field.default
            assert path == f"{type(getattr(settings, section)).PATH}.{leaf}"

    def test_a_setting_named_after_a_section_is_refused_at_import(self, monkeypatch):
        """`logging: true` means a section, so no setting may be called `logging`."""
        broken = type(
            "BrokenLogging",
            (LoggingSettings,),
            {
                "PATH": "loggingExtras",
                "FIELDS": LoggingSettings.FIELDS
                + (Field("logging", bool, default=True),),
            },
        )
        monkeypatch.setattr(
            settings_module,
            "SECTION_CLASSES",
            settings_module.SECTION_CLASSES + (broken,),
        )
        with pytest.raises(
            ValueError, match="a setting cannot be named after a section"
        ):
            settings_module._check_setting_names_are_not_section_names()

    def test_a_setting_whose_name_is_not_a_name_is_refused_at_import(self, monkeypatch):
        """A leaf must be a name the app can read as an attribute."""
        broken = type(
            "BrokenAutoStop",
            (settings_module.AutoStopSettings,),
            {
                "PATH": "autoStopExtras",
                "FIELDS": settings_module.AutoStopSettings.FIELDS
                + (Field("stop delay", int, default=1),),
            },
        )
        monkeypatch.setattr(
            settings_module,
            "SECTION_CLASSES",
            settings_module.SECTION_CLASSES + (broken,),
        )
        with pytest.raises(ValueError, match="not a usable name"):
            settings_module._check_setting_names_are_not_section_names()

    def test_the_check_runs_on_the_shipped_schema_without_complaining(self):
        """The invariant the app enforces holds for the schema it ships with."""
        settings_module._check_setting_names_are_not_section_names()

    def test_a_leaf_name_is_reused_only_where_two_sections_truly_mean_the_same(self):
        """Within a section a name means one setting; the repeats are the shared ones.

        `enabled` is the same question asked of every feature section, a port is
        a port in each service, and `checkInterval` is seconds between the two
        background checks. Nothing else repeats, so a bare leaf name in a report
        can always point at the section the value belongs in.
        """
        leaves = {}
        for path in DOCUMENTED_SETTINGS:
            section, leaf = path.split(".", 1)
            leaves.setdefault(leaf, set()).add(section)
        reused = {
            leaf: sections for leaf, sections in leaves.items() if len(sections) > 1
        }
        assert reused == {
            "enabled": {
                "web",
                "autoStart",
                "autoStop",
                "playerTracking",
                "updateCheck",
                "serverUpdate",
            },
            "port": {"palserver", "web"},
            "checkInterval": {"updateCheck", "serverUpdate"},
        }

    def test_a_section_is_a_plain_object_holding_every_setting_it_declares(self):
        """Reading a setting is an attribute read: no lookup, no `.get`, no default call."""
        section = Settings().autoStop
        assert section.values() == {
            "enabled": True,
            "stopDelay": DEFAULT_AUTO_STOP_DELAY,
        }
        assert not hasattr(section, "not_a_setting")


class TestDefaults:
    """What an install that writes nothing gets."""

    def test_defaults_enable_the_behaviors_a_first_run_relies_on(self):
        settings = Settings()

        assert settings.palserver.port == 8211
        assert settings.web.enabled is True
        assert settings.autoStart.enabled is True
        assert settings.autoStop.enabled is True
        assert settings.playerTracking.enabled is True
        assert settings.updateCheck.enabled is True
        assert settings.security.maxLoginAttempts == 5
        assert settings.security.rateLimitEnabled is True

    def test_the_log_defaults_are_append_and_rotate_with_bounded_count_and_age(self):
        settings = Settings()

        assert settings.logging.dir is None  # a logs folder next to the app
        assert settings.logging.rotate is True
        assert settings.logging.compress is True
        assert settings.logging.backupCount == 10
        assert settings.logging.retentionDays == 30
        assert parse_size(settings.logging.maxSize) >= 1024 * 1024

    def test_a_section_the_file_leaves_out_keeps_every_default(self, tmp_path, caplog):
        """A missing section is the schema's defaults, never a fallback at a call site."""
        settings, _lines = read_and_report(
            copy.deepcopy(REQUIRED_SETTINGS), tmp_path, caplog
        )

        assert settings.autoStop.stopDelay == DEFAULT_AUTO_STOP_DELAY
        assert settings.autoStop.enabled is True
        assert settings.autoStart.enabled is True
        assert settings.palserver.pollingRate == 5
        assert settings.logging.backupCount == LoggingSettings().backupCount
        assert settings.logging.maxSize == LoggingSettings().maxSize
        assert settings.logging.dir is None

    @pytest.mark.parametrize("path", sorted(DOCUMENTED_SETTINGS))
    def test_every_field_default_is_the_value_the_field_declares(self, path):
        """Nothing restates a default: the schema is the one place one is written."""
        field = DOCUMENTED_SETTINGS[path]
        assert value_at(Settings(), path) == field.default

    def test_every_default_is_a_value_the_field_accepts(self):
        """An install that writes nothing passes validation on every section."""
        for path, field in DOCUMENTED_SETTINGS.items():
            default = field.default
            if default is None:
                continue
            if field.value_type is int:
                assert isinstance(default, int) and not isinstance(default, bool)
                assert field.minimum is None or default >= field.minimum
                assert field.maximum is None or default <= field.maximum
            elif field.value_type is bool:
                assert isinstance(default, bool)
            elif field.value_type is str:
                assert isinstance(default, str)
            if field.check:
                assert field.check(default, path) is None

    def test_the_shipped_default_log_size_is_five_megabytes(self):
        assert parse_size(LoggingSettings().maxSize) == 5 * 1024 * 1024
        assert parse_size(LoggingSettings().maxSize) >= MIN_LOG_SIZE_BYTES


class TestFieldValidation:
    """Every field says what it cannot use, by the path the file writes it at."""

    @pytest.mark.parametrize("path,bad", _BAD_VALUE_CASES)
    def test_a_value_that_cannot_be_used_is_reported_by_its_own_path(self, path, bad):
        section, leaf = path.split(".", 1)
        settings = Settings()
        setattr(getattr(settings, section), leaf, bad)

        errors = []
        getattr(settings, section).validate(errors)

        assert [error for error in errors if error.startswith(f"{path} ")], errors

    def test_the_bounds_the_log_settings_enforce_are_the_ones_the_code_publishes(self):
        settings = Settings()
        settings.logging.backupCount = MAX_LOG_BACKUP_COUNT + 1
        settings.logging.retentionDays = MAX_LOG_RETENTION_DAYS + 1

        errors = []
        settings.logging.validate(errors)

        assert any("logging.backupCount" in error for error in errors)
        assert any("logging.retentionDays" in error for error in errors)

    def test_a_number_written_as_text_is_taken_for_the_number_it_spells(self):
        """A hand-edited `port: "8211"` is a port, and is used as one."""
        with temp_server_exe() as server_exe:
            settings = Settings()
            settings.palserver.exePath = server_exe
            settings.palserver.adminPassword = "admin123"
            settings.palserver.port = "8211"

            errors = []
            settings.palserver.validate(errors)

            assert errors == []
            assert settings.palserver.port == 8211

    def test_the_message_names_every_setting_that_cannot_be_used_at_once(self):
        """One report for every bad line, not the first one only."""
        settings = Settings()
        settings.palserver.port = 70000
        settings.logging.backupCount = -1

        with pytest.raises(ValueError) as excinfo:
            settings.validate_settings()

        assert "palserver.port" in str(excinfo.value)
        assert "logging.backupCount" in str(excinfo.value)


class TestReadingSettingsFiles:
    """Reading a file: what is applied, what is left alone, what is said out loud."""

    def test_read_settings_from_file(self, tmp_path, caplog):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["palserver"].update({"port": 9999, "exePath": "/path/to/server.exe"})
        data["web"] = {"username": "testuser", "password": "webpass123"}
        data["security"] = {
            "sessionSecretKey": "test_secret_key_123456789012345678901234567890"
        }

        settings, _lines = read_and_report(data, tmp_path, caplog)

        assert settings.palserver.port == 9999
        assert settings.web.username == "testuser"

    def test_read_settings_file_not_found(self, tmp_path, caplog):
        settings = Settings()
        settings.palserver.port = 1234  # a value a file would have to change

        messages = load(
            settings, os.path.join(str(tmp_path), "nonexistent.yaml"), caplog
        )

        assert any("not found" in message for message in messages)
        assert settings.palserver.port == 1234

    def test_read_settings_invalid_yaml(self, tmp_path, caplog):
        settings = Settings()
        settings.palserver.port = 1234

        broken = os.path.join(str(tmp_path), "settings.yaml")
        with open(broken, "w", encoding="utf-8") as handle:
            handle.write("invalid: yaml: content: [")

        messages = load(settings, broken, caplog)

        assert any("Invalid YAML" in message for message in messages)
        assert settings.palserver.port == 1234

    def test_read_settings_partial_update(self, tmp_path, caplog):
        """A file only changes the keys it writes."""
        settings, _lines = read_and_report(
            copy.deepcopy(REQUIRED_SETTINGS), tmp_path, caplog
        )

        assert settings.palserver.port == 8211
        assert settings.web.port == 8213

    def test_the_shipped_example_is_applied_as_written(self, tmp_path, caplog):
        """Every line of the example is a line the app uses, at the path it names."""
        example = parse_example()
        path = write_settings_yaml(tmp_path, example)

        settings, _messages = read_file_as_settings(path, caplog)

        assert settings.palserver.port == example["palserver"]["port"]
        assert settings.autoStop.stopDelay == example["autoStop"]["stopDelay"]
        assert settings.autoStop.enabled == example["autoStop"]["enabled"]
        assert settings.logging.backupCount == example["logging"]["backupCount"]


class TestSessionSecretKey:
    """The dashboard's signing key: read, kept, or generated next to the file."""

    def test_auto_generate_session_secret_when_missing(self, tmp_path, caplog):
        path = write_settings_yaml(tmp_path, copy.deepcopy(REQUIRED_SETTINGS))

        settings, _messages = read_file_as_settings(path, caplog)

        key = settings.security.sessionSecretKey
        assert isinstance(key, str) and len(key) == 64
        int(key, 16)  # a hex string

        key_file = os.path.join(str(tmp_path), "session_secret.key")
        assert os.path.exists(key_file)
        with open(key_file, encoding="utf-8") as handle:
            assert handle.read().strip() == key

    def test_auto_generate_session_secret_when_none(self, tmp_path, caplog):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["security"] = {"sessionSecretKey": None}
        path = write_settings_yaml(tmp_path, data)

        settings, _messages = read_file_as_settings(path, caplog)

        key = settings.security.sessionSecretKey
        assert isinstance(key, str) and len(key) == 64
        assert os.path.exists(os.path.join(str(tmp_path), "session_secret.key"))

    def test_preserve_existing_session_secret(self, tmp_path, caplog):
        existing = "existing_secret_key_123456789012345678901234567890123456789012345678901234567890"
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["security"] = {"sessionSecretKey": existing}
        path = write_settings_yaml(tmp_path, data)

        settings, _messages = read_file_as_settings(path, caplog)

        assert settings.security.sessionSecretKey == existing
        with open(path, encoding="utf-8") as handle:
            assert yaml.safe_load(handle)["security"]["sessionSecretKey"] == existing


class TestValidation:
    """What the app refuses to start with, named by the path the value sits at."""

    def test_validate_settings_success(self, tmp_path, caplog):
        with temp_server_exe() as server_exe:
            data = copy.deepcopy(REQUIRED_SETTINGS)
            data["palserver"]["exePath"] = server_exe
            path = write_settings_yaml(tmp_path, data)

            settings, _messages = read_file_as_settings(path, caplog)
            settings.validate_settings()

    def test_validate_settings_missing_palworld_server_exe_path(self, tmp_path, caplog):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        del data["palserver"]["exePath"]
        data["palserver"]["host"] = "127.0.0.1"
        path = write_settings_yaml(tmp_path, data)

        settings, _messages = read_file_as_settings(path, caplog)

        with pytest.raises(ValueError, match="palserver.exePath is required"):
            settings.validate_settings()

    def test_validate_settings_missing_admin_password(self, tmp_path, caplog):
        with temp_server_exe() as server_exe:
            data = copy.deepcopy(REQUIRED_SETTINGS)
            del data["palserver"]["adminPassword"]
            data["palserver"]["exePath"] = server_exe
            path = write_settings_yaml(tmp_path, data)

            settings, _messages = read_file_as_settings(path, caplog)

            with pytest.raises(ValueError, match="palserver.adminPassword") as excinfo:
                settings.validate_settings()
            # Isolated failure: the executable is present and valid.
            assert "palserver.exePath" not in str(excinfo.value)

    def test_validate_settings_missing_web_password_when_web_server_enabled(
        self, tmp_path, caplog
    ):
        with temp_server_exe() as server_exe:
            data = {
                "palserver": {"exePath": server_exe, "adminPassword": "admin123"},
                "web": {"enabled": True},
            }
            path = write_settings_yaml(tmp_path, data)

            settings, _messages = read_file_as_settings(path, caplog)

            with pytest.raises(ValueError, match="web.password") as excinfo:
                settings.validate_settings()
            assert "palserver.exePath" not in str(excinfo.value)
            assert "palserver.adminPassword" not in str(excinfo.value)

    def test_validate_settings_web_password_optional_when_web_server_disabled(
        self, tmp_path, caplog
    ):
        with temp_server_exe() as server_exe:
            data = {
                "palserver": {"exePath": server_exe, "adminPassword": "admin123"},
                "web": {"enabled": False},
            }
            path = write_settings_yaml(tmp_path, data)

            settings, _messages = read_file_as_settings(path, caplog)
            settings.validate_settings()

    def test_use_lgsm_is_refused_off_linux(self, tmp_path, caplog, monkeypatch):
        """The LGSM backend exists on Linux only; another host must say so."""
        monkeypatch.setattr("src.settings.platform.system", lambda: "Windows")
        with temp_server_exe() as server_exe:
            data = copy.deepcopy(REQUIRED_SETTINGS)
            data["palserver"].update(exePath=server_exe, useLGSM=True)
            path = write_settings_yaml(tmp_path, data)

            settings, _messages = read_file_as_settings(path, caplog)

            with pytest.raises(ValueError, match="palserver.useLGSM is Linux only"):
                settings.validate_settings()

    def test_use_lgsm_is_accepted_on_linux(self, tmp_path, caplog, monkeypatch):
        monkeypatch.setattr("src.settings.platform.system", lambda: "Linux")
        with temp_server_exe() as server_exe:
            data = copy.deepcopy(REQUIRED_SETTINGS)
            data["palserver"].update(exePath=server_exe, useLGSM=True)
            path = write_settings_yaml(tmp_path, data)

            settings, _messages = read_file_as_settings(path, caplog)

            settings.validate_settings()

    def test_validate_settings_server_path_does_not_exist(self, tmp_path, caplog):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["palserver"]["exePath"] = "/nonexistent/path/to/server.exe"
        path = write_settings_yaml(tmp_path, data)

        settings, _messages = read_file_as_settings(path, caplog)

        with pytest.raises(
            ValueError, match="Palworld server executable does not exist"
        ):
            settings.validate_settings()

    def test_a_configured_steamcmd_path_must_be_a_file_that_is_there(
        self, tmp_path, caplog
    ):
        with temp_server_exe() as server_exe:
            data = copy.deepcopy(REQUIRED_SETTINGS)
            data["palserver"]["exePath"] = server_exe
            data["serverUpdate"] = {"steamcmdPath": "/nonexistent/steamcmd"}
            path = write_settings_yaml(tmp_path, data)

            settings, _messages = read_file_as_settings(path, caplog)

            with pytest.raises(ValueError, match="steamcmd does not exist at"):
                settings.validate_settings()

            steamcmd = tmp_path / "steamcmd.sh"
            steamcmd.write_text("")
            data["serverUpdate"]["steamcmdPath"] = str(steamcmd)
            path = write_settings_yaml(tmp_path, data)
            settings, _messages = read_file_as_settings(path, caplog)
            settings.validate_settings()

    def test_a_configured_install_dir_must_be_an_existing_directory(
        self, tmp_path, caplog
    ):
        with temp_server_exe() as server_exe:
            data = copy.deepcopy(REQUIRED_SETTINGS)
            data["palserver"]["exePath"] = server_exe

            data["serverUpdate"] = {"installDir": "/nonexistent/installdir"}
            path = write_settings_yaml(tmp_path, data)
            settings, _messages = read_file_as_settings(path, caplog)
            with pytest.raises(ValueError, match="installDir does not exist at"):
                settings.validate_settings()

            a_file = tmp_path / "not-a-folder"
            a_file.write_text("")
            data["serverUpdate"] = {"installDir": str(a_file)}
            path = write_settings_yaml(tmp_path, data)
            settings, _messages = read_file_as_settings(path, caplog)
            with pytest.raises(ValueError, match="installDir is not a directory"):
                settings.validate_settings()

            data["serverUpdate"] = {"installDir": str(tmp_path)}
            path = write_settings_yaml(tmp_path, data)
            settings, _messages = read_file_as_settings(path, caplog)
            settings.validate_settings()

    def test_an_empty_install_dir_means_the_derivation_runs(self, tmp_path, caplog):
        with temp_server_exe() as server_exe:
            data = copy.deepcopy(REQUIRED_SETTINGS)
            data["palserver"]["exePath"] = server_exe
            data["serverUpdate"] = {"installDir": ""}
            path = write_settings_yaml(tmp_path, data)

            settings, _messages = read_file_as_settings(path, caplog)

            settings.validate_settings()  # no directory to check, no error
            assert settings.serverUpdate.installDir == ""

    def test_automatic_updates_require_a_configured_steamcmd(self, tmp_path, caplog):
        """An automatic update no steamcmd can run is refused, not queued."""
        with temp_server_exe() as server_exe:
            data = copy.deepcopy(REQUIRED_SETTINGS)
            data["palserver"]["exePath"] = server_exe
            data["serverUpdate"] = {"autoUpdateOnStop": True, "steamcmdPath": ""}
            path = write_settings_yaml(tmp_path, data)
            settings, _messages = read_file_as_settings(path, caplog)

            with pytest.raises(
                ValueError, match="autoUpdateOnStop requires serverUpdate.steamcmdPath"
            ):
                settings.validate_settings()

            steamcmd = tmp_path / "steamcmd.sh"
            steamcmd.write_text("")
            data["serverUpdate"]["steamcmdPath"] = str(steamcmd)
            path = write_settings_yaml(tmp_path, data)
            settings, _messages = read_file_as_settings(path, caplog)
            settings.validate_settings()

    def test_a_disabled_feature_accepts_automatic_updates_without_steamcmd(
        self, tmp_path, caplog
    ):
        with temp_server_exe() as server_exe:
            data = copy.deepcopy(REQUIRED_SETTINGS)
            data["palserver"]["exePath"] = server_exe
            data["serverUpdate"] = {
                "enabled": False,
                "autoUpdateOnStop": True,
                "steamcmdPath": "",
            }
            path = write_settings_yaml(tmp_path, data)
            settings, _messages = read_file_as_settings(path, caplog)

            settings.validate_settings()

    def test_an_empty_log_dir_is_rejected_instead_of_guessing_one(
        self, tmp_path, caplog
    ):
        settings = Settings()
        settings.logging.dir = "   "

        with pytest.raises(ValueError, match="logging.dir"):
            settings.validate_settings()

    def test_a_log_dir_pointing_at_a_file_is_rejected(self, tmp_path, caplog):
        not_a_dir = os.path.join(str(tmp_path), "palworld.log")
        with open(not_a_dir, "w", encoding="utf-8") as handle:
            handle.write("I am a file, not a folder")

        settings = Settings()
        settings.logging.dir = not_a_dir

        with pytest.raises(ValueError, match="logging.dir is not a directory"):
            settings.validate_settings()


class TestParseSize:
    """Tests for the friendly size syntax accepted by log settings."""

    def test_parses_friendly_sizes(self):
        assert parse_size("5 MB") == 5 * 1024 * 1024
        assert parse_size("5mb") == 5 * 1024 * 1024
        assert parse_size("512 KB") == 512 * 1024
        assert parse_size("1.5 GB") == int(1.5 * 1024**3)
        assert parse_size("900B") == 900

    def test_parses_plain_byte_counts(self):
        assert parse_size(5 * 1024 * 1024) == 5 * 1024 * 1024
        assert parse_size("5242880") == 5 * 1024 * 1024
        assert parse_size("5_242_880") == 5 * 1024 * 1024

    def test_rejects_values_that_are_not_sizes(self):
        values = [
            "five megabytes",
            "",
            "   ",
            "5 TB",
            "5 M B.",
            "5,5 MB",
            "５ MB",  # fullwidth digits are not sizes
            True,
            None,
        ]
        for value in values:
            with pytest.raises(ValueError):
                parse_size(value)

    def test_zero_is_a_size_and_negative_numbers_are_not(self):
        # 0 parses, and validation rejects it with a message; a negative size is
        # never meaningful, in a number or in text.
        assert parse_size("0") == 0
        assert parse_size(0) == 0
        assert parse_size("1.5 GB") == int(1.5 * 1024**3)
        for value in [-1, "-1"]:
            with pytest.raises(ValueError):
                parse_size(value)

    def test_rejects_sizes_that_are_not_whole_bytes(self):
        with pytest.raises(ValueError):
            parse_size("0.5 B")

    def test_numeric_sizes_must_be_whole_and_finite(self):
        assert parse_size(5) == 5
        for value in [1.9, float("inf"), float("nan")]:
            with pytest.raises(ValueError):
                parse_size(value)


class TestAppliedAndReportedNeverDisagree:
    """One walk decides both, so a file cannot be applied and complained about.

    The loader once kept two lists and agreed on nothing: a top-level
    `autoStop: 600` was applied as the auto-stop delay and reported as a key the
    app does not read. A section name means a section, so such a line is
    reported and never applied, and a key that is applied is never reported.
    """

    QUIRKY_FILES = [
        {"autoStop": 600},
        {"logging": True},
        {"pollingRate": 3},
        {"auto_stop_delay": 300},
        {"palserver": {"stopDelay": 90}},
        {"palserver": {"ExePath": "/x/PalServer.exe"}},
        {"server": {"exePath": "/x/PalServer.exe"}},
        {"palserver": {"autoRestart": True}},
        {"palserver": {"tls": {"enabled": True}}},
    ]

    @pytest.mark.parametrize("extra", QUIRKY_FILES)
    def test_a_reported_key_never_changes_a_setting(self, extra, tmp_path, caplog):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data.update(copy.deepcopy(extra))

        settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines, extra  # every file above has a key the app cannot use
        for path in reported_paths(lines):
            section, _, leaf = path.partition(".")
            if section not in SECTIONS:
                continue  # a whole unknown section: nothing of it is a setting
            if not leaf:
                # the section name itself, written as a value: every setting keeps
                # the default the schema declares.
                for field in SECTIONS[section].FIELDS:
                    assert (
                        value_at(settings, f"{section}.{field.name}") == field.default
                    ), (
                        path,
                        extra,
                    )
                continue
            field = SECTIONS[section].field(leaf)
            if field is None:
                continue
            assert value_at(settings, path) == field.default, (path, extra)

    def test_a_file_written_whole_in_the_current_layout_is_read_whole(
        self, tmp_path, caplog
    ):
        """Every documented setting, written where it belongs: nothing dropped."""
        data = {}
        for path, field in DOCUMENTED_SETTINGS.items():
            section, leaf = path.split(".", 1)
            if field.value_type is int:
                value = field.minimum
            elif field.value_type is bool:
                value = False
            elif field.value_type is str:
                value = "written-value"
            else:
                value = field.default  # the size setting: a size is its own value
            data.setdefault(section, {})[leaf] = value

        settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines == []
        for path in DOCUMENTED_SETTINGS:
            assert (
                value_at(settings, path)
                == data[path.split(".", 1)[0]][path.split(".", 1)[1]]
            )

    def test_a_section_written_as_a_value_is_reported_and_its_defaults_stay(
        self, tmp_path, caplog
    ):
        """`autoStop: 600` is not a delay: it names a section, so it is reported."""
        settings, lines = read_and_report({"autoStop": 600}, tmp_path, caplog)

        assert lines_naming(lines, "autoStop")
        assert settings.autoStop.stopDelay == DEFAULT_AUTO_STOP_DELAY
        assert settings.autoStop.enabled is True

    def test_the_suggestion_names_the_key_the_app_reads(self, tmp_path, caplog):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["auto_stop_delay"] = 300
        data["pollingrate"] = 10

        settings, lines = read_and_report(data, tmp_path, caplog)

        assert (
            lines_naming(lines, "auto_stop_delay")[0].count("autoStop.stopDelay") == 1
        )
        assert lines_naming(lines, "pollingrate")[0].count("palserver.pollingRate") == 1
        assert settings.autoStop.stopDelay == DEFAULT_AUTO_STOP_DELAY
        assert settings.palserver.pollingRate == 5

    def test_a_report_names_the_key_and_never_the_value_written(self, tmp_path, caplog):
        secret = "s3cret-admin-password"

        _settings, lines = read_and_report(
            settings_with("palserver", "adminPasswod", secret), tmp_path, caplog
        )

        assert lines_naming(lines, "palserver.adminPasswod")
        assert all(secret not in line for line in lines)

    def test_a_reported_key_never_stops_the_settings_from_working(
        self, tmp_path, caplog
    ):
        with temp_server_exe() as server_exe:
            data = copy.deepcopy(REQUIRED_SETTINGS)
            data["palserver"]["exePath"] = server_exe
            data["palserver"]["autoRestart"] = True
            path = write_settings_yaml(tmp_path, data)

            settings = Settings()
            with caplog.at_level(logging.WARNING):
                settings.readSettings(path)

            settings.validate_settings()
            assert settings.palserver.exePath == server_exe
            assert settings.autoStop.stopDelay == DEFAULT_AUTO_STOP_DELAY


class TestLegacyLayoutUpgrade:
    """An older settings.yaml is moved to the sections it belongs in, once."""

    @staticmethod
    def old_format():
        return {
            "palserver": {
                "exePath": "/path/to/PalServer.exe",
                "host": "127.0.0.1",
                "port": 8211,
                "adminPassword": "admin123",
                "pollingRate": 2,
            },
            "web": {
                "enabled": True,
                "port": 8213,
                "username": "admin",
                "password": "webpass123",
                "controlServer": True,
                "showServerIP": False,
            },
            "features": {
                "playerTracking": True,
                "autoStart": False,
                "autoStop": True,
                "updateCheck": False,
            },
            "autoStop": {"stopDelay": 120},
            "logging": {"maxSize": "7 MB"},
        }

    def test_an_old_file_is_applied_through_its_new_paths(self, tmp_path, caplog):
        path = write_settings_yaml(tmp_path, self.old_format())

        settings, _messages = read_file_as_settings(path, caplog)

        assert settings.autoStart.enabled is False
        assert settings.autoStop.enabled is True
        assert settings.autoStop.stopDelay == 120
        assert settings.playerTracking.enabled is True
        assert settings.updateCheck.enabled is False
        assert settings.palserver.pollingRate == 2
        assert settings.logging.maxSize == "7 MB"

    def test_an_old_file_is_rewritten_once_in_the_current_layout(
        self, tmp_path, caplog
    ):
        path = write_settings_yaml(tmp_path, self.old_format())

        _settings, _messages = read_file_as_settings(path, caplog)

        with open(path, encoding="utf-8") as handle:
            rewritten = yaml.safe_load(handle)

        assert "features" not in rewritten
        assert rewritten["autoStart"] == {"enabled": False}
        assert rewritten["playerTracking"] == {"enabled": True}
        assert rewritten["updateCheck"] == {"enabled": False}
        assert rewritten["autoStop"] == {"stopDelay": 120, "enabled": True}
        # The values the operator wrote are kept exactly as they wrote them.
        assert rewritten["palserver"]["port"] == 8211
        assert rewritten["logging"]["maxSize"] == "7 MB"

    def test_every_move_is_named_by_the_old_path_and_the_new_one(
        self, tmp_path, caplog
    ):
        path = write_settings_yaml(tmp_path, self.old_format())

        _settings, messages = read_file_as_settings(path, caplog)

        moved = [message for message in messages if message.startswith("moved: ")]
        assert sorted(moved) == sorted(
            f"moved: {legacy} -> {current}"
            for legacy, current in LEGACY_KEY_PATHS.items()
        )

    def test_a_second_load_changes_nothing_and_says_nothing(self, tmp_path, caplog):
        path = write_settings_yaml(tmp_path, self.old_format())

        read_file_as_settings(path, caplog)
        with open(path, encoding="utf-8") as handle:
            after_upgrade = handle.read()

        caplog.clear()
        settings, messages = read_file_as_settings(path, caplog)

        assert not [m for m in messages if m.startswith(("moved: ", "superseded: "))]
        assert not [m for m in messages if m.startswith(IGNORED_KEY_MESSAGE_PREFIX)]
        with open(path, encoding="utf-8") as handle:
            assert handle.read() == after_upgrade
        assert settings.autoStart.enabled is False
        assert settings.autoStop.stopDelay == 120

    def test_a_value_written_in_the_current_layout_wins(self, tmp_path, caplog):
        data = self.old_format()
        data["features"]["autoStart"] = True
        data["autoStart"] = {"enabled": False}
        path = write_settings_yaml(tmp_path, data)

        settings, messages = read_file_as_settings(path, caplog)

        assert settings.autoStart.enabled is False
        assert any(
            message.startswith("superseded: features.autoStart") for message in messages
        )
        with open(path, encoding="utf-8") as handle:
            rewritten = yaml.safe_load(handle)
        assert rewritten["autoStart"] == {"enabled": False}
        assert "features" not in rewritten

    def test_a_current_file_is_never_rewritten_and_no_legacy_mapping_applies(
        self, tmp_path, caplog
    ):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["autoStart"] = {"enabled": True}
        path = write_settings_yaml(tmp_path, data)
        with open(path, encoding="utf-8") as handle:
            before = handle.read()

        _settings, messages = read_file_as_settings(path, caplog)

        assert not [m for m in messages if m.startswith(("moved: ", "superseded: "))]
        with open(path, encoding="utf-8") as handle:
            assert handle.read() == before

    def test_a_partly_moved_file_only_moves_what_is_left(self, tmp_path, caplog):
        data = self.old_format()
        del data["features"]["autoStart"]
        path = write_settings_yaml(tmp_path, data)

        _settings, messages = read_file_as_settings(path, caplog)

        moved = [message for message in messages if message.startswith("moved: ")]
        assert not any("features.autoStart" in message for message in moved)
        assert any("features.autoStop" in message for message in moved)

    def test_the_legacy_mapping_covers_the_feature_keys_the_old_format_wrote(self):
        assert set(LEGACY_KEY_PATHS) == {
            f"features.{name}"
            for name in ("playerTracking", "autoStart", "autoStop", "updateCheck")
        }
        assert all(
            current in DOCUMENTED_SETTINGS for current in LEGACY_KEY_PATHS.values()
        )

    def test_the_upgrade_survives_an_unwritable_file(self, tmp_path, caplog):
        """A file that cannot be rewritten is still read: the move is applied."""
        data = self.old_format()
        path = write_settings_yaml(tmp_path, data)
        os.chmod(path, 0o444)

        try:
            settings, messages = read_file_as_settings(path, caplog)
        finally:
            os.chmod(path, 0o644)

        assert settings.autoStart.enabled is False
        assert any("Could not rewrite" in message for message in messages)


class TestDocumentedDefaults:
    """What the app starts with is what the documentation promises."""

    def test_the_readme_shutdown_budget_names_the_numbers_the_code_uses(self):
        """The LGSM and worker-join numbers in README are the constants it spends.

        A documented timeout that no test binds drifts the first time someone
        tunes a constant; this is the same guard the auto-stop default has.
        """
        from src.lifecycle import runtime
        from src.process_manager import LGSMProcessManager

        with open(README_PATH, encoding="utf-8") as handle:
            readme = handle.read()

        worker_join = runtime._WORKER_JOIN_TIMEOUT
        process_join = runtime._PROCESS_WORKER_JOIN_TIMEOUT
        # Four short-lived workers plus the one that runs a launch or stop; the
        # telemetry worker is one of the short-lived ones.
        total = process_join + 4 * worker_join

        assert f"{LGSMProcessManager.LGSM_COMMAND_TIMEOUT} s" in readme
        assert f"{LGSMProcessManager.STARTUP_TIMEOUT} s" in readme
        assert f"{process_join} s" in readme
        assert f"up to {total} s" in readme
        assert f"{total - worker_join} s" in readme
        assert f"TimeoutStopSec={total + 10}" in readme

    def test_documented_auto_stop_delay_is_the_code_default(self):
        """The code default is 600, matching the documentation.

        README.md documents `autoStop.stopDelay` as "Seconds of an empty server
        before auto-stop (default `600`)", and src/settings.yaml.example ships
        `stopDelay: 600`. The default the field declares is the same number, so
        an install that never writes the key gets the delay both promise.
        """
        assert DOCUMENTED_SETTINGS["autoStop.stopDelay"].default == 600
        assert Settings().autoStop.stopDelay == 600

    def test_the_shipped_example_writes_the_documented_auto_stop_delay(self):
        example = parse_example()

        assert example["autoStop"]["stopDelay"] == DEFAULT_AUTO_STOP_DELAY

    def test_the_first_run_wizard_writes_the_documented_auto_stop_delay(self):
        """The file a new install gets states the delay from one place.

        README documents 600, `src/settings.yaml.example` ships 600, and the
        first-run file is the one an install actually runs with. The wizard takes
        every value from the schema, so the default and the file it writes cannot
        drift apart the way 120 and 600 did.
        """
        from src.setup_wizard import _default_config

        config = _default_config("/path/to/PalServer.exe", "admin123", "webpass123")

        assert config["autoStop"]["stopDelay"] == DEFAULT_AUTO_STOP_DELAY

    def test_the_first_run_wizard_writes_only_keys_the_app_reads(
        self, tmp_path, caplog
    ):
        """A settings file the app writes for the user is one it reads back whole."""
        from src.setup_wizard import _default_config

        config = _default_config("/path/to/PalServer.exe", "admin123", "webpass123")

        settings, lines = read_and_report(config, tmp_path, caplog)

        assert lines == []
        assert settings.palserver.exePath == "/path/to/PalServer.exe"
        assert settings.web.password == "webpass123"
        assert settings.autoStop.stopDelay == DEFAULT_AUTO_STOP_DELAY
        assert settings.logging.backupCount == LoggingSettings().backupCount
        assert settings.logging.maxSize == LoggingSettings().maxSize

    def test_the_first_run_wizard_writes_every_section_the_schema_defines(self):
        from src.setup_wizard import _default_config

        config = _default_config("/path/to/PalServer.exe", "admin123", "webpass123")

        assert set(config) == set(SECTIONS)
        for cls in settings_module.SECTION_CLASSES:
            assert set(config[cls.PATH]) == {field.name for field in cls.FIELDS}


class TestIgnoredSettingKeys:
    """A key the app does not read says so, by the name the user wrote."""

    def test_the_shipped_example_produces_no_ignored_key_report(self, tmp_path, caplog):
        copied = os.path.join(str(tmp_path), "settings.yaml")
        shutil.copyfile(EXAMPLE_SETTINGS_PATH, copied)
        example = parse_example()

        settings, lines = read_and_report(example, tmp_path, caplog)

        assert lines == []
        assert settings.palserver.port == example["palserver"]["port"]
        assert settings.autoStop.stopDelay == example["autoStop"]["stopDelay"]

    def test_a_valid_settings_file_reports_nothing(self, tmp_path, caplog):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["autoStart"] = {"enabled": True}
        data["autoStop"] = {"enabled": True, "stopDelay": 30}
        data["playerTracking"] = {"enabled": True}
        data["updateCheck"] = {"enabled": False}
        data["logging"] = {"maxSize": "5 MB", "backupCount": 10}

        _settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines == []

    def test_a_known_setting_written_at_the_top_level_is_reported(
        self, tmp_path, caplog
    ):
        """`pollingRate: 3` beside the sections is not a setting: sections only."""
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["pollingRate"] = 3

        settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines_naming(lines, "pollingRate")
        assert settings.palserver.pollingRate == 5

    def test_a_key_the_app_does_not_read_is_named_by_its_path(self, tmp_path, caplog):
        _settings, lines = read_and_report(
            settings_with("palserver", "autoRestart", True), tmp_path, caplog
        )

        assert lines_naming(lines, "palserver.autoRestart")

    def test_a_top_level_key_the_app_does_not_read_is_named(self, tmp_path, caplog):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["serverName"] = "palworld-01"

        settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines_naming(lines, "serverName")
        assert not hasattr(settings, "serverName")

    def test_a_section_written_as_a_value_is_named(self, tmp_path, caplog):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["logging"] = True

        _settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines_naming(lines, "logging")

    def test_a_setting_name_that_is_also_a_section_name_is_never_a_setting(
        self, tmp_path, caplog
    ):
        """`autoStop: 5` names a section: the delay stays at its default and it says so."""
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["autoStop"] = 5

        settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines_naming(lines, "autoStop")
        assert settings.autoStop.stopDelay == DEFAULT_AUTO_STOP_DELAY
        assert settings.autoStop.enabled is True

    def test_a_key_under_the_wrong_section_names_the_key_that_works(
        self, tmp_path, caplog
    ):
        """`server:` for `palserver:`: the report names each key where it belongs."""
        data = copy.deepcopy(REQUIRED_SETTINGS)
        del data["palserver"]
        data["server"] = {
            "exePath": "/path/to/PalServer.exe",
            "adminPassword": "admin123",
        }

        settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines_naming(lines, "server.exePath")[0].count("palserver.exePath") == 1
        assert lines_naming(lines, "server.adminPassword")
        assert settings.palserver.exePath is None

    def test_a_legacy_key_name_under_a_new_section_names_the_documented_key(
        self, tmp_path, caplog
    ):
        """`stopDelay` is the auto-stop delay, wherever the user put it."""
        _settings, lines = read_and_report(
            settings_with("palserver", "stopDelay", 90), tmp_path, caplog
        )

        assert (
            lines_naming(lines, "palserver.stopDelay")[0].count("autoStop.stopDelay")
            == 1
        )

    def test_a_key_with_only_its_case_varied_names_the_documented_key(
        self, tmp_path, caplog
    ):
        _settings, lines = read_and_report(
            settings_with("palserver", "ExePath", "/x/PalServer.exe"), tmp_path, caplog
        )

        assert (
            lines_naming(lines, "palserver.ExePath")[0].count("palserver.exePath") == 1
        )

    def test_an_unknown_section_is_reported_leaf_by_leaf(self, tmp_path, caplog):
        """Every key that is dropped gets its own line, not the section only."""
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["metrics"] = {"port": 9000, "interval": 5}

        _settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines_naming(lines, "metrics.port")
        assert lines_naming(lines, "metrics.interval")

    def test_a_nested_value_under_a_known_key_is_reported(self, tmp_path, caplog):
        """`palserver: {tls: {enabled: true}}`: the leaf the app has no field for."""
        _settings, lines = read_and_report(
            settings_with("palserver", "tls", {"enabled": True}), tmp_path, caplog
        )

        assert lines_naming(lines, "palserver.tls.enabled")


class TestDocumentedNamesAreTheNamesTheProjectUses:
    """README's table, the example file, the CLI flags and the schema name one set.

    The old shape let a setting have two names: `features.autoStop` in the file,
    `autoStopEnabled` in the template, `autoStop` in the code. These tests bind
    the documented paths to the code, so a rename cannot land in one place only.
    """

    @staticmethod
    def _readme_table_rows():
        """The table's rows as `{setting path: flag or None}`, in the order written."""
        row = re.compile(
            r"^\|\s*`([A-Za-z][A-Za-z0-9]*\.[A-Za-z0-9]+)`[^|]*\|([^|]*)\|"
        )
        rows = {}
        with open(README_PATH, encoding="utf-8") as handle:
            for line in handle:
                match = row.match(line)
                if not match:
                    continue
                flag = re.search(r"`(--[a-z-]+)", match.group(2))
                rows[match.group(1)] = flag.group(1) if flag else None
        return rows

    def test_readmes_table_lists_exactly_the_settings_the_schema_defines(self):
        rows = self._readme_table_rows()

        assert set(rows) == set(DOCUMENTED_SETTINGS)

    def test_readmes_flag_column_lists_exactly_the_flags_the_parser_defines(self):
        flags = {
            action.dest: action.option_strings[0]
            for action in build_parser()._actions
            if "." in action.dest
        }
        rows = self._readme_table_rows()

        assert {path: flag for path, flag in rows.items() if flag} == flags

    def test_the_example_file_writes_only_paths_the_schema_defines(self):
        example = parse_example()

        written = {
            f"{section}.{key}"
            for section, values in example.items()
            if isinstance(values, dict)
            for key in values
        }

        assert written <= set(DOCUMENTED_SETTINGS)
        assert set(example) <= set(SECTIONS)

    def test_every_setting_the_example_ships_is_one_the_app_applies(
        self, tmp_path, caplog
    ):
        """No line of the example is decorative: each one is read and applied."""
        example = parse_example()
        data = copy.deepcopy(example)
        # The example's exe path is a Windows path this test host may not have.
        with temp_server_exe() as server_exe:
            data["palserver"]["exePath"] = server_exe
            write_settings_yaml(tmp_path, data)

            settings, lines = read_and_report(data, tmp_path, caplog)

            assert lines == []
            for section, values in data.items():
                for key, written in values.items():
                    if written is None:
                        continue
                    assert value_at(settings, f"{section}.{key}") == written

    def test_no_source_file_reads_a_setting_by_a_name_the_schema_does_not_define(
        self,
    ):
        """The app's own code is held to the documented paths, at every level.

        A flat name from the old shape (`settings.autoStopDelay`,
        `settings.useWebServer`) is the case this guards: the loader no longer
        accepts one, so code that asks for it gets an attribute error.
        """
        removed_names = {
            "autoStopDelay",
            "useWebServer",
            "webServerPort",
            "palworldServerHost",
            "palworldServerPort",
            "palworldRESTPort",
            "palworldServerAdminPassword",
            "palworldServerExePath",
            "palworldMainProcessName",
            "palworldExeArguments",
            "webUsername",
            "webPassword",
            "controlServerThroughWeb",
            "showServerIPAddress",
            "enablePlayerTracking",
            "logDir",
            "logMaxSize",
            "logBackupCount",
            "logRotate",
            "logCompress",
            "logRetentionDays",
            "pollingRate",
            "useLGSM",
        }
        source_root = os.path.join(ROOT, "src")
        offenders = []
        for folder, _dirs, files in os.walk(source_root):
            for name in files:
                if not name.endswith(".py"):
                    continue
                with open(os.path.join(folder, name), encoding="utf-8") as handle:
                    text = handle.read()
                for line_number, line in enumerate(text.splitlines(), start=1):
                    for removed in sorted(removed_names, key=len, reverse=True):
                        if re.search(rf"settings\w*\.{removed}\b", line):
                            offenders.append(f"{name}:{line_number}: {line.strip()}")
        assert offenders == []
