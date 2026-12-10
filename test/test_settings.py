"""
Tests for the settings schema, loader, validation, and legacy layout upgrade.
"""

import copy
import logging
import os
import re
import sys

import pytest
import yaml

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import src.settings as settings_module
from src.settings import (
    DEFAULT_AUTO_STOP_DELAY,
    DOCUMENTED_SETTINGS,
    IGNORED_KEY_MESSAGE_PREFIX,
    LEGACY_KEY_PATHS,
    LoggingSettings,
    SECTIONS,
    Settings,
    parse_size,
)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
EXAMPLE_SETTINGS_PATH = os.path.join(ROOT, "src", "settings.yaml.example")

# The keys validation demands, so a test file reaches the point where the loader
# reads and reports keys instead of stopping at a missing required one.
REQUIRED_SETTINGS = {
    "palserver": {"exePath": "/path/to/PalServer.exe", "adminPassword": "admin123"},
    "web": {"password": "webpass123"},
}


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


def _valid_settings(tmp_path):
    """An in-memory Settings instance that passes validation."""
    server_exe = tmp_path / "PalServer.exe"
    server_exe.write_text("", encoding="utf-8")
    settings = Settings()
    settings.palserver.exePath = str(server_exe)
    settings.palserver.adminPassword = "admin123"
    settings.web.password = "webpass123"
    return settings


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


class TestSchemaAndDefaults:
    """Every declared setting is reachable at its path with a valid default."""

    def test_every_setting_is_reachable_at_the_path_its_field_declares(self):
        """`autoStop.stopDelay` in the file is `settings.autoStop.stopDelay` in code."""
        settings = Settings()
        for path, field in DOCUMENTED_SETTINGS.items():
            section, leaf = path.split(".", 1)
            assert getattr(getattr(settings, section), leaf) == field.default
            assert path == f"{type(getattr(settings, section)).PATH}.{leaf}"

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

    def test_shipped_example_is_valid_and_matches_schema(self, tmp_path, caplog):
        """The shipped example writes only schema paths, applies cleanly, and validates."""
        example = parse_example()
        written = {
            f"{section}.{key}"
            for section, values in example.items()
            if isinstance(values, dict)
            for key in values
        }
        assert written <= set(DOCUMENTED_SETTINGS)
        assert set(example) <= set(SECTIONS)

        data = copy.deepcopy(example)
        server_exe = tmp_path / "PalServer.exe"
        server_exe.write_text("", encoding="utf-8")
        data["palserver"]["exePath"] = str(server_exe)

        settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines == []
        settings.validate_settings()
        for section, values in data.items():
            for key, expected in values.items():
                if expected is None:
                    continue
                assert value_at(settings, f"{section}.{key}") == expected

    def test_first_run_wizard_output_matches_schema_and_loads_cleanly(
        self, tmp_path, caplog
    ):
        """The wizard writes every schema section/key and its output loads and validates."""
        from src.setup_wizard import _default_config

        server_exe = tmp_path / "PalServer.exe"
        server_exe.write_text("", encoding="utf-8")
        config = _default_config(str(server_exe), "admin123", "webpass123")

        assert set(config) == set(SECTIONS)
        for cls in settings_module.SECTION_CLASSES:
            assert set(config[cls.PATH]) == {field.name for field in cls.FIELDS}

        settings, lines = read_and_report(config, tmp_path, caplog)

        assert lines == []
        settings.validate_settings()
        assert settings.palserver.exePath == str(server_exe)
        assert settings.web.password == "webpass123"
        assert settings.autoStop.stopDelay == DEFAULT_AUTO_STOP_DELAY
        assert settings.logging.backupCount == LoggingSettings().backupCount
        assert settings.logging.maxSize == LoggingSettings().maxSize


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

    def test_a_number_written_as_text_is_taken_for_the_number_it_spells(self, tmp_path):
        """A hand-edited `port: "8211"` is a port, and is used as one."""
        settings = _valid_settings(tmp_path)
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

    def test_omitted_sections_and_keys_keep_schema_defaults(self, tmp_path, caplog):
        """A file only changes the keys it writes; omitted sections keep defaults."""
        settings, _lines = read_and_report(
            copy.deepcopy(REQUIRED_SETTINGS), tmp_path, caplog
        )

        assert settings.palserver.port == 8211
        assert settings.palserver.pollingRate == 5
        assert settings.web.port == 8213
        assert settings.autoStop.stopDelay == DEFAULT_AUTO_STOP_DELAY
        assert settings.autoStop.enabled is True
        assert settings.autoStart.enabled is True
        assert settings.logging.backupCount == LoggingSettings().backupCount
        assert settings.logging.maxSize == LoggingSettings().maxSize
        assert settings.logging.dir is None


