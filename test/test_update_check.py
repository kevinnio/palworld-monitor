"""Tests for the background release check in src/update_check.py."""

import logging
import threading
import time
from types import SimpleNamespace

import pytest

from src.cli import apply_overrides, parse_args
from src.settings import Settings
from src.update_check import (
    MAX_NOTES_CHARS,
    NOTES_TRUNCATED_MARKER,
    RELEASES_API_TIMEOUT_SECONDS,
    NOTE_HEADING,
    NOTE_ITEM,
    NOTE_TEXT,
    NoteBlock,
    ReleaseAsset,
    UpdateCheckWorker,
    UpdateNotice,
    parse_release_notes,
    release_assets,
    release_notes,
    check_for_update,
    fetch_latest_release,
    github_release_url,
    newer_release,
    releases_url,
    select_download,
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
    tag,
    url="https://github.com/kevinnio/palworld-monitor/releases/tag/xyz",
    body=None,
    assets=None,
):
    data = {"tag_name": tag, "html_url": url}
    if body is not None:
        data["body"] = body
    if assets is not None:
        data["assets"] = assets
    return data


def fake_get(data=None, error=None):
    """Return a `get` callable that records its call and serves a fixed response."""

    def get(url, timeout=None):
        get.calls.append(SimpleNamespace(url=url, timeout=timeout))
        return FakeResponse(data=data, error=error)

    get.calls = []
    return get


def notice(latest="v0.6.0", notes=""):
    return UpdateNotice(
        current="v0.5.0",
        latest=latest,
        url=f"https://github.com/kevinnio/palworld-monitor/releases/tag/{latest}",
        notes=parse_release_notes(notes),
    )


RELEASE_PAGE = "https://github.com/kevinnio/palworld-monitor/releases/tag/v0.7.0"
WINDOWS_EXE = ReleaseAsset(
    "palworld-monitor-windows.exe",
    "https://github.com/kevinnio/palworld-monitor/releases/download/v0.7.0/palworld-monitor-windows.exe",
)
LINUX_BIN = ReleaseAsset(
    "palworld-monitor-linux",
    "https://github.com/kevinnio/palworld-monitor/releases/download/v0.7.0/palworld-monitor-linux",
)


class TestNewerRelease:
    def test_newer_release_is_flagged(self):
        assert newer_release("v0.5.0", "v0.6.0") is True

    def test_same_release_is_not_flagged(self):
        assert newer_release("v0.5.0", "v0.5.0") is False

    def test_older_release_is_not_flagged(self):
        assert newer_release("v0.6.0", "v0.5.0") is False

    def test_optional_v_prefix(self):
        assert newer_release("0.5.0", "0.6.0") is True

    def test_multi_digit_components_compare_numerically(self):
        assert newer_release("v0.9.0", "v0.10.0") is True

    def test_zero_padding_is_equivalent(self):
        assert newer_release("v0.5", "v0.5.0") is False
        assert newer_release("v0.5.0", "v0.5") is False

    def test_stable_is_newer_than_a_prerelease_of_the_same_version(self):
        # v0.6.0-rc.1 < v0.6.0: the stable release is an upgrade.
        assert newer_release("v0.6.0-rc.1", "v0.6.0") is True

    def test_newer_prerelease_is_flagged(self):
        assert newer_release("v0.6.0-rc.1", "v0.6.0-rc.2") is True

    @pytest.mark.parametrize("current", ["abc123d", "0abcdef", "dev", "3f90d51"])
    def test_commit_hashes_and_non_versions_are_unorderable(self, current):
        assert newer_release(current, "v0.6.0") is False

    @pytest.mark.parametrize("current", ["0000000", "1234567", "fedcba0"])
    def test_all_numeric_hashes_are_not_versions(self, current):
        # A short hash can be all digits; it must never read as version 0.
        assert newer_release(current, "v0.6.0") is False

    @pytest.mark.parametrize("tag", ["v0.5.0junk", "v.5.0", "v0.5..0", "v0.5.0-"])
    def test_malformed_suffixes_are_rejected(self, tag):
        assert newer_release(tag, "v0.6.0") is False
        assert newer_release("v0.5.0", tag) is False

    @pytest.mark.parametrize("latest", ["not-a-tag", "", None])
    def test_unparseable_latest_is_not_flagged(self, latest):
        assert newer_release("v0.5.0", latest) is False


