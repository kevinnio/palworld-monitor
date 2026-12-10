"""Tests for the one-shot release check in src/update_check.py."""

import logging
import threading
from types import SimpleNamespace

import pytest

from src.cli import apply_overrides, parse_args
from src.settings import Settings
from src.update_check import (
    RELEASES_API_TIMEOUT_SECONDS,
    UpdateNotice,
    check_for_update,
    fetch_latest_release,
    newer_release,
    releases_url,
)


class FakeResponse:
    """A `requests`-shaped response for tests without a network."""

    def __init__(self, *, data=None, error=None):
        self._data = data
        self._error = error

    def raise_for_status(self):
        if self._error is not None:
            raise self._error

    def json(self):
        return self._data


def release_json(
    tag, url="https://github.com/kevinnio/palworld-monitor/releases/tag/xyz"
):
    return {"tag_name": tag, "html_url": url}


def fake_get(data=None, error=None):
    """Return a `get` callable that records its call and serves a fixed response."""

    def get(url, timeout=None):
        get.calls.append(SimpleNamespace(url=url, timeout=timeout))
        return FakeResponse(data=data, error=error)

    get.calls = []
    return get


class TestNewerRelease:
    @pytest.mark.parametrize(
        "current, latest, expected",
        [
            ("v0.5.0", "v0.6.0", True),
            ("v0.5.0", "v0.5.0", False),
            ("v0.6.0", "v0.5.0", False),
            ("0.5.0", "0.6.0", True),
            ("v0.9.0", "v0.10.0", True),
            ("v0.5", "v0.5.0", False),
            ("v0.5.0", "v0.5", False),
            ("v0.6.0-rc.1", "v0.6.0", True),
            ("v0.6.0-rc.1", "v0.6.0-rc.2", True),
        ],
    )
    def test_semver_and_prerelease_comparisons(self, current, latest, expected):
        assert newer_release(current, latest) is expected

    @pytest.mark.parametrize(
        "current, latest",
        [
            ("abc123d", "v0.6.0"),
            ("dev", "v0.6.0"),
            ("0000000", "v0.6.0"),  # all-numeric short hash must not read as version 0
            ("v0.5.0junk", "v0.6.0"),
            ("v0.5..0", "v0.6.0"),
            ("v0.5.0-", "v0.6.0"),
            ("v0.5.0", "not-a-tag"),
            ("v0.5.0", ""),
            ("v0.5.0", None),
        ],
    )
    def test_unorderable_and_malformed_tags_are_never_flagged(self, current, latest):
        assert newer_release(current, latest) is False


class TestFetchLatestRelease:
    def test_fetches_tag_and_url_with_short_timeout(self):
        get = fake_get(data=release_json("v0.6.0"))
        tag, url = fetch_latest_release("kevinnio/palworld-monitor", get=get)
        assert (tag, url) == ("v0.6.0", release_json("v0.6.0")["html_url"])
        assert get.calls[0].url == releases_url("kevinnio/palworld-monitor")
        assert get.calls[0].timeout == RELEASES_API_TIMEOUT_SECONDS

    def test_network_or_http_failure_returns_no_release(self):
        for error in (
            ConnectionError("offline"),
            RuntimeError("429 Too Many Requests"),
        ):
            get = fake_get(error=error)
            assert fetch_latest_release("kevinnio/palworld-monitor", get=get) == (
                None,
                None,
            )

    @pytest.mark.parametrize(
        "payload",
        [
            ["not", "a", "release"],
            {"tag_name": 123, "html_url": "https://example.com"},
            {"tag_name": "v0.6.0"},
            {"tag_name": "   ", "html_url": "https://example.com"},
        ],
    )
    def test_malformed_payload_returns_no_release(self, payload):
        get = fake_get(data=payload)
        assert fetch_latest_release("kevinnio/palworld-monitor", get=get) == (
            None,
            None,
        )


class TestCheckForUpdate:
    def test_reports_a_newer_release(self):
        get = fake_get(data=release_json("v0.6.0"))
        notice = check_for_update(
            current_version="v0.5.0",
            repo="kevinnio/palworld-monitor",
            get=get,
        )
        assert notice == UpdateNotice(
            current="v0.5.0",
            latest="v0.6.0",
            url=release_json("v0.6.0")["html_url"],
        )
        assert len(get.calls) == 1

    @pytest.mark.parametrize("latest", ["v0.5.0", "v0.4.0"])
    def test_same_or_older_release_is_silent(self, latest):
        get = fake_get(data=release_json(latest))
        assert (
            check_for_update(
                current_version="v0.5.0",
                repo="kevinnio/palworld-monitor",
                get=get,
            )
            is None
        )

    def test_no_notice_without_a_repo(self):
        get = fake_get(data=release_json("v0.6.0"))
        assert check_for_update(current_version="v0.5.0", repo=None, get=get) is None
        assert get.calls == []

    def test_no_notice_without_a_running_version(self, monkeypatch):
        from src import update_check

        monkeypatch.setattr(update_check, "get_monitor_version", lambda: None)
        get = fake_get(data=release_json("v0.6.0"))
        assert check_for_update(repo="kevinnio/palworld-monitor", get=get) is None
        assert get.calls == []


class TestStartUpdateCheck:
    def test_logs_the_notice_on_a_background_thread(self, caplog, monkeypatch):
        from src import update_check

        def fake_check(repo=None):
            return UpdateNotice(
                current="v0.5.0",
                latest="v0.6.0",
                url="https://github.com/kevinnio/palworld-monitor/releases/tag/v0.6.0",
            )

        monkeypatch.setattr(update_check, "check_for_update", fake_check)
        monkeypatch.setattr(
            update_check, "get_release_repo", lambda: "kevinnio/palworld-monitor"
        )
        with caplog.at_level(logging.INFO):
            thread = update_check.start_update_check()
            thread.join(timeout=5)

        assert not thread.is_alive()
        assert "v0.5.0" in caplog.text
        assert "v0.6.0" in caplog.text

    def test_startup_is_not_blocked_by_the_request(self, monkeypatch):
        from src import update_check

        entered = threading.Event()
        unblock = threading.Event()

        def blocking_check(repo=None):
            entered.set()
            unblock.wait(timeout=5)

        monkeypatch.setattr(update_check, "check_for_update", blocking_check)
        monkeypatch.setattr(
            update_check, "get_release_repo", lambda: "kevinnio/palworld-monitor"
        )
        thread = update_check.start_update_check()
        assert entered.wait(timeout=5)
        # start_update_check already returned while the request is still blocked.
        assert not unblock.is_set()
        unblock.set()
        thread.join(timeout=5)

    def test_a_failing_check_never_raises_or_logs_a_traceback(
        self, monkeypatch, capsys
    ):
        from src import update_check

        def failing_check(repo=None):
            raise RuntimeError("should be swallowed")

        monkeypatch.setattr(update_check, "check_for_update", failing_check)
        monkeypatch.setattr(
            update_check, "get_release_repo", lambda: "kevinnio/palworld-monitor"
        )
        thread = update_check.start_update_check()
        thread.join(timeout=5)
        assert not thread.is_alive()

        # The exception is swallowed inside the thread: nothing reaches stderr.
        assert "Traceback" not in capsys.readouterr().err


class TestSettingsIntegration:
    def test_cli_flag_overrides_yaml_enabled(self, tmp_path):
        path = tmp_path / "settings.yaml"
        path.write_text("updateCheck:\n  enabled: true\n", encoding="utf-8")
        settings = Settings()
        settings.readSettings(str(path))
        apply_overrides(parse_args(["--no-update-check"]), settings)
        assert settings.updateCheck.enabled is False
