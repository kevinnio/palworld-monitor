"""Unit tests for PalServer build detection and updates.

Detection is fixture-driven: the recorded mirror JSON, the app_info
transcript and the appmanifest are the shapes the real sources emit, and the
parsers are held to them. Applying is driven against a steamcmd stand-in
run under ``sys.executable``, so the tests work on every CI OS.
"""

import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.server_update import (
    APP_MANIFEST_NAME,
    STEAMCMD_INFO_URL,
    ServerUpdateMonitor,
    ServerUpdateStatus,
    VERDICT_INSTALLED_UNKNOWN,
    VERDICT_UPDATE_AVAILABLE,
    VERDICT_UNKNOWN,
    VERDICT_UP_TO_DATE,
    check_server_update,
    fetch_build_via_steamcmd,
    fetch_latest_build,
    install_has_manifest,
    parse_mirror_buildid,
    parse_mirror_download_bytes,
    parse_steamcmd_progress,
    parse_steamcmd_transcript,
    read_installed_build,
    resolve_download_total,
    resolve_update_install_dir,
    run_server_update,
    staged_download_bytes,
    update_verdict,
)

FIXTURES = Path(__file__).parent / "fixtures" / "server_update"
STEAMCMD_STANDIN = Path(__file__).parent / "fixtures" / "steamcmd" / "steamcmd.py"


def _mirror_payload():
    with open(FIXTURES / "mirror_info.json", encoding="utf-8") as handle:
        return json.load(handle)


class _FakeResponse:
    def __init__(self, payload=None, status_error=None):
        self._payload = payload
        self._status_error = status_error

    def raise_for_status(self):
        if self._status_error:
            raise self._status_error

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _get(payload=None, status_error=None, boom=False):
    def get(url, timeout=None):
        assert url == STEAMCMD_INFO_URL
        if boom:
            raise ConnectionError("offline")
        return _FakeResponse(payload, status_error)

    return get


# ----------------------------------------------------------------------
# Detection: the Steam mirror
# ----------------------------------------------------------------------


class TestMirrorBuildCheck:
    def test_the_recorded_response_yields_the_public_buildid(self):
        assert parse_mirror_buildid(_mirror_payload()) == 12004871

    @pytest.mark.parametrize(
        "payload",
        [None, {}, {"data": None}, {"data": {}}, {"data": {"2394010": {}}}],
    )
    def test_every_malformed_shape_is_unknown(self, payload):
        assert parse_mirror_buildid(payload) is None

    def test_a_non_numeric_buildid_is_unknown(self):
        payload = _mirror_payload()
        payload["data"]["2394010"]["depots"]["branches"]["public"]["buildid"] = "abc"
        assert parse_mirror_buildid(payload) is None

    def test_the_fetch_returns_the_mirror_buildid(self):
        assert fetch_latest_build(get=_get(_mirror_payload())) == 12004871

    def test_an_http_error_resolves_to_unknown(self):
        assert fetch_latest_build(get=_get(status_error=RuntimeError("500"))) is None

    def test_a_body_that_is_not_json_resolves_to_unknown(self):
        assert fetch_latest_build(get=_get()) is None

    def test_a_network_failure_resolves_to_unknown(self):
        assert fetch_latest_build(get=_get(boom=True)) is None