class TestReleaseNotes:
    def test_plain_body_is_kept(self):
        assert release_notes("Fixes\nand polish") == "Fixes\nand polish"

    @pytest.mark.parametrize("body", [None, 123, 4.5, {"nested": 1}, ["notes"]])
    def test_missing_or_non_string_body_is_empty(self, body):
        assert release_notes(body) == ""

    def test_windows_line_endings_are_normalised(self):
        assert release_notes("one\r\ntwo\rthree") == "one\ntwo\nthree"

    def test_whitespace_is_trimmed(self):
        assert release_notes("  \n notes \n ") == "notes"

    def test_long_body_is_cut_at_a_line_boundary_with_a_marker(self):
        body = "\n".join(f"line {number}" for number in range(2000))
        notes = release_notes(body)

        assert notes.endswith(NOTES_TRUNCATED_MARKER)
        assert len(notes) <= MAX_NOTES_CHARS + len(NOTES_TRUNCATED_MARKER)
        # The last kept line is whole: nothing is cut mid-line.
        kept = notes[: -len(NOTES_TRUNCATED_MARKER)].rstrip()
        assert kept.split("\n")[-1].startswith("line ")
        assert not kept.split("\n")[-1].endswith("line")

    def test_a_body_at_the_cap_is_untouched(self):
        body = "x" * MAX_NOTES_CHARS
        assert release_notes(body) == body

    def test_a_long_single_line_is_still_bounded(self):
        notes = release_notes("x" * (MAX_NOTES_CHARS * 2))
        assert notes.endswith(NOTES_TRUNCATED_MARKER)
        assert len(notes) <= MAX_NOTES_CHARS + len(NOTES_TRUNCATED_MARKER)