class TestSessionSecretKey:
    """The dashboard's signing key: read, kept, or generated next to the file."""

    @pytest.mark.parametrize("security_section", [None, {"sessionSecretKey": None}])
    def test_auto_generate_session_secret_when_missing_or_none(
        self, tmp_path, caplog, security_section
    ):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        if security_section is not None:
            data["security"] = security_section
        path = write_settings_yaml(tmp_path, data)

        settings, _messages = read_file_as_settings(path, caplog)

        key = settings.security.sessionSecretKey
        assert isinstance(key, str) and len(key) == 64
        int(key, 16)  # a hex string

        key_file = os.path.join(str(tmp_path), "session_secret.key")
        assert os.path.exists(key_file)
        with open(key_file, encoding="utf-8") as handle:
            assert handle.read().strip() == key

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

    def test_validate_settings_success(self, tmp_path):
        _valid_settings(tmp_path).validate_settings()

    def test_validate_settings_missing_palworld_server_exe_path(self, tmp_path):
        settings = _valid_settings(tmp_path)
        settings.palserver.exePath = None

        with pytest.raises(ValueError, match="palserver.exePath is required"):
            settings.validate_settings()

    def test_validate_settings_missing_admin_password(self, tmp_path):
        settings = _valid_settings(tmp_path)
        settings.palserver.adminPassword = None

        with pytest.raises(ValueError, match="palserver.adminPassword") as excinfo:
            settings.validate_settings()
        assert "palserver.exePath" not in str(excinfo.value)

    def test_validate_settings_missing_web_password_when_web_server_enabled(
        self, tmp_path
    ):
        settings = _valid_settings(tmp_path)
        settings.web.enabled = True
        settings.web.password = None

        with pytest.raises(ValueError, match="web.password") as excinfo:
            settings.validate_settings()
        assert "palserver.exePath" not in str(excinfo.value)
        assert "palserver.adminPassword" not in str(excinfo.value)

    def test_validate_settings_web_password_optional_when_web_server_disabled(
        self, tmp_path
    ):
        settings = _valid_settings(tmp_path)
        settings.web.enabled = False
        settings.web.password = None

        settings.validate_settings()

    def test_use_lgsm_is_refused_off_linux(self, tmp_path, monkeypatch):
        """The LGSM backend exists on Linux only; another host must say so."""
        monkeypatch.setattr("src.settings.platform.system", lambda: "Windows")
        settings = _valid_settings(tmp_path)
        settings.palserver.useLGSM = True

        with pytest.raises(ValueError, match="palserver.useLGSM is Linux only"):
            settings.validate_settings()

    def test_use_lgsm_is_accepted_on_linux(self, tmp_path, monkeypatch):
        monkeypatch.setattr("src.settings.platform.system", lambda: "Linux")
        settings = _valid_settings(tmp_path)
        settings.palserver.useLGSM = True

        settings.validate_settings()

    def test_validate_settings_server_path_does_not_exist(self, tmp_path):
        settings = _valid_settings(tmp_path)
        settings.palserver.exePath = "/nonexistent/path/to/server.exe"

        with pytest.raises(
            ValueError, match="Palworld server executable does not exist"
        ):
            settings.validate_settings()

    def test_a_configured_steamcmd_path_must_be_a_file_that_is_there(self, tmp_path):
        settings = _valid_settings(tmp_path)
        settings.serverUpdate.steamcmdPath = "/nonexistent/steamcmd"

        with pytest.raises(ValueError, match="steamcmd does not exist at"):
            settings.validate_settings()

        steamcmd = tmp_path / "steamcmd.sh"
        steamcmd.write_text("", encoding="utf-8")
        settings.serverUpdate.steamcmdPath = str(steamcmd)
        settings.validate_settings()

    def test_a_configured_install_dir_must_be_an_existing_directory(self, tmp_path):
        settings = _valid_settings(tmp_path)

        settings.serverUpdate.installDir = "/nonexistent/installdir"
        with pytest.raises(ValueError, match="installDir does not exist at"):
            settings.validate_settings()

        a_file = tmp_path / "not-a-folder"
        a_file.write_text("", encoding="utf-8")
        settings.serverUpdate.installDir = str(a_file)
        with pytest.raises(ValueError, match="installDir is not a directory"):
            settings.validate_settings()

        settings.serverUpdate.installDir = str(tmp_path)
        settings.validate_settings()

    def test_automatic_updates_require_a_configured_steamcmd(self, tmp_path):
        """An automatic update no steamcmd can run is refused, not queued."""
        settings = _valid_settings(tmp_path)
        settings.serverUpdate.autoUpdateOnStop = True
        settings.serverUpdate.steamcmdPath = ""

        with pytest.raises(
            ValueError, match="autoUpdateOnStop requires serverUpdate.steamcmdPath"
        ):
            settings.validate_settings()

        steamcmd = tmp_path / "steamcmd.sh"
        steamcmd.write_text("", encoding="utf-8")
        settings.serverUpdate.steamcmdPath = str(steamcmd)
        settings.validate_settings()

    def test_a_disabled_feature_accepts_automatic_updates_without_steamcmd(
        self, tmp_path
    ):
        settings = _valid_settings(tmp_path)
        settings.serverUpdate.enabled = False
        settings.serverUpdate.autoUpdateOnStop = True
        settings.serverUpdate.steamcmdPath = ""

        settings.validate_settings()

    def test_a_log_dir_pointing_at_a_file_is_rejected(self, tmp_path):
        not_a_dir = tmp_path / "palworld.log"
        not_a_dir.write_text("I am a file, not a folder", encoding="utf-8")

        settings = _valid_settings(tmp_path)
        settings.logging.dir = str(not_a_dir)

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
        assert parse_size(0) == 0
        assert parse_size("0") == 0
        assert parse_size(5) == 5
        assert parse_size(5 * 1024 * 1024) == 5 * 1024 * 1024
        assert parse_size("5242880") == 5 * 1024 * 1024
        assert parse_size("5_242_880") == 5 * 1024 * 1024

    def test_rejects_invalid_sizes(self):
        values = [
            "five megabytes",
            "",
            "   ",
            "5 TB",
            "5 M B.",
            "5,5 MB",
            "５ MB",  # fullwidth digits are not sizes
            "0.5 B",
            -1,
            "-1",
            1.9,
            float("inf"),
            float("nan"),
            True,
            None,
        ]
        for value in values:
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

    @pytest.mark.parametrize(
        ("extra", "reported", "suggested"),
        [
            ({"auto_stop_delay": 300}, "auto_stop_delay", "autoStop.stopDelay"),
            ({"pollingrate": 10}, "pollingrate", "palserver.pollingRate"),
            (
                {"server": {"exePath": "/x/PalServer.exe"}},
                "server.exePath",
                "palserver.exePath",
            ),
            (
                {"palserver": {"stopDelay": 90}},
                "palserver.stopDelay",
                "autoStop.stopDelay",
            ),
            (
                {"palserver": {"ExePath": "/x/PalServer.exe"}},
                "palserver.ExePath",
                "palserver.exePath",
            ),
        ],
    )
    def test_the_suggestion_names_the_key_the_app_reads(
        self, tmp_path, caplog, extra, reported, suggested
    ):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        for section, value in extra.items():
            if isinstance(value, dict) and isinstance(data.get(section), dict):
                data[section].update(value)
            else:
                data[section] = value

        _settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines_naming(lines, reported)[0].count(suggested) == 1

    def test_a_report_names_the_key_and_never_the_value_written(self, tmp_path, caplog):
        secret = "s3cret-admin-password"

        _settings, lines = read_and_report(
            settings_with("palserver", "adminPasswod", secret), tmp_path, caplog
        )

        assert lines_naming(lines, "palserver.adminPasswod")
        assert all(secret not in line for line in lines)

    def test_unknown_sections_and_nested_leaves_are_reported_leaf_by_leaf(
        self, tmp_path, caplog
    ):
        """Every dropped leaf gets its own line, including nested unknown keys."""
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["metrics"] = {"port": 9000, "interval": 5}
        data["palserver"]["tls"] = {"enabled": True}

        _settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines_naming(lines, "metrics.port")
        assert lines_naming(lines, "metrics.interval")
        assert lines_naming(lines, "palserver.tls.enabled")

    def test_a_reported_key_never_stops_the_settings_from_working(
        self, tmp_path, caplog
    ):
        server_exe = tmp_path / "PalServer.exe"
        server_exe.write_text("", encoding="utf-8")
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["palserver"]["exePath"] = str(server_exe)
        data["palserver"]["autoRestart"] = True
        path = write_settings_yaml(tmp_path, data)

        settings, _messages = read_file_as_settings(path, caplog)

        settings.validate_settings()
        assert settings.palserver.exePath == str(server_exe)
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

    def test_an_old_file_is_applied_rewritten_and_logged(self, tmp_path, caplog):
        path = write_settings_yaml(tmp_path, self.old_format())

        settings, messages = read_file_as_settings(path, caplog)

        # Applied through the new paths.
        assert settings.autoStart.enabled is False
        assert settings.autoStop.enabled is True
        assert settings.autoStop.stopDelay == 120
        assert settings.playerTracking.enabled is True
        assert settings.updateCheck.enabled is False
        assert settings.palserver.pollingRate == 2
        assert settings.logging.maxSize == "7 MB"

        # Rewritten in the current layout, preserving operator values.
        with open(path, encoding="utf-8") as handle:
            rewritten = yaml.safe_load(handle)
        assert "features" not in rewritten
        assert rewritten["autoStart"] == {"enabled": False}
        assert rewritten["playerTracking"] == {"enabled": True}
        assert rewritten["updateCheck"] == {"enabled": False}
        assert rewritten["autoStop"] == {"stopDelay": 120, "enabled": True}
        assert rewritten["palserver"]["port"] == 8211
        assert rewritten["logging"]["maxSize"] == "7 MB"

        # Every move is logged by old and new path.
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

    def test_a_partly_moved_file_only_moves_what_is_left(self, tmp_path, caplog):
        data = self.old_format()
        del data["features"]["autoStart"]
        path = write_settings_yaml(tmp_path, data)

        _settings, messages = read_file_as_settings(path, caplog)

        moved = [message for message in messages if message.startswith("moved: ")]
        assert not any("features.autoStart" in message for message in moved)
        assert any("features.autoStop" in message for message in moved)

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