class TestMirrorDownloadTotal:
    def test_each_platforms_own_depot_gives_the_fresh_install_size(self):
        payload = _mirror_payload()
        assert parse_mirror_download_bytes(payload, "windows") == 4672921664
        assert parse_mirror_download_bytes(payload, "linux") == 4503130048

    def test_another_apps_shared_depot_is_not_counted(self):
        # Depot 1004 carries 24 MB but belongs to app 1007, not PalServer.
        assert parse_mirror_download_bytes(_mirror_payload(), "windows") == 4672921664

    @pytest.mark.parametrize(
        "payload, platform",
        [
            (None, "windows"),
            ({"data": {"2394010": {"depots": {}}}}, "windows"),
            (_mirror_payload(), "macos"),
        ],
    )
    def test_an_unknown_total_is_none_never_zero(self, payload, platform):
        assert parse_mirror_download_bytes(payload, platform) is None

    def test_the_check_carries_the_total_from_the_same_payload(self):
        status = check_server_update("", get=_get(_mirror_payload()))
        assert status.download_bytes == parse_mirror_download_bytes(_mirror_payload())

    def test_the_steamcmd_fallback_carries_no_total(self):
        with open(FIXTURES / "app_info.txt", encoding="utf-8") as handle:
            transcript = handle.read()
        run = lambda command, timeout: (0, transcript)  # noqa: E731
        status = check_server_update(
            "",
            steamcmd_path=str(STEAMCMD_STANDIN),
            get=_get(boom=True),
            run=run,
        )
        assert status.latest_build == 12004871
        assert status.download_bytes is None


# ----------------------------------------------------------------------
# Detection: the steamcmd fallback
# ----------------------------------------------------------------------


class TestSteamcmdBuildCheck:
    def test_the_recorded_transcript_yields_the_public_buildid(self):
        with open(FIXTURES / "app_info.txt", encoding="utf-8") as handle:
            text = handle.read()
        assert parse_steamcmd_transcript(text) == 12004871

    @pytest.mark.parametrize("text", ["", "garbage", None, "buildid 12345"])
    def test_transcripts_without_a_public_branch_are_unknown(self, text):
        assert parse_steamcmd_transcript(text) is None

    def test_a_successful_session_yields_the_buildid(self):
        with open(FIXTURES / "app_info.txt", encoding="utf-8") as handle:
            text = handle.read()
        run = lambda command, timeout: (0, text)  # noqa: E731
        assert fetch_build_via_steamcmd(str(STEAMCMD_STANDIN), run=run) == 12004871

    def test_a_failed_session_resolves_to_unknown(self):
        run = lambda command, timeout: (1, "")  # noqa: E731
        assert fetch_build_via_steamcmd(str(STEAMCMD_STANDIN), run=run) is None

    def test_an_unstartable_binary_resolves_to_unknown(self):
        def boom(command, timeout):
            raise OSError("no such file")

        assert fetch_build_via_steamcmd(str(STEAMCMD_STANDIN), run=boom) is None

    def test_a_missing_binary_never_runs_a_session(self):
        calls = []
        run = lambda command, timeout: calls.append(command) or (0, "")  # noqa: E731
        assert fetch_build_via_steamcmd("no-such-steamcmd", run=run) is None
        assert calls == []


# ----------------------------------------------------------------------
# Detection: the installed build
# ----------------------------------------------------------------------


def _install_steam_client_layout(tmp_path):
    """``<tmp>/steamapps/common/PalServer/PalServer.exe`` with a Steam install."""
    steamapps = tmp_path / "steamapps"
    (steamapps / "common" / "PalServer").mkdir(parents=True)
    exe = steamapps / "common" / "PalServer" / "PalServer.exe"
    exe.write_text("")
    shutil.copy(
        FIXTURES / "appmanifest_2394010.acf", steamapps / "appmanifest_2394010.acf"
    )
    return str(exe)


def _install_standalone_layout(tmp_path):
    """A standalone install: the manifest sits beside the server files."""
    (tmp_path / "PalServer").mkdir()
    exe = tmp_path / "PalServer" / "PalServer.exe"
    exe.write_text("")
    shutil.copy(
        FIXTURES / "appmanifest_2394010.acf",
        tmp_path / "PalServer" / "appmanifest_2394010.acf",
    )
    return str(exe)


def _install_lgsm_layout(tmp_path):
    """An LGSM instance: the manifest is under the instance's steamapps folder."""
    instance = tmp_path / "pwserver"
    instance.mkdir()
    script = instance / "pwserver"
    script.write_text("")
    (instance / "steamapps").mkdir()
    shutil.copy(
        FIXTURES / "appmanifest_2394010.acf",
        instance / "steamapps" / "appmanifest_2394010.acf",
    )
    return str(script)