class TestParseReleaseNotes:
    """The light markdown subset, reduced to blocks; nothing becomes markup."""

    def kinds(self, notes):
        return [block.kind for block in parse_release_notes(notes)]

    @pytest.mark.parametrize("line", ["# Top", "## Middle", "### Small"])
    def test_headings_keep_their_text_as_a_heading_block(self, line):
        assert parse_release_notes(line) == (
            NoteBlock(NOTE_HEADING, line.split(" ", 1)[1]),
        )

    def test_a_heading_needs_a_space_after_the_hashes(self):
        assert parse_release_notes("###not a heading") == (
            NoteBlock(NOTE_TEXT, "###not a heading"),
        )

    @pytest.mark.parametrize("marker", ["*", "-", "+"])
    def test_item_markers_become_item_blocks(self, marker):
        assert parse_release_notes(f"{marker} one\n{marker} two") == (
            NoteBlock(NOTE_ITEM, "one"),
            NoteBlock(NOTE_ITEM, "two"),
        )

    def test_consecutive_items_stay_consecutive_blocks(self):
        blocks = parse_release_notes("Highlights:\n- one\n- two\n\n- three")
        assert blocks == (
            NoteBlock(NOTE_TEXT, "Highlights:"),
            NoteBlock(NOTE_ITEM, "one"),
            NoteBlock(NOTE_ITEM, "two"),
            NoteBlock(NOTE_ITEM, "three"),
        )

    def test_ordinary_lines_are_one_text_block_each(self):
        assert parse_release_notes("one\ntwo\n\nthree") == (
            NoteBlock(NOTE_TEXT, "one"),
            NoteBlock(NOTE_TEXT, "two"),
            NoteBlock(NOTE_TEXT, "three"),
        )

    def test_a_fenced_block_keeps_its_lines_without_the_fence(self):
        notes = "```\nfirst\n  second\n\nfourth\n```"
        assert parse_release_notes(notes) == (
            NoteBlock(NOTE_TEXT, "first\n  second\n\nfourth"),
        )

    def test_an_unterminated_fence_runs_to_the_end(self):
        assert parse_release_notes("```\nstill code") == (
            NoteBlock(NOTE_TEXT, "still code"),
        )

    def test_inline_markers_are_dropped(self):
        assert parse_release_notes("**bold** and *italic* and `code`") == (
            NoteBlock(NOTE_TEXT, "bold and italic and code"),
        )

    def test_underscore_markers_are_dropped_around_words(self):
        assert parse_release_notes("__bold__ and _italic_") == (
            NoteBlock(NOTE_TEXT, "bold and italic"),
        )

    def test_underscores_inside_a_word_are_text(self):
        assert parse_release_notes("a snake_case_name stays") == (
            NoteBlock(NOTE_TEXT, "a snake_case_name stays"),
        )

    def test_a_link_keeps_its_label(self):
        assert parse_release_notes("see [the notes](https://example.com/x)") == (
            NoteBlock(NOTE_TEXT, "see the notes"),
        )

    def test_a_bare_url_stays_text(self):
        assert parse_release_notes("https://example.com/release") == (
            NoteBlock(NOTE_TEXT, "https://example.com/release"),
        )

    def test_a_table_stays_literal_text(self):
        assert parse_release_notes("| a | b |\n| - | - |") == (
            NoteBlock(NOTE_TEXT, "| a | b |"),
            NoteBlock(NOTE_TEXT, "| - | - |"),
        )

    def test_an_html_tag_stays_literal_text(self):
        assert parse_release_notes("<b>not bold</b>") == (
            NoteBlock(NOTE_TEXT, "<b>not bold</b>"),
        )

    def test_an_image_stays_literal_text(self):
        assert parse_release_notes("![alt](image.png)") == (
            NoteBlock(NOTE_TEXT, "![alt](image.png)"),
        )

    def test_a_script_tag_is_text(self):
        assert parse_release_notes("<script>alert(1)</script>") == (
            NoteBlock(NOTE_TEXT, "<script>alert(1)</script>"),
        )

    @pytest.mark.parametrize("body", ["", "   ", "\n\n\n", None])
    def test_an_empty_body_has_no_blocks(self, body):
        assert parse_release_notes(body) == ()

    def test_a_long_line_is_kept_whole(self):
        line = "x" * 5000
        assert parse_release_notes(line) == (NoteBlock(NOTE_TEXT, line),)

    def test_the_block_kinds_are_the_documented_ones(self):
        blocks = parse_release_notes("# head\n- item\nplain")
        assert {block.kind for block in blocks} == {
            NOTE_HEADING,
            NOTE_ITEM,
            NOTE_TEXT,
        }


class TestGithubReleaseUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "https://github.com/kevinnio/palworld-monitor/releases/tag/v0.7.0",
            "https://github.com/owner/repo",
        ],
    )
    def test_github_https_urls_are_kept(self, url):
        assert github_release_url(url) == url

    @pytest.mark.parametrize(
        "url",
        [
            "http://github.com/owner/repo",
            "https://example.com/release",
            "https://github.com.evil.test/owner/repo",
            "https://github.com/owner/repo?x=1 2",
            "https://github.com/owner/<repo>",
            "",
            None,
            123,
        ],
    )
    def test_anything_else_has_no_link(self, url):
        assert github_release_url(url) is None


class TestReleaseAssets:
    def test_github_hosted_assets_are_kept_in_order(self):
        assets = release_assets(
            [
                {"name": WINDOWS_EXE.name, "browser_download_url": WINDOWS_EXE.url},
                {"name": LINUX_BIN.name, "browser_download_url": LINUX_BIN.url},
            ]
        )
        assert assets == (WINDOWS_EXE, LINUX_BIN)

    def test_a_non_github_download_url_is_dropped(self):
        assert (
            release_assets(
                [
                    {
                        "name": "palworld-monitor-windows.exe",
                        "browser_download_url": "https://example.com/palworld-monitor.exe",
                    }
                ]
            )
            == ()
        )

    @pytest.mark.parametrize(
        "entry",
        [
            {"name": "", "browser_download_url": WINDOWS_EXE.url},
            {"name": 123, "browser_download_url": WINDOWS_EXE.url},
            {"name": "missing-url"},
            "not-an-asset",
            None,
        ],
    )
    def test_malformed_entries_are_dropped(self, entry):
        assert release_assets([entry]) == ()

    @pytest.mark.parametrize("value", [None, {}, "assets", 3])
    def test_a_non_list_is_no_assets(self, value):
        assert release_assets(value) == ()


