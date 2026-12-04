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


def release_json(tag, url="https://github.com/kevinnio/palworld-monitor/releases/tag/xyz"):
    return {"tag_name": tag, "html_url": url}


def fake_get(data=None, error=None):
    """Return a `get` callable that records its call and serves a fixed response."""

    def get(url, timeout=None):
        get.calls.append(SimpleNamespace(url=url, timeout=timeout))
        return FakeResponse(data=data, error=error)

    get.calls = []
    return get


class TestNewerRelease:
    def test_newer_release_is_flagged(self):
        assert newer_release("v0.5.0", "v0.6.0") is True

    def test_same_release_is_not_flagged(self):
        assert newer_release("v0.5.0", "v0.5.0") is False

    def test_older_release_is_not_flagged(self):
        assert newer_release("v0.6.0", "v0.5.0") is False

    @pytest.mark.parametrize("current", ["abc123d", "dev", ""])
    def test_unorderable_running_versions_are_not_flagged(self, current):
        # A short hash or anything without a leading version number cannot be
        # ordered against a release tag safely.
        assert newer_release(current, "v0.6.0") is False

    @pytest.mark.parametrize("latest", ["not-a-tag", "", None])
    def test_unparseable_latest_is_not_flagged(self, latest):
        assert newer_release("v0.5.0", latest) is False


class TestFetchLatestRelease:
    def test_returns_tag_and_url(self):
        get = fake_get(data=release_json("v0.6.0"))
        tag, url = fetch_latest_release("kevinnio/palworld-monitor", get=get)
        assert (tag, url) == ("v0.6.0", release_json("v0.6.0")["html_url"])

    def test_uses_a_short_timeout(self):
        get = fake_get(data=release_json("v0.6.0"))
        fetch_latest_release("kevinnio/palworld-monitor", get=get)
        assert get.calls[0].timeout == RELEASES_API_TIMEOUT_SECONDS

    def test_hits_the_public_releases_api(self):
        get = fake_get(data=release_json("v0.6.0"))
        fetch_latest_release("kevinnio/palworld-monitor", get=get)
        assert get.calls[0].url == releases_url("kevinnio/palworld-monitor")

    def test_offline_failure_returns_no_release(self):
        get = fake_get(error=ConnectionError("offline"))
        assert fetch_latest_release("kevinnio/palworld-monitor", get=get) == (None, None)

    def test_rate_limit_returns_no_release(self):
        error = Exception("429 Too Many Requests")
        get = fake_get(error=error)
        assert fetch_latest_release("kevinnio/palworld-monitor", get=get) == (None, None)

    def test_malformed_body_returns_no_release(self):
        get = fake_get(data=["not", "a", "release"])
        assert fetch_latest_release("kevinnio/palworld-monitor", get=get) == (None, None)

    def test_missing_url_means_no_notice(self):
        get = fake_get(data={"tag_name": "v0.6.0"})  # no html_url
        assert (
            check_for_update(
                current_version="v0.5.0",
                repo="kevinnio/palworld-monitor",
                get=get,
            )
            is None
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

    def test_no_notice_when_offline(self):
        get = fake_get(error=ConnectionError("offline"))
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

        done = threading.Event()

        def fake_check(repo=None):
            done.set()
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
            update_check.start_update_check()
            assert done.wait(timeout=5)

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
        update_check.start_update_check()
        assert entered.wait(timeout=5)
        # start_update_check already returned while the request is still blocked.
        assert not unblock.is_set()
        unblock.set()

    def test_a_failing_check_never_raises(self, monkeypatch):
        from src import update_check

        done = threading.Event()

        def failing_check(repo=None):
            done.set()
            raise RuntimeError("should be swallowed")

        monkeypatch.setattr(update_check, "check_for_update", failing_check)
        monkeypatch.setattr(
            update_check, "get_release_repo", lambda: "kevinnio/palworld-monitor"
        )
        update_check.start_update_check()
        assert done.wait(timeout=5)


class TestSettingsIntegration:
    def test_update_check_defaults_on(self):
        assert Settings().updateCheck is True

    def test_flag_disables_the_check(self):
        settings = Settings()
        apply_overrides(parse_args(["--no-update-check"]), settings)
        assert settings.updateCheck is False