def _install_lgsm_serverfiles_layout(tmp_path):
    """A real LGSM instance: the game files and manifest are under ``serverfiles``."""
    instance = tmp_path / "pwserver"
    instance.mkdir()
    script = instance / "pwserver"
    script.write_text("")
    (instance / "serverfiles" / "steamapps").mkdir(parents=True)
    shutil.copy(
        FIXTURES / "appmanifest_2394010.acf",
        instance / "serverfiles" / "steamapps" / "appmanifest_2394010.acf",
    )
    return str(script)


class TestInstalledBuild:
    def test_a_steam_client_install_reads_the_manifest_two_levels_up(self, tmp_path):
        exe = _install_steam_client_layout(tmp_path)
        assert read_installed_build(exe) == 11823001

    def test_a_standalone_install_reads_the_manifest_beside_the_files(self, tmp_path):
        exe = _install_standalone_layout(tmp_path)
        assert read_installed_build(exe) == 11823001

    def test_an_lgsm_instance_reads_its_steamapps_manifest(self, tmp_path):
        script = _install_lgsm_layout(tmp_path)
        assert read_installed_build(script) == 11823001

    def test_an_unreadable_manifest_is_unknown_never_up_to_date(self, tmp_path):
        exe = tmp_path / "PalServer.exe"
        exe.write_text("")
        assert read_installed_build(str(exe)) is None

    def test_an_empty_path_is_unknown(self):
        assert read_installed_build("") is None

    def test_a_configured_install_dir_wins_over_the_executable_own_neighbourhood(
        self, tmp_path
    ):
        exe = _install_steam_client_layout(tmp_path)  # a manifest two levels up
        configured = tmp_path / "chosen" / "install"
        (configured / "steamapps").mkdir(parents=True)
        (configured / "steamapps" / APP_MANIFEST_NAME).write_text(
            '"AppState"\n{\n\t"buildid"\t\t"12004871"\n}\n', encoding="utf-8"
        )

        assert read_installed_build(exe, str(configured)) == 12004871

    def test_an_unconfigured_install_dir_changes_nothing(self, tmp_path):
        exe = _install_steam_client_layout(tmp_path)

        assert read_installed_build(exe, None) == 11823001
        assert read_installed_build(exe, "   ") == 11823001


# ----------------------------------------------------------------------
# The verdict and the whole check
# ----------------------------------------------------------------------


class TestVerdict:
    def test_an_older_installed_build_offers_an_update(self):
        assert update_verdict(11823001, 12004871) == VERDICT_UPDATE_AVAILABLE

    def test_an_equal_or_newer_installed_build_is_up_to_date(self):
        assert update_verdict(12004871, 12004871) == VERDICT_UP_TO_DATE
        assert update_verdict(12004872, 12004871) == VERDICT_UP_TO_DATE

    def test_an_unknown_installed_build_with_a_known_latest_is_offerable(self):
        assert update_verdict(None, 12004871) == VERDICT_INSTALLED_UNKNOWN

    def test_no_latest_build_at_all_stays_unknown(self):
        assert update_verdict(11823001, None) == VERDICT_UNKNOWN
        assert update_verdict(None, None) == VERDICT_UNKNOWN

    def test_only_a_newer_or_unreadable_installed_build_offers_an_update(self):
        up_to_date = ServerUpdateStatus(12004871, 12004871, verdict=VERDICT_UP_TO_DATE)
        unknown = ServerUpdateStatus(None, None, verdict=VERDICT_UNKNOWN)
        failed = ServerUpdateStatus(11823001, None, check_failed=True)
        available = ServerUpdateStatus(
            11823001, 12004871, verdict=VERDICT_UPDATE_AVAILABLE
        )
        unreadable = ServerUpdateStatus(
            None, 12004871, verdict=VERDICT_INSTALLED_UNKNOWN
        )
        assert not up_to_date.offer_update
        assert not unknown.offer_update
        assert not failed.offer_update
        assert available.offer_update
        assert unreadable.offer_update