class TestSelectDownload:
    def test_windows_takes_the_exe(self):
        assert select_download(
            "v0.7.0", RELEASE_PAGE, (WINDOWS_EXE, LINUX_BIN), platform="win32"
        ) == (WINDOWS_EXE.url, "Download palworld-monitor-windows.exe")

    @pytest.mark.parametrize("platform", ["linux", "darwin", "freebsd"])
    def test_other_hosts_take_the_linux_binary(self, platform):
        assert select_download(
            "v0.7.0", RELEASE_PAGE, (WINDOWS_EXE, LINUX_BIN), platform=platform
        ) == (LINUX_BIN.url, "Download palworld-monitor-linux")

    def test_no_asset_falls_back_to_the_release_page(self):
        assert select_download("v0.7.0", RELEASE_PAGE, (), platform="linux") == (
            RELEASE_PAGE,
            "Download v0.7.0",
        )

    def test_windows_without_an_exe_falls_back_to_the_release_page(self):
        assert select_download(
            "v0.7.0", RELEASE_PAGE, (LINUX_BIN,), platform="win32"
        ) == (RELEASE_PAGE, "Download v0.7.0")

    def test_a_non_github_page_without_an_asset_is_no_download(self):
        assert select_download(
            "v0.7.0", "https://example.com/release", (), platform="linux"
        ) == (None, None)


class TestFetchLatestRelease:
    def test_returns_tag_url_and_notes(self):
        get = fake_get(data=release_json("v0.6.0", body="What changed"))
        release = fetch_latest_release("kevinnio/palworld-monitor", get=get)
        assert release.tag == "v0.6.0"
        assert release.url == release_json("v0.6.0")["html_url"]
        assert release.notes == "What changed"

    def test_missing_body_is_empty_notes(self):
        get = fake_get(data=release_json("v0.6.0"))
        release = fetch_latest_release("kevinnio/palworld-monitor", get=get)
        assert release.notes == ""

    def test_non_string_body_is_empty_notes(self):
        get = fake_get(data=release_json("v0.6.0", body={"nested": 1}))
        release = fetch_latest_release("kevinnio/palworld-monitor", get=get)
        assert release.notes == ""

    def test_assets_are_read_but_only_from_github(self):
        get = fake_get(
            data=release_json(
                "v0.6.0",
                assets=[
                    {"name": WINDOWS_EXE.name, "browser_download_url": WINDOWS_EXE.url},
                    {
                        "name": "elsewhere.exe",
                        "browser_download_url": "https://example.com/elsewhere.exe",
                    },
                ],
            )
        )
        release = fetch_latest_release("kevinnio/palworld-monitor", get=get)
        assert release.assets == (WINDOWS_EXE,)

    def test_a_release_without_assets_has_none(self):
        get = fake_get(data=release_json("v0.6.0"))
        release = fetch_latest_release("kevinnio/palworld-monitor", get=get)
        assert release.assets == ()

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
        assert fetch_latest_release("kevinnio/palworld-monitor", get=get) is None

    def test_rate_limit_returns_no_release(self):
        error = Exception("429 Too Many Requests")
        get = fake_get(error=error)
        assert fetch_latest_release("kevinnio/palworld-monitor", get=get) is None

    def test_malformed_body_returns_no_release(self):
        get = fake_get(data=["not", "a", "release"])
        assert fetch_latest_release("kevinnio/palworld-monitor", get=get) is None

    @pytest.mark.parametrize("tag", [123, 4.5, {"nested": 1}, ["v0.6.0"], None])
    def test_non_string_tag_name_is_rejected(self, tag):
        get = fake_get(data={"tag_name": tag, "html_url": "https://example.com"})
        assert fetch_latest_release("kevinnio/palworld-monitor", get=get) is None

    @pytest.mark.parametrize("url", [123, {"nested": 1}, ["https://example.com"], None])
    def test_non_string_url_is_rejected(self, url):
        get = fake_get(data={"tag_name": "v0.6.0", "html_url": url})
        assert fetch_latest_release("kevinnio/palworld-monitor", get=get) is None

    def test_blank_string_fields_are_rejected(self):
        get = fake_get(data={"tag_name": "   ", "html_url": "https://example.com"})
        assert fetch_latest_release("kevinnio/palworld-monitor", get=get) is None
        get = fake_get(data={"tag_name": "v0.6.0", "html_url": "  "})
        assert fetch_latest_release("kevinnio/palworld-monitor", get=get) is None

    def test_exactly_one_request_is_made_per_check(self):
        get = fake_get(data=release_json("v0.6.0"))
        check_for_update(
            current_version="v0.5.0",
            repo="kevinnio/palworld-monitor",
            get=get,
        )
        assert len(get.calls) == 1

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
    def test_reports_a_newer_release_with_its_notes(self):
        get = fake_get(data=release_json("v0.6.0", body="Fixes and polish"))
        result = check_for_update(
            current_version="v0.5.0",
            repo="kevinnio/palworld-monitor",
            get=get,
        )
        assert result == UpdateNotice(
            current="v0.5.0",
            latest="v0.6.0",
            url=release_json("v0.6.0")["html_url"],
            notes=(NoteBlock(NOTE_TEXT, "Fixes and polish"),),
            download_url=release_json("v0.6.0")["html_url"],
            download_label="Download v0.6.0",
        )

    def test_the_notice_carries_the_download_for_the_host(self):
        get = fake_get(
            data=release_json(
                "v0.6.0",
                assets=[
                    {"name": WINDOWS_EXE.name, "browser_download_url": WINDOWS_EXE.url},
                    {"name": LINUX_BIN.name, "browser_download_url": LINUX_BIN.url},
                ],
            )
        )
        result = check_for_update(
            current_version="v0.5.0",
            repo="kevinnio/palworld-monitor",
            get=get,
            platform="win32",
        )
        assert result.download_url == WINDOWS_EXE.url
        assert result.download_label == "Download palworld-monitor-windows.exe"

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


