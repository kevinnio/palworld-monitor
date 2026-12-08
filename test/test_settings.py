"""
Tests for the Settings module.
"""

import copy
import logging
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager

import pytest
import yaml

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.settings import (
    DEFAULT_LOG_SETTINGS,
    DEFAULT_SETTINGS,
    IGNORED_KEY_MESSAGE_PREFIX,
    NESTED_KEY_MAPPING,
    Settings,
    parse_size,
)

EXAMPLE_SETTINGS_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "src", "settings.yaml.example")
)

# The keys `validate_settings` demands, so a test file reaches the point where it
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


def read_and_report(data, tmp_path, caplog):
    """Read *data* as a settings file, and return the warnings it produced."""
    path = write_settings_yaml(tmp_path, data)
    settings = Settings()
    with caplog.at_level(logging.WARNING):
        settings.readSettings(path)
    return settings, [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith(IGNORED_KEY_MESSAGE_PREFIX)
    ]


def lines_naming(lines, key_path):
    """The reported lines that name *key_path* exactly."""
    quoted = f"'{key_path}'"
    return [line for line in lines if quoted in line]


class TestSettings:
    """Test suite for Settings class."""

    @contextmanager
    def _temp_server_exe(self):
        """Create a temporary server executable file for testing.

        Yields:
            str: Path to the temporary server executable file.
        """
        with tempfile.NamedTemporaryFile(delete=False) as server_exe:
            server_exe_path = server_exe.name

        try:
            yield server_exe_path
        finally:
            os.unlink(server_exe_path)

    def test_default_settings(self):
        """Test that default settings enable expected behaviors."""
        settings = Settings()

        # Test behavior: settings can be accessed via dictionary interface
        assert settings["palworldServerPort"] == 8211

        # Test behavior: critical defaults enable server functionality
        assert settings.useWebServer is True  # Enables web interface
        assert settings.autoStart is True  # Enables auto-start feature
        assert settings.autoStop is True  # Enables auto-stop feature

        # Test behavior: security defaults are set
        assert settings.maxLoginAttempts == 5  # Prevents brute force
        assert settings.rateLimitEnabled is True  # Prevents abuse

    def test_getitem(self):
        """Test dictionary-like access to settings."""
        settings = Settings()
        assert settings["palworldServerPort"] == 8211

    def test_setitem(self):
        """Test setting values via dictionary-like access."""
        settings = Settings()
        settings["test_key"] = "test_value"
        assert settings["test_key"] == "test_value"
        assert settings.test_key == "test_value"

    def test_read_settings_from_file(self):
        """Test reading settings from a nested YAML file."""
        settings = Settings()

        # Create a temporary settings file with required settings in nested structure
        test_settings = {
            "palserver": {
                "port": 9999,
                "exePath": "/path/to/server.exe",
                "adminPassword": "admin123",
            },
            "web": {"username": "testuser", "password": "webpass123"},
            "security": {
                "sessionSecretKey": "test_secret_key_123456789012345678901234567890"
            },
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.safe_dump(test_settings, f)
            temp_path = f.name

        try:
            settings.readSettings(temp_path)
            assert settings.palworldServerPort == 9999
            assert settings.webUsername == "testuser"
        finally:
            os.unlink(temp_path)

    def test_read_settings_file_not_found(self):
        """Test handling of missing settings file."""
        settings = Settings()
        original_port = settings.palworldServerPort

        # Set required settings in the settings dict to avoid validation error
        settings["palworldServerExePath"] = "/path/to/server.exe"
        settings["palworldServerAdminPassword"] = "admin123"
        settings["webPassword"] = "webpass123"
        settings["sessionSecretKey"] = "test_secret_key_123456789012345678901234567890"

        # Should not raise an exception, just log
        settings.readSettings("nonexistent_file.yaml")

        # Settings should remain unchanged
        assert settings.palworldServerPort == original_port

    def test_read_settings_invalid_yaml(self):
        """Test handling of invalid YAML in settings file."""
        settings = Settings()
        original_port = settings.palworldServerPort

        # Set required settings in the settings dict to avoid validation error
        settings["palworldServerExePath"] = "/path/to/server.exe"
        settings["palworldServerAdminPassword"] = "admin123"
        settings["webPassword"] = "webpass123"
        settings["sessionSecretKey"] = "test_secret_key_123456789012345678901234567890"

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write("invalid: yaml: content: [")
            temp_path = f.name

        try:
            settings.readSettings(temp_path)
            # Settings should remain unchanged
            assert settings.palworldServerPort == original_port
        finally:
            os.unlink(temp_path)

    def test_read_settings_partial_update(self):
        """Test that reading settings only updates provided keys."""
        settings = Settings()
        original_port = settings.palworldServerPort

        # Include required settings in partial nested update
        test_settings = {
            "palserver": {
                "exePath": "/path/to/server.exe",
                "adminPassword": "admin123",
            },
            "web": {"password": "webpass123"},
            "security": {
                "sessionSecretKey": "test_secret_key_123456789012345678901234567890"
            },
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.safe_dump(test_settings, f)
            temp_path = f.name

        try:
            settings.readSettings(temp_path)
            assert (
                settings.palworldServerPort == original_port
            )  # Should remain unchanged
        finally:
            os.unlink(temp_path)

    def test_auto_generate_session_secret_when_missing(self):
        """Test that sessionSecretKey is auto-generated when missing from settings.yaml."""
        settings = Settings()

        # Create a temporary settings file without sessionSecretKey
        test_settings = {
            "palserver": {
                "exePath": "/path/to/server.exe",
                "adminPassword": "admin123",
            },
            "web": {"password": "webpass123"},
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.safe_dump(test_settings, f)
            temp_path = f.name

        try:
            settings.readSettings(temp_path)

            # Verify that a session secret key was generated
            assert settings.sessionSecretKey is not None
            assert isinstance(settings.sessionSecretKey, str)
            assert (
                len(settings.sessionSecretKey) == 64
            )  # secrets.token_hex(32) produces 64 hex chars
            # Verify it's a valid hex string
            int(settings.sessionSecretKey, 16)  # Should not raise ValueError

            # Verify the key was saved to the session_secret.key file
            session_key_file = os.path.join(
                os.path.dirname(temp_path), "session_secret.key"
            )
            assert os.path.exists(session_key_file)
            with open(session_key_file, "r") as f:
                saved_key = f.read().strip()
            assert saved_key == settings.sessionSecretKey
            assert len(saved_key) == 64
            # Clean up
            os.unlink(session_key_file)
        finally:
            os.unlink(temp_path)

    def test_auto_generate_session_secret_when_none(self):
        """Test that sessionSecretKey is auto-generated when explicitly set to None."""
        settings = Settings()

        # Create a temporary settings file with sessionSecretKey set to None
        test_settings = {
            "palserver": {
                "exePath": "/path/to/server.exe",
                "adminPassword": "admin123",
            },
            "web": {"password": "webpass123"},
            "security": {"sessionSecretKey": None},
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.safe_dump(test_settings, f)
            temp_path = f.name

        try:
            settings.readSettings(temp_path)

            # Verify that a session secret key was generated
            assert settings.sessionSecretKey is not None
            assert isinstance(settings.sessionSecretKey, str)
            assert len(settings.sessionSecretKey) == 64

            # Verify the key was saved to the session_secret.key file
            session_key_file = os.path.join(
                os.path.dirname(temp_path), "session_secret.key"
            )
            assert os.path.exists(session_key_file)
            with open(session_key_file, "r") as f:
                saved_key = f.read().strip()
            assert saved_key == settings.sessionSecretKey
            # Clean up
            os.unlink(session_key_file)
        finally:
            os.unlink(temp_path)

    def test_preserve_existing_session_secret(self):
        """Test that an existing sessionSecretKey is preserved."""
        settings = Settings()

        existing_secret = "existing_secret_key_123456789012345678901234567890123456789012345678901234567890"
        test_settings = {
            "palserver": {
                "exePath": "/path/to/server.exe",
                "adminPassword": "admin123",
            },
            "web": {"password": "webpass123"},
            "security": {"sessionSecretKey": existing_secret},
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.safe_dump(test_settings, f)
            temp_path = f.name

        try:
            settings.readSettings(temp_path)

            # Verify that the existing secret key was preserved
            assert settings.sessionSecretKey == existing_secret

            # Verify the file still has the original key
            with open(temp_path, "r") as f:
                saved_settings = yaml.safe_load(f)
            assert saved_settings["security"]["sessionSecretKey"] == existing_secret
        finally:
            os.unlink(temp_path)

    def test_validate_settings_success(self):
        """Test that validation passes when all mandatory settings are set and server path exists."""
        settings = Settings()

        with self._temp_server_exe() as server_exe_path:
            test_settings = {
                "palserver": {"exePath": server_exe_path, "adminPassword": "admin123"},
                "web": {"password": "webpass123"},
            }

            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".yaml", delete=False
            ) as f:
                yaml.safe_dump(test_settings, f)
                temp_path = f.name

            try:
                settings.readSettings(temp_path)
                # Validation should pass without raising an exception
                settings.validate_settings()
            finally:
                os.unlink(temp_path)

    def test_validate_settings_missing_palworld_server_exe_path(self):
        """Test that validation fails when palworldServerExePath is missing."""
        settings = Settings()

        test_settings = {
            "server": {"adminPassword": "admin123"},
            "web": {"password": "webpass123"},
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.safe_dump(test_settings, f)
            temp_path = f.name

        try:
            settings.readSettings(temp_path)
            with pytest.raises(ValueError, match="palworldServerExePath"):
                settings.validate_settings()
        finally:
            os.unlink(temp_path)

    def test_validate_settings_missing_admin_password(self):
        """Test that validation fails when palworldServerAdminPassword is missing."""
        settings = Settings()

        with self._temp_server_exe() as server_exe_path:
            test_settings = {
                "palserver": {"exePath": server_exe_path},
                "web": {"password": "webpass123"},
            }

            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".yaml", delete=False
            ) as f:
                yaml.safe_dump(test_settings, f)
                temp_path = f.name

            try:
                settings.readSettings(temp_path)
                with pytest.raises(
                    ValueError, match="palworldServerAdminPassword"
                ) as excinfo:
                    settings.validate_settings()
                # Isolated failure: the executable is present and valid.
                assert "palworldServerExePath" not in str(excinfo.value)
            finally:
                os.unlink(temp_path)

    def test_validate_settings_missing_web_password_when_web_server_enabled(self):
        """Test that validation fails when webPassword is missing and useWebServer is True."""
        settings = Settings()

        with self._temp_server_exe() as server_exe_path:
            test_settings = {
                "palserver": {
                    "exePath": server_exe_path,
                    "adminPassword": "admin123",
                },
                "web": {"enabled": True},
            }

            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".yaml", delete=False
            ) as f:
                yaml.safe_dump(test_settings, f)
                temp_path = f.name

            try:
                settings.readSettings(temp_path)
                with pytest.raises(ValueError, match="webPassword") as excinfo:
                    settings.validate_settings()
                # Isolated failure: everything else the app requires is valid.
                assert "palworldServerExePath" not in str(excinfo.value)
                assert "palworldServerAdminPassword" not in str(excinfo.value)
            finally:
                os.unlink(temp_path)

    def test_validate_settings_web_password_optional_when_web_server_disabled(self):
        """Test that validation passes when webPassword is missing but useWebServer is False."""
        settings = Settings()

        with self._temp_server_exe() as server_exe_path:
            test_settings = {
                "palserver": {"exePath": server_exe_path, "adminPassword": "admin123"},
                "web": {"enabled": False},
            }

            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".yaml", delete=False
            ) as f:
                yaml.safe_dump(test_settings, f)
                temp_path = f.name

            try:
                settings.readSettings(temp_path)
                # Validation should pass without raising an exception
                settings.validate_settings()
            finally:
                os.unlink(temp_path)

    def test_validate_settings_server_path_does_not_exist(self):
        """Test that validation fails when palworldServerExePath points to a non-existent file."""
        settings = Settings()

        test_settings = {
            "palserver": {
                "exePath": "/nonexistent/path/to/server.exe",
                "adminPassword": "admin123",
            },
            "web": {"password": "webpass123"},
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.safe_dump(test_settings, f)
            temp_path = f.name

        try:
            settings.readSettings(temp_path)
            with pytest.raises(
                ValueError, match="Palworld server executable does not exist"
            ):
                settings.validate_settings()
        finally:
            os.unlink(temp_path)

    def test_default_log_settings_bound_disk_usage(self):
        """Test that log defaults are append-and-rotate with bounded count and age."""
        settings = Settings()

        assert settings.logDir is None  # defaults to a logs folder next to the app
        assert settings.logRotate is True
        assert settings.logCompress is True
        assert settings.logBackupCount == 10
        assert settings.logRetentionDays == 30
        assert parse_size(settings.logMaxSize) >= 1024 * 1024

    def test_validate_settings_accepts_defaults_without_logging_section(self):
        """Test that a settings file with no logging section validates and keeps defaults."""
        settings = Settings()

        with self._temp_server_exe() as server_exe_path:
            test_settings = {
                "palserver": {"exePath": server_exe_path, "adminPassword": "admin123"},
                "web": {"password": "webpass123"},
            }

            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".yaml", delete=False
            ) as f:
                yaml.safe_dump(test_settings, f)
                temp_path = f.name

            try:
                settings.readSettings(temp_path)
                settings.validate_settings()
                assert parse_size(settings.logMaxSize) == 5 * 1024 * 1024
                assert settings.logBackupCount == 10
            finally:
                os.unlink(temp_path)

    def test_validate_settings_rejects_undersized_log_files(self):
        """Test that validation rejects a log file size that would rotate on every line."""
        settings = Settings()
        settings["logMaxSize"] = 12

        with pytest.raises(ValueError, match="logMaxSize"):
            settings.validate_settings()

    def test_validate_settings_rejects_non_numeric_log_sizes(self):
        """Test that validation rejects a log file size that is not a size."""
        settings = Settings()
        settings["logMaxSize"] = "five megabytes"

        with pytest.raises(ValueError, match="logMaxSize"):
            settings.validate_settings()

    def test_validate_settings_rejects_negative_log_counts(self):
        """Test that validation rejects negative backup count and retention days."""
        settings = Settings()
        settings["logBackupCount"] = -1
        settings["logRetentionDays"] = -5

        with pytest.raises(ValueError, match="logBackupCount"):
            settings.validate_settings()

        settings = Settings()
        settings["logRetentionDays"] = -5
        with pytest.raises(ValueError, match="logRetentionDays"):
            settings.validate_settings()

    def test_validate_settings_rejects_empty_log_dir(self):
        """Test that validation rejects an empty log directory instead of guessing one."""
        settings = Settings()
        settings["logDir"] = "   "

        with pytest.raises(ValueError, match="logDir"):
            settings.validate_settings()

    def test_validate_settings_rejects_log_dir_that_is_a_file(self):
        """Test that validation rejects a log directory pointing at an existing file."""
        settings = Settings()

        with tempfile.NamedTemporaryFile(mode="w", suffix=".log", delete=False) as f:
            f.write("I am a file, not a folder")
            not_a_dir = f.name

        try:
            settings["logDir"] = not_a_dir
            with pytest.raises(ValueError, match="logDir is not a directory"):
                settings.validate_settings()
        finally:
            os.unlink(not_a_dir)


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

    def test_the_shipped_default_is_five_megabytes(self):
        assert parse_size(DEFAULT_LOG_SETTINGS["logMaxSize"]) == 5 * 1024 * 1024


class TestDocumentedDefaults:
    """What the app starts with is what the documentation promises."""

    def test_documented_auto_stop_delay_is_the_code_default(self):
        """The code default is 600, matching the documentation.

        README.md:93 documents `autoStop.stopDelay` as "Seconds of an empty
        server before auto-stop (default `600`)", and src/settings.yaml.example:57
        ships `stopDelay: 600`. The default here is the same number, so an
        install that never writes the key gets the delay both documents promise.
        """
        assert DEFAULT_SETTINGS["autoStopDelay"] == 600
        assert Settings().autoStopDelay == 600

    def test_the_shipped_example_writes_the_documented_auto_stop_delay(self):
        with open(EXAMPLE_SETTINGS_PATH, encoding="utf-8") as handle:
            example = yaml.safe_load(handle)

        assert example["autoStop"]["stopDelay"] == DEFAULT_SETTINGS["autoStopDelay"]

    def test_the_first_run_wizard_writes_the_documented_auto_stop_delay(self):
        """The file a new install gets states the delay from one place.

        README.md:93 documents 600 and `src/settings.yaml.example` ships 600, and
        the first-run file is the one an install actually runs with. The wizard
        reads the number from `DEFAULT_SETTINGS` instead of repeating it, so the
        default and the file it writes cannot drift apart the way 120 and 600 did.
        """
        from src.setup_wizard import _default_config

        config = _default_config("/path/to/PalServer.exe", "admin123", "webpass123")

        assert config["autoStop"]["stopDelay"] == DEFAULT_SETTINGS["autoStopDelay"]
        assert config["autoStop"]["stopDelay"] == 600

    def test_the_first_run_wizard_writes_only_keys_the_app_reads(
        self, tmp_path, caplog
    ):
        """A settings file the app writes for the user is one it reads back whole."""
        from src.setup_wizard import _default_config

        config = _default_config("/path/to/PalServer.exe", "admin123", "webpass123")

        settings, lines = read_and_report(config, tmp_path, caplog)

        assert lines == []
        assert settings.logBackupCount == DEFAULT_LOG_SETTINGS["logBackupCount"]
        assert settings.logMaxSize == DEFAULT_LOG_SETTINGS["logMaxSize"]


class TestIgnoredSettingKeys:
    """A key the app does not read says so, by the name the user wrote."""

    def test_the_shipped_example_is_read_whole(self, tmp_path, caplog):
        copied = os.path.join(str(tmp_path), "settings.yaml")
        shutil.copyfile(EXAMPLE_SETTINGS_PATH, copied)
        with open(copied, encoding="utf-8") as handle:
            example = yaml.safe_load(handle)

        settings, lines = read_and_report(example, tmp_path, caplog)

        assert lines == []
        assert settings.palworldServerPort == example["palserver"]["port"]
        assert settings.autoStopDelay == example["autoStop"]["stopDelay"]

    def test_a_valid_settings_file_reports_nothing(self, tmp_path, caplog):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["features"] = {"autoStart": True, "autoStop": True, "playerTracking": True}
        data["logging"] = {"maxSize": "5 MB", "backupCount": 10}

        _settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines == []

    def test_a_known_setting_written_at_the_top_level_is_not_reported(
        self, tmp_path, caplog
    ):
        """`pollingRate: 3` beside the sections is a form the loader accepts."""
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["pollingRate"] = 3

        settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines == []
        assert settings.pollingRate == 3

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

    def test_a_wrong_case_or_separator_top_level_key_is_reported_with_suggestion(
        self, tmp_path, caplog
    ):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["auto_stop_delay"] = 300
        data["pollingrate"] = 10

        settings, lines = read_and_report(data, tmp_path, caplog)

        assert (
            lines_naming(lines, "auto_stop_delay")[0].count("autoStop.stopDelay") == 1
        )
        assert lines_naming(lines, "pollingrate")[0].count("palserver.pollingRate") == 1
        assert settings.autoStopDelay == DEFAULT_SETTINGS["autoStopDelay"]
        assert settings.pollingRate == DEFAULT_SETTINGS["pollingRate"]
        assert not hasattr(settings, "auto_stop_delay")
        assert not hasattr(settings, "pollingrate")

    def test_a_section_written_as_a_value_is_named(self, tmp_path, caplog):
        data = copy.deepcopy(REQUIRED_SETTINGS)
        data["logging"] = True

        _settings, lines = read_and_report(data, tmp_path, caplog)

        assert lines_naming(lines, "logging")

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
        assert settings.palworldServerExePath is None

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

            # The key the app cannot read is named, and everything real is used.
            assert lines_naming(
                [
                    record.getMessage()
                    for record in caplog.records
                    if record.getMessage().startswith(IGNORED_KEY_MESSAGE_PREFIX)
                ],
                "palserver.autoRestart",
            )
            settings.validate_settings()
            assert settings.palworldServerExePath == server_exe
            assert settings.autoStopDelay == DEFAULT_SETTINGS["autoStopDelay"]

    def test_every_documented_key_of_the_example_is_one_the_loader_accepts(self):
        """The example and the loader describe the same set of keys."""
        with open(EXAMPLE_SETTINGS_PATH, encoding="utf-8") as handle:
            example = yaml.safe_load(handle)

        accepted = {
            f"{section}.{key}"
            for section, keys in NESTED_KEY_MAPPING.items()
            for key in keys
        }

        written = {
            f"{section}.{key}"
            for section, values in example.items()
            if isinstance(values, dict)
            for key in values
        }

        assert written <= accepted