class TestCheckServerUpdate:
    def test_the_mirror_answer_never_reaches_steamcmd(self):
        runs = []
        run = lambda command, timeout: runs.append(command) or (0, "")  # noqa: E731
        status = check_server_update(
            "", steamcmd_path="steamcmd", get=_get(_mirror_payload()), run=run
        )
        assert status.latest_build == 12004871
        assert not status.check_failed
        assert runs == []

    def test_steamcmd_is_the_fallback_when_the_mirror_fails(self, tmp_path):
        exe = _install_steam_client_layout(tmp_path)
        with open(FIXTURES / "app_info.txt", encoding="utf-8") as handle:
            transcript = handle.read()
        runs = []

        def run(command, timeout):
            runs.append(command)
            return 0, transcript

        status = check_server_update(
            exe,
            steamcmd_path=str(STEAMCMD_STANDIN),
            get=_get(boom=True),
            run=run,
        )
        assert status.latest_build == 12004871
        assert status.installed_build == 11823001
        assert status.verdict == VERDICT_UPDATE_AVAILABLE
        assert not status.check_failed
        assert "+app_info_print" in runs[0]

    def test_an_empty_steamcmd_path_means_no_fallback(self):
        status = check_server_update("", steamcmd_path="", get=_get(boom=True))
        assert status.latest_build is None
        assert status.check_failed

    def test_every_source_failing_is_a_failed_check(self):
        status = check_server_update("", get=_get(boom=True))
        assert status.check_failed
        assert status.verdict == VERDICT_UNKNOWN


# ----------------------------------------------------------------------
# Progress parsing
# ----------------------------------------------------------------------


class TestProgressParsing:
    def test_a_percentage_line_with_byte_counts_is_a_download(self):
        record = parse_steamcmd_progress("Progress: 12.3% ( 100 MB / 1000 MB )")
        assert record is not None
        assert record.phase == "downloading"
        assert record.percent == pytest.approx(12.3)
        assert record.bytes_done == 100 * 1024 * 1024
        assert record.bytes_total == 1000 * 1024 * 1024

    def test_a_bare_percentage_is_a_download_without_bytes(self):
        record = parse_steamcmd_progress("Progress: 42%")
        assert record.phase == "downloading"
        assert record.percent == pytest.approx(42.0)
        assert record.bytes_done is None

    def test_a_verifying_line_is_a_validation(self):
        record = parse_steamcmd_progress("Verifying PalServer unpack files")
        assert record.phase == "validating"
        assert record.percent is None

    def test_an_update_state_line_carries_the_percentage_and_raw_bytes(self):
        record = parse_steamcmd_progress(
            "Update state (0x61) downloading, progress: 69.48 (3554921851 / 5116137685)"
        )
        assert record is not None
        assert record.phase == "downloading"
        assert record.percent == pytest.approx(69.48)
        assert record.bytes_done == 3554921851  # raw bytes, no unit
        assert record.bytes_total == 5116137685

    @pytest.mark.parametrize(
        "line", ["", "Success! App '2394010' fully installed.", None, "12% of x"]
    )
    def test_everything_else_is_not_progress(self, line):
        assert parse_steamcmd_progress(line) is None


# ----------------------------------------------------------------------
# Progress from the staged download folder
# ----------------------------------------------------------------------