class TestUpdateCheckWorker:
    """The loop is driven by an injected check and a moment-long interval."""

    def _worker(self, settings, check, published=None, interval=0.01, **kwargs):
        published = published if published is not None else []
        worker = UpdateCheckWorker(
            settings,
            published.append,
            check=check,
            interval=interval,
            **kwargs,
        )
        return worker, published

    @staticmethod
    def _wait_until(predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()

    def test_checks_at_startup_and_again_after_the_interval(self, settings):
        calls = []

        def check():
            calls.append(1)

        worker, _ = self._worker(settings, check)
        worker.start()
        assert self._wait_until(lambda: len(calls) >= 3)
        worker.close(timeout=5)

        assert not worker.thread.is_alive()
        assert len(calls) >= 3

    def test_publishes_once_per_new_release_tag(self, settings, caplog):
        calls = []

        def check():
            calls.append(1)
            return notice("v0.6.0")

        worker, published = self._worker(settings, check)
        with caplog.at_level(logging.INFO):
            worker.start()
            assert self._wait_until(lambda: len(calls) >= 3)
            worker.close(timeout=5)

        assert len(published) == 1
        assert caplog.text.count("A newer monitor release is available") == 1

    def test_a_new_tag_publishes_again(self, settings):
        calls = []

        def check():
            calls.append(1)
            if len(calls) == 1:
                return notice("v0.6.0")
            return notice("v0.7.0")

        worker, published = self._worker(settings, check)
        worker.start()
        assert self._wait_until(lambda: len(published) == 2)
        worker.close(timeout=5)

        assert [item.latest for item in published] == ["v0.6.0", "v0.7.0"]

    def test_a_failed_check_keeps_the_last_notice(self, settings):
        calls = []

        def check():
            calls.append(1)
            if len(calls) == 1:
                return notice("v0.6.0")
            raise ConnectionError("offline")

        worker, published = self._worker(settings, check)
        worker.start()
        assert self._wait_until(lambda: len(calls) >= 3)
        worker.close(timeout=5)

        assert [item.latest for item in published] == ["v0.6.0"]
        assert worker.notice.latest == "v0.6.0"

    def test_an_up_to_date_tick_keeps_the_last_notice(self, settings):
        calls = []

        def check():
            calls.append(1)
            if len(calls) == 1:
                return notice("v0.6.0")
            return None

        worker, published = self._worker(settings, check)
        worker.start()
        assert self._wait_until(lambda: len(published) == 1)
        assert self._wait_until(lambda: len(calls) >= 3)
        worker.close(timeout=5)

        assert worker.notice.latest == "v0.6.0"

    def test_close_returns_promptly_while_a_check_is_in_flight(self, settings):
        entered = threading.Event()
        release = threading.Event()

        def check():
            entered.set()
            release.wait(10)

        worker, _ = self._worker(settings, check)
        worker.start()
        assert entered.wait(5)

        started = time.monotonic()
        worker.close(timeout=0.2)
        elapsed = time.monotonic() - started

        assert elapsed < 1.0
        release.set()
        worker.thread.join(5)
        assert not worker.thread.is_alive()

    def test_a_check_that_finishes_after_close_is_not_published(self, settings):
        entered = threading.Event()
        release = threading.Event()
        published = []

        def check():
            entered.set()
            release.wait(10)
            return notice("v0.6.0")

        worker = UpdateCheckWorker(
            settings, published.append, check=check, interval=0.01
        )
        worker.start()
        assert entered.wait(5)

        worker.close(timeout=0.2)
        release.set()
        worker.thread.join(5)

        assert published == []

    def test_a_raising_notice_handler_never_stops_the_loop(self, settings, monkeypatch):
        def handler(item):
            raise RuntimeError("dashboard is gone")

        calls = []
        worker = UpdateCheckWorker(
            settings,
            handler,
            check=lambda: calls.append(1) or notice("v0.6.0"),
            interval=0.01,
        )
        worker.start()
        assert self._wait_until(lambda: len(calls) >= 2)
        worker.close(timeout=5)

    def test_startup_is_not_blocked_by_the_request(self, settings):
        entered = threading.Event()
        unblock = threading.Event()

        def blocking_check():
            entered.set()
            unblock.wait(timeout=5)

        worker, _ = self._worker(settings, blocking_check)
        worker.start()
        assert entered.wait(5)
        # start() already returned while the request is still blocked.
        assert not unblock.is_set()
        unblock.set()
        worker.close(timeout=5)


class TestSettingsIntegration:
    def test_update_check_defaults_on_and_daily(self):
        settings = Settings()
        assert settings.updateCheck.enabled is True
        assert settings.updateCheck.checkInterval == 86400

    def test_the_interval_has_a_sixty_second_floor(self):
        settings = Settings()
        settings.updateCheck.checkInterval = 59
        errors = []
        settings.updateCheck.validate(errors)
        assert any("updateCheck.checkInterval" in error for error in errors)

        settings.updateCheck.checkInterval = 60
        errors = []
        settings.updateCheck.validate(errors)
        assert not any("updateCheck.checkInterval" in error for error in errors)

    def test_yaml_disables_the_check(self, tmp_path):
        path = tmp_path / "settings.yaml"
        path.write_text("updateCheck:\n  enabled: false\n", encoding="utf-8")
        settings = Settings()
        settings.readSettings(str(path))
        assert settings.updateCheck.enabled is False

    def test_yaml_sets_the_interval(self, tmp_path):
        path = tmp_path / "settings.yaml"
        path.write_text("updateCheck:\n  checkInterval: 3600\n", encoding="utf-8")
        settings = Settings()
        settings.readSettings(str(path))
        assert settings.updateCheck.checkInterval == 3600

    def test_flag_disables_the_check(self):
        settings = Settings()
        apply_overrides(parse_args(["--no-update-check"]), settings)
        assert settings.updateCheck.enabled is False

    def test_cli_flag_overrides_yaml_enabled(self, tmp_path):
        path = tmp_path / "settings.yaml"
        path.write_text("updateCheck:\n  enabled: true\n", encoding="utf-8")
        settings = Settings()
        settings.readSettings(str(path))
        apply_overrides(parse_args(["--no-update-check"]), settings)
        assert settings.updateCheck.enabled is False