class TestStagedDownload:
    def _run(self, tmp_path, monkeypatch, marker, **kwargs):
        monkeypatch.chdir(tmp_path)
        (tmp_path / marker).touch()
        records = []
        kwargs.setdefault("poll_interval", 0.02)
        ok, error = run_server_update(
            str(STEAMCMD_STANDIN),
            str(tmp_path),
            launcher=[sys.executable, str(STEAMCMD_STANDIN)],
            progress=records.append,
            **kwargs,
        )
        return ok, error, records

    def test_staged_files_alone_yield_a_determinate_percentage(
        self, tmp_path, monkeypatch
    ):
        # The stand-in prints no progress line at all: only the staged folder
        # tells the monitor anything, which is what a real steamcmd looks like.
        ok, error, records = self._run(
            tmp_path, monkeypatch, "stage-update", download_total=1_000_000
        )
        assert ok is True
        assert error is None
        downloading = [record for record in records if record.phase == "downloading"]
        assert downloading
        percents = [record.percent for record in downloading]
        assert all(percent is not None for percent in percents)
        assert 0 < max(percents) < 100  # never claims the commit
        assert all(record.bytes_total == 1_000_000 for record in downloading)
        assert max(record.bytes_done for record in downloading) <= 300_000
        assert all(record.elapsed_seconds is not None for record in downloading)

    def test_without_a_total_the_staged_download_is_indeterminate(
        self, tmp_path, monkeypatch
    ):
        ok, _error, records = self._run(tmp_path, monkeypatch, "stage-update")
        assert ok is True
        downloading = [record for record in records if record.phase == "downloading"]
        assert downloading
        assert all(record.percent is None for record in downloading)
        assert all(record.bytes_total is None for record in downloading)
        assert max(record.bytes_done for record in downloading) > 0
        assert all(record.elapsed_seconds is not None for record in downloading)

    def test_a_stalled_staged_download_keeps_reporting_and_stays_incomplete(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "stage-gate-update").touch()
        records = []
        done = threading.Event()

        def runner():
            run_server_update(
                str(STEAMCMD_STANDIN),
                str(tmp_path),
                launcher=[sys.executable, str(STEAMCMD_STANDIN)],
                progress=records.append,
                download_total=1_000_000,
                poll_interval=0.02,
                heartbeat=0.05,
            )
            done.set()

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while len(records) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)

        stalled = list(records)
        assert len(stalled) >= 3, "a stalled download stopped reporting"
        assert all(record.percent is not None for record in stalled)
        assert all(record.percent < 100 for record in stalled)
        assert all(record.bytes_done == 100_000 for record in stalled)

        (tmp_path / "release").touch()
        done.wait(timeout=10)
        assert done.is_set(), "the stalled run did not finish after release"
        assert not any(record.percent == 100 for record in records)

    def test_the_staging_folder_is_measured_and_absence_is_not_zero(self, tmp_path):
        missing = tmp_path / "steamapps" / "downloading" / "2394010"
        assert staged_download_bytes(str(missing)) is None

        nested = missing / "nested"
        nested.mkdir(parents=True)
        (nested / "chunk").write_bytes(b"x" * 1234)
        (missing / "chunk").write_bytes(b"y" * 66)
        assert staged_download_bytes(str(missing)) == 1300

    def test_a_fresh_install_total_is_used_only_without_a_manifest(self, tmp_path):
        install = tmp_path / "install"
        install.mkdir()
        assert resolve_download_total(str(install), known_full_total=10) == 10

        (install / "steamapps").mkdir()
        (install / "steamapps" / APP_MANIFEST_NAME).write_text(
            '"buildid" "1"\n', encoding="utf-8"
        )
        assert install_has_manifest(str(install))
        # An update into an existing install transfers only changed chunks,
        # so the fresh-install size cannot be the total.
        assert resolve_download_total(str(install), known_full_total=10) is None
        # An explicit total still wins: that caller knows the transfer size.
        assert (
            resolve_download_total(str(install), download_total=7, known_full_total=10)
            == 7
        )


# ----------------------------------------------------------------------
# The install directory steamcmd runs against
# ----------------------------------------------------------------------


class TestInstallDirectory:
    """The folder handed to ``+force_install_dir``: the one holding PalServer.

    SteamCMD writes the app's files directly into that folder, so pointing at a
    parent (the old behaviour for a Steam-client install) would put a second
    copy of the server beside the live one.
    """

    def test_a_steam_client_install_points_at_the_exe_own_folder(self, tmp_path):
        exe = _install_steam_client_layout(tmp_path)
        expected = str(tmp_path / "steamapps" / "common" / "PalServer")
        assert resolve_update_install_dir(exe) == expected

    def test_a_standalone_install_points_at_its_own_directory(self, tmp_path):
        exe = _install_standalone_layout(tmp_path)
        assert resolve_update_install_dir(exe) == str(tmp_path / "PalServer")

    def test_an_lgsm_instance_points_at_its_serverfiles_folder(self, tmp_path):
        script = _install_lgsm_serverfiles_layout(tmp_path)
        assert resolve_update_install_dir(script, use_lgsm=True) == str(
            tmp_path / "pwserver" / "serverfiles"
        )

    def test_an_empty_path_resolves_to_nothing(self):
        assert resolve_update_install_dir("") == ""

    def test_every_layout_recognises_its_existing_manifest(self, tmp_path):
        """An existing install has a manifest the folder search can find.

        A manifest that lives outside the resolved folder — the Steam-client
        install's, in the parent ``steamapps`` — still marks the install as an
        existing one, so the fresh-install total never becomes its progress
        denominator.
        """
        steam_client = resolve_update_install_dir(
            _install_steam_client_layout(tmp_path)
        )
        assert install_has_manifest(steam_client)
        assert resolve_download_total(steam_client, known_full_total=10) is None

        standalone_dir = tmp_path / "standalone"
        standalone_dir.mkdir()
        (standalone_dir / APP_MANIFEST_NAME).write_text(
            '"buildid" "1"\n', encoding="utf-8"
        )
        assert install_has_manifest(str(standalone_dir))
        assert resolve_download_total(str(standalone_dir), known_full_total=10) is None

        lgsm_dir = tmp_path / "lgsm" / "pwserver"
        (lgsm_dir / "serverfiles" / "steamapps").mkdir(parents=True)
        (lgsm_dir / "serverfiles" / "steamapps" / APP_MANIFEST_NAME).write_text(
            '"buildid" "1"\n', encoding="utf-8"
        )
        serverfiles = resolve_update_install_dir(
            str(lgsm_dir / "pwserver"), use_lgsm=True
        )
        assert install_has_manifest(serverfiles)
        assert resolve_download_total(serverfiles, known_full_total=10) is None

    def test_a_folder_with_no_manifest_anywhere_is_a_fresh_install(self, tmp_path):
        fresh = tmp_path / "fresh"
        fresh.mkdir()
        assert not install_has_manifest(str(fresh))
        assert resolve_download_total(str(fresh), known_full_total=10) == 10


# ----------------------------------------------------------------------
# Applying, against the steamcmd stand-in
# ----------------------------------------------------------------------


def _standin(*markers, cwd=None):
    """Run the stand-in with its markers created in a working directory."""
    import tempfile

    working = cwd or tempfile.mkdtemp()
    for marker in markers:
        Path(working, marker).touch()

    def runner(steamcmd_path, install_dir, **kwargs):
        return run_server_update(steamcmd_path, install_dir, **kwargs)

    return runner, working


class TestRunServerUpdate:
    def test_a_clean_run_reports_ok_and_streams_progress(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        records = []
        ok, error = run_server_update(
            str(STEAMCMD_STANDIN),
            str(tmp_path),
            launcher=[sys.executable, str(STEAMCMD_STANDIN)],
            progress=records.append,
        )
        assert ok is True
        assert error is None
        phases = [record.phase for record in records]
        assert "validating" in phases
        assert "downloading" in phases
        assert 50.0 in [record.percent for record in records]
        # The stand-in logged the arguments it was invoked with.
        argv = (tmp_path / "argv").read_text(encoding="utf-8")
        assert "+force_install_dir" in argv
        assert "2394010" in argv
        # SteamCMD's exit codes are not trusted: the run is passed the
        # headless flags, and success is confirmed by its output.
        assert "@ShutdownOnFailedCommand" in argv
        assert "@NoPromptForPassword" in argv

    def test_a_validation_attempt_passes_validate_to_the_binary(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        ok, _error = run_server_update(
            str(STEAMCMD_STANDIN),
            str(tmp_path),
            validate=True,
            launcher=[sys.executable, str(STEAMCMD_STANDIN)],
        )
        assert ok is True
        assert "validate" in (tmp_path / "argv").read_text(encoding="utf-8")

    def test_a_nonzero_exit_is_a_reported_failure(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "fail-update").touch()
        ok, error = run_server_update(
            str(STEAMCMD_STANDIN),
            str(tmp_path),
            launcher=[sys.executable, str(STEAMCMD_STANDIN)],
        )
        assert ok is False
        assert "code 1" in error

    def test_a_quiet_run_is_a_failure_because_nothing_confirmed_it(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "silent-update").touch()
        records = []
        ok, error = run_server_update(
            str(STEAMCMD_STANDIN),
            str(tmp_path),
            launcher=[sys.executable, str(STEAMCMD_STANDIN)],
            progress=records.append,
        )
        assert ok is False
        assert "did not confirm" in error
        assert records == []

    def test_a_clean_exit_without_a_success_line_is_a_failure(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "silent-update").touch()
        ok, error = run_server_update(
            str(STEAMCMD_STANDIN),
            str(tmp_path),
            launcher=[sys.executable, str(STEAMCMD_STANDIN)],
        )
        # Exit code 0 is not the confirmation; the success line is.
        assert ok is False
        assert "did not confirm" in error

    def test_a_full_install_volume_is_named_from_steamcmd_codes(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "fail-disk-update").touch()
        ok, error = run_server_update(
            str(STEAMCMD_STANDIN),
            str(tmp_path),
            launcher=[sys.executable, str(STEAMCMD_STANDIN)],
        )
        assert ok is False
        assert "install volume ran out of room" in error
        assert "0x202" in error

    def test_consecutive_identical_progress_lines_are_dropped(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "repeat-update").touch()
        records = []
        ok, error = run_server_update(
            str(STEAMCMD_STANDIN),
            str(tmp_path),
            launcher=[sys.executable, str(STEAMCMD_STANDIN)],
            progress=records.append,
        )
        assert ok is True
        assert error is None
        # Three identical ``Update state`` lines arrive as one record.
        assert len(records) == 1
        assert records[0].percent == 69.48
        assert records[0].bytes_done == 3554921851
        assert records[0].bytes_total == 5116137685

    def test_a_stalled_download_keeps_reporting_until_released(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "gate-update").touch()
        records = []
        done = threading.Event()

        def runner():
            run_server_update(
                str(STEAMCMD_STANDIN),
                str(tmp_path),
                launcher=[sys.executable, str(STEAMCMD_STANDIN)],
                progress=records.append,
            )
            done.set()

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        import time as _time

        deadline = _time.monotonic() + 10
        while not records and _time.monotonic() < deadline:
            _time.sleep(0.05)
        # The stalled run reported before it parked on the gate.
        assert any(record.phase == "downloading" for record in records)
        (tmp_path / "release").touch()
        done.wait(timeout=10)
        assert done.is_set(), "the stalled run did not finish after release"

    def test_a_console_line_claiming_100_percent_is_capped_and_the_failure_stands(
        self, tmp_path, monkeypatch
    ):
        """100 is the commit, and only the success line may say it arrived."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "over-report-update").touch()
        records = []
        ok, error = run_server_update(
            str(STEAMCMD_STANDIN),
            str(tmp_path),
            launcher=[sys.executable, str(STEAMCMD_STANDIN)],
            progress=records.append,
        )
        assert ok is False
        assert "code 1" in error
        assert records, "the console line was never reported"
        assert all(record.percent < 100 for record in records)
        assert records[-1].percent == pytest.approx(99.9)

    def test_a_missing_binary_is_a_reported_failure(self, tmp_path):
        ok, error = run_server_update(
            "no-such-steamcmd",
            str(tmp_path),
            launcher=[sys.executable, str(STEAMCMD_STANDIN)],
        )
        assert ok is False
        assert "not found" in error


# ----------------------------------------------------------------------
# The background poller
# ----------------------------------------------------------------------


def _monitor_settings(check_interval=60):
    return SimpleNamespace(
        palserver=SimpleNamespace(exePath=""),
        serverUpdate=SimpleNamespace(
            checkInterval=check_interval, steamcmdPath="", installDir=""
        ),
    )


class TestUpdateMonitor:
    def test_check_now_reports_the_check_it_ran(self):
        reports = []
        monitor = ServerUpdateMonitor(
            _monitor_settings(),
            reports.append,
            get=_get(_mirror_payload()),
        )
        status = monitor.check_now()
        assert status.latest_build == 12004871
        assert reports == [status]

    def test_check_now_reads_the_installed_build_from_the_install_dir(self, tmp_path):
        configured = tmp_path / "chosen" / "install"
        (configured / "steamapps").mkdir(parents=True)
        (configured / "steamapps" / APP_MANIFEST_NAME).write_text(
            '"buildid"\t\t"12004871"\n', encoding="utf-8"
        )
        settings = _monitor_settings()
        settings.palserver.exePath = str(tmp_path / "elsewhere" / "PalServer.exe")
        settings.serverUpdate.installDir = str(configured)

        status = ServerUpdateMonitor(
            settings, lambda _status: None, get=_get(_mirror_payload())
        ).check_now()

        assert status.installed_build == 12004871
        assert status.verdict == VERDICT_UP_TO_DATE

    def test_a_running_loop_reports_and_stops_on_command(self):
        reports = []
        monitor = ServerUpdateMonitor(
            _monitor_settings(check_interval=1),
            reports.append,
            get=_get(_mirror_payload()),
        )
        monitor.start()
        deadline = time.monotonic() + 10
        while not reports and time.monotonic() < deadline:
            time.sleep(0.05)
        monitor.stop()
        monitor.thread.join(timeout=5)
        assert reports
        assert reports[0].latest_build == 12004871
        assert not monitor.thread.is_alive()

    def test_start_server_update_monitor_starts_a_daemon_thread(self):
        from src.server_update import start_server_update_monitor

        monitor = start_server_update_monitor(
            _monitor_settings(check_interval=1),
            lambda status: None,
            get=_get(_mirror_payload()),
        )
        try:
            assert monitor.thread.daemon
            assert monitor.thread.is_alive()
        finally:
            monitor.stop()
            monitor.thread.join(timeout=5)

    def test_stop_ends_an_in_flight_check_and_joins_the_thread(
        self, tmp_path, monkeypatch
    ):
        """A build check must not outlive the monitor or report after it."""
        monkeypatch.chdir(tmp_path)
        settings = _monitor_settings(check_interval=1)
        settings.serverUpdate.steamcmdPath = str(STEAMCMD_STANDIN)
        started = threading.Event()
        children = []

        def blocking_session(command, timeout, on_process=None):
            # Stands in for a steamcmd app_info_print that waits on Steam.
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"]
            )
            children.append(process)
            if on_process is not None:
                on_process(process)
            started.set()
            process.wait()
            return 0, ""

        monkeypatch.setattr("src.server_update._run_steamcmd_info", blocking_session)
        reports = []
        monitor = ServerUpdateMonitor(settings, reports.append, get=_get(boom=True))
        try:
            monitor.start()
            assert started.wait(10), "the check never reached steamcmd"

            began = time.monotonic()
            monitor.stop()
            assert time.monotonic() - began < 10, "stop() waited out the session"
            assert not monitor.thread.is_alive()
            # The session was killed, not abandoned, and its result was not
            # reported into the closing controller.
            assert children and children[0].poll() is not None
            assert reports == []
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait()
            monitor.stop()
