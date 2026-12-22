"""PalServer build detection and updates through Steam.

Palworld clients will not join a server on an older build, so the monitor
watches for upgrades: the newest build comes from Steam's build mirror first
(``api.steamcmd.net``), with a configured ``steamcmd`` binary as the fallback,
and the installed build is read from the Steam appmanifest next to the server
files. Applying an update runs ``steamcmd +app_update`` against the install
directory — one code path for native, Steam-client and LinuxGSM installs —
with progress parsed from steamcmd's own output.

The install directory handed to ``+force_install_dir`` is the folder that
already holds ``PalServer.exe``/``PalServer.sh``, never one of its parents:
SteamCMD writes an app's files directly into that folder, which is why every
Palworld guide's result is ``<dir>/PalServer.sh``. A Steam-client install
therefore resolves to ``steamapps\\common\\PalServer`` (the exe's own folder; its
parent would get a second copy of the server beside the live one) and a
LinuxGSM instance to that instance's ``serverfiles`` folder.

Nothing here raises: a failed check is an unknown build, never "up to date",
the same convention ``RestClient.get_player_names()`` and the release check in
``src/update_check.py`` set.
"""

import contextlib
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from typing import Optional

import requests

from src.setup_wizard import _palserver_install_roots

logger = logging.getLogger(__name__)

# PalServer is Steam app 2394010, public branch only.
STEAM_APP_ID = "2394010"
STEAMCMD_INFO_URL = f"https://api.steamcmd.net/v1/info/{STEAM_APP_ID}"

MIRROR_TIMEOUT_SECONDS = 10.0
# A steamcmd session is a full login plus the app-info dump.
STEAMCMD_INFO_TIMEOUT_SECONDS = 120.0

# How often the staged download folder is measured. The download itself runs
# only on the runtime's shared process worker: this is a sleep in that same
# call, never a thread of its own.
STAGED_POLL_INTERVAL_SECONDS = 1.0
# A download whose staged bytes stop growing keeps its record and gains a new
# one this often, so a stalled update reads as alive instead of frozen.
PROGRESS_HEARTBEAT_SECONDS = 5.0

# Steam's content pipeline stages a download in
# ``<install>/steamapps/downloading/<appid>/`` before it commits the files, on
# the same volume (a Steam client may relocate it with ``StagingFolder``, but
# SteamCMD against ``+force_install_dir`` stages there).
STAGED_DOWNLOAD_FOLDER = "downloading"

# SteamCMD's exit codes are historically unreliable, so a run counts as an
# update only on the lines steamcmd itself confirms with, cross-checked against
# the appmanifest in the target install folder.
FULLY_INSTALLED_MARKER = f"Success! App '{STEAM_APP_ID}' fully installed."
UP_TO_DATE_MARKER = "already up to date."
SUCCESS_MARKERS = (FULLY_INSTALLED_MARKER, UP_TO_DATE_MARKER)
# SteamCMD prints this when ``+force_install_dir`` arrived after ``+login`` and
# ignored it, operating on its own default library instead of the target. A run
# that says it never touched the requested install is a failure, whatever
# success line follows.
FORCE_INSTALL_DIR_WARNING = "force_install_dir before logon"
# Staging happens on the install volume: steamcmd's 0x202 (and 0x602/0x606
# for write failures) mean the volume ran out of room, not that the update
# is broken. Named instead of pre-checked against free space.
DISK_SPACE_CODES = ("0x202", "0x602", "0x606")

# A download never reports this: 100 is the commit, which only steamcmd's
# success line confirms. Both progress sources are held to it — the staged
# folder, and a console line that claims to have finished early.
MAX_DOWNLOAD_PERCENT = 99.9

# The three verdicts a build check can produce, plus "unknown" for a check
# that resolved nothing at all (never checked yet, or every source failed).
VERDICT_UNKNOWN = "unknown"
VERDICT_UP_TO_DATE = "up_to_date"
VERDICT_UPDATE_AVAILABLE = "update_available"
VERDICT_INSTALLED_UNKNOWN = "installed_unknown"

APP_MANIFEST_NAME = f"appmanifest_{STEAM_APP_ID}.acf"
# How far above an install folder (or the executable) to look for an
# appmanifest: a Steam-client install nests the server two levels below the
# `steamapps` folder that holds the manifest.
_MANIFEST_WALK_UP_LEVELS = 6


@dataclass(frozen=True)
class ServerUpdateStatus:
    """One build check: what is installed, what is newest, and the verdict.

    ``download_bytes`` is the newest build's full download size for this
    host's depot, when the mirror published one. It is the size of a *fresh*
    install: SteamCMD transfers only changed chunks for an update, so it is
    used as a progress total only when the install folder has no appmanifest
    yet.
    """

    installed_build: Optional[int] = None
    latest_build: Optional[int] = None
    check_failed: bool = False
    verdict: str = VERDICT_UNKNOWN
    download_bytes: Optional[int] = None

    @property
    def offer_update(self) -> bool:
        """Whether the dashboard should offer applying an update.

        An update is offered whenever a newer build is known — including when
        the installed build is unreadable, because steamcmd writes the
        appmanifest itself, so applying fixes the unreadable state.
        """
        return self.latest_build is not None and self.verdict in (
            VERDICT_UPDATE_AVAILABLE,
            VERDICT_INSTALLED_UNKNOWN,
        )


@dataclass(frozen=True)
class ServerUpdateRequestResult:
    """What the dashboard learns from asking for an update."""

    ok: bool
    queued: bool = False
    reason: Optional[str] = None


@dataclass(frozen=True)
class UpdateProgress:
    """One progress record, from steamcmd's output or the staged download.

    ``percent`` is None when no trustworthy total is known: the download is
    indeterminate, and the reader shows bytes so far and elapsed time rather
    than a made-up number.
    """

    phase: str
    percent: Optional[float] = None
    bytes_done: Optional[int] = None
    bytes_total: Optional[int] = None
    elapsed_seconds: Optional[float] = None


# ----------------------------------------------------------------------
# Detection
# ----------------------------------------------------------------------


def parse_mirror_buildid(payload):
    """The public-branch buildid from the Steam build mirror's JSON, or None.

    The response wraps the app in a ``data`` object; a missing branch, a
    non-dict body or a non-numeric buildid all resolve to unknown.
    """
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    try:
        buildid = data[STEAM_APP_ID]["depots"]["branches"]["public"]["buildid"]
    except (KeyError, TypeError):
        return None
    try:
        return int(buildid)
    except (TypeError, ValueError):
        return None


def _fetch_mirror_payload(get=None, timeout=MIRROR_TIMEOUT_SECONDS):
    """The build mirror's JSON body, or None when the check fails.

    Any failure — offline, an HTTP error, a malformed body — resolves to
    unknown instead of raising, the way ``fetch_latest_release`` does.
    """
    try:
        response = (get or requests.get)(STEAMCMD_INFO_URL, timeout=timeout)
        response.raise_for_status()
        return response.json()
    except Exception:
        logger.debug("Steam build mirror check failed")
        return None


def fetch_latest_build(get=None, timeout=MIRROR_TIMEOUT_SECONDS):
    """The newest public build from Steam's mirror, or None."""
    return parse_mirror_buildid(_fetch_mirror_payload(get, timeout))


# The depot whose download size answers for this host: the server is shipped
# as a Windows depot (2394011) and a Linux one (2394012).
HOST_DEPOT_PLATFORM = "windows" if os.name == "nt" else "linux"


def parse_mirror_download_bytes(payload, platform=None):
    """The full download size of the newest build for one platform, or None.

    The mirror lists each depot's public manifest with its compressed
    ``download`` and installed ``size``. Summing the platform's own app depots
    gives the bytes a fresh install transfers. Depots belonging to another app
    (``depotfromapp``, Steam's shared redistributables) are left out: SteamCMD
    fetches those on its own schedule, and their size would only blur the
    total. No manifest data at all stays unknown, never zero.
    """
    platform = platform or HOST_DEPOT_PLATFORM
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    try:
        depots = data[STEAM_APP_ID]["depots"]
    except (KeyError, TypeError):
        return None
    if not isinstance(depots, dict):
        return None
    total = 0
    found = False
    for depot in depots.values():
        if not isinstance(depot, dict) or "depotfromapp" in depot:
            continue
        config = depot.get("config")
        oslist = config.get("oslist") if isinstance(config, dict) else None
        if oslist:
            platforms = {item.strip() for item in str(oslist).split(",")}
            if platform not in platforms:
                continue
        manifests = depot.get("manifests")
        entry = manifests.get("public") if isinstance(manifests, dict) else None
        download = entry.get("download") if isinstance(entry, dict) else None
        try:
            value = int(download)
        except (TypeError, ValueError):
            continue
        if value <= 0:
            continue
        total += value
        found = True
    return total if found else None


_OPEN_BLOCK = re.compile(r'^\s*"([^"]+)"\s*\{')
_BLOCK_KEY = re.compile(r'^\s*"([^"]+)"\s*$')
_INLINE_PAIR = re.compile(r'^\s*"([^"]+)"\s+"([^"]*)"')
_CLOSE_BRACE = re.compile(r"^\s*\}\s*$")
_OPEN_BRACE = re.compile(r"^\s*\{\s*$")


def _in_public_branch(open_blocks):
    """Whether the innermost open block is the public branch of a depots dump."""
    return (
        bool(open_blocks) and open_blocks[-1] == "public" and "branches" in open_blocks
    )


def parse_steamcmd_transcript(text):
    """The public-branch buildid from an ``app_info_print`` transcript, or None.

    steamcmd dumps the app info as nested quoted keys and braces; the buildid
    is the value of ``buildid`` inside the ``public`` branch. Only the branch
    context is tracked, so unrelated keys and dumps of other apps are skipped.
    """
    if not isinstance(text, str):
        return None
    open_blocks = []
    pending_key = None
    for line in text.splitlines():
        if _CLOSE_BRACE.match(line):
            if open_blocks:
                open_blocks.pop()
            pending_key = None
            continue
        if _OPEN_BRACE.match(line):
            if pending_key is not None:
                open_blocks.append(pending_key)
                pending_key = None
            continue
        match = _OPEN_BLOCK.match(line)
        if match:
            open_blocks.append(match.group(1))
            pending_key = None
            continue
        match = _BLOCK_KEY.match(line)
        if match:
            pending_key = match.group(1)
            continue
        match = _INLINE_PAIR.match(line)
        if match:
            key, value = match.groups()
            pending_key = None
            if key == "buildid" and _in_public_branch(open_blocks):
                try:
                    return int(value)
                except ValueError:
                    return None
    return None


def _run_steamcmd_info(command, timeout, on_process=None):
    """Run a steamcmd session; return ``(returncode, stdout)``.

    The child is handed to *on_process* before it can block on the network, so
    a monitor that is shutting down ends it instead of waiting out *timeout*.
    Its output is collected from a pipe rather than left to a timeout inside
    ``subprocess.run``, which offers no handle to kill.
    """
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if on_process is not None:
        on_process(process)
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        output, _ = process.communicate()
        raise
    return process.returncode, output


def fetch_build_via_steamcmd(
    steamcmd_path, run=None, timeout=STEAMCMD_INFO_TIMEOUT_SECONDS, on_process=None
):
    """The newest public build via a steamcmd ``app_info_print``, or None.

    A missing binary, a failed session or an unparseable transcript all
    resolve to unknown; an empty *steamcmd_path* never reaches here. *run*
    replaces the session (tests); *on_process* is the hook a caller uses to
    kill the session when it stops waiting for it.
    """
    executable = shutil.which(steamcmd_path) or steamcmd_path
    if not executable or not os.path.isfile(executable):
        logger.debug("steamcmd binary not found at: %s", steamcmd_path)
        return None
    command = [
        executable,
        "+login",
        "anonymous",
        "+app_info_update",
        "1",
        "+app_info_print",
        STEAM_APP_ID,
        "+quit",
    ]
    try:
        if run is None:
            returncode, output = _run_steamcmd_info(
                command, timeout=timeout, on_process=on_process
            )
        else:
            returncode, output = run(command, timeout=timeout)
    except Exception:
        logger.debug("steamcmd build lookup failed")
        return None
    if returncode != 0:
        logger.debug("steamcmd build lookup exited with %s", returncode)
        return None
    return parse_steamcmd_transcript(output)


_MANIFEST_BUILDID = re.compile(r'"buildid"\s+"(\d+)"')


def _read_manifest_buildid(path):
    """The buildid an appmanifest records, or None when unreadable."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                match = _MANIFEST_BUILDID.search(line)
                if match:
                    return int(match.group(1))
    except OSError:
        return None
    return None


def _manifest_paths(folder):
    """Every appmanifest path that could describe the install under *folder*.

    The folder itself (a standalone SteamCMD install writes the manifest beside
    the files it installs), a ``steamapps`` folder beneath it (SteamCMD's own
    layout, and LinuxGSM's ``serverfiles``), and the ``steamapps`` folder an
    ancestor may be — a Steam-client install keeps its manifest in
    ``steamapps/``, two levels above ``steamapps/common/PalServer``. The walk
    up stops at the filesystem root.
    """
    paths = []
    if not folder:
        return paths

    def add(path):
        if path not in paths:
            paths.append(path)

    current = os.path.abspath(folder)
    for _ in range(_MANIFEST_WALK_UP_LEVELS + 1):
        add(os.path.join(current, APP_MANIFEST_NAME))
        add(os.path.join(current, "steamapps", APP_MANIFEST_NAME))
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return paths


def _highest_manifest_build(paths):
    """The highest buildid among readable manifests in *paths*, or None.

    An install can carry more than one real appmanifest: a Steam-client install
    has the outer ``steamapps/appmanifest_<appid>.acf`` that Steam updates, and
    a previous steamcmd run may have left a nested
    ``<install>/steamapps/appmanifest_<appid>.acf`` that steamcmd updates. Each
    updater only advances its own copy, so the newest manifest (the highest
    buildid) is the installed build whichever tool updated last. Unreadable or
    missing manifests are skipped; no readable manifest at all stays None.
    """
    best = None
    for path in paths:
        buildid = _read_manifest_buildid(path)
        if buildid is not None and (best is None or buildid > best):
            best = buildid
    return best


def _read_install_dir_build(install_dir):
    """The highest buildid among the manifests found under *install_dir*."""
    if not install_dir:
        return None
    return _highest_manifest_build(_manifest_paths(install_dir))


def read_installed_build(exe_path, install_dir=None):
    """The build the appmanifest reports, or None when it cannot be read.

    Unreadable stays unknown, never "up to date": a manifest that is missing
    or malformed means the installed build cannot be confirmed. *install_dir*
    is the configured ``serverUpdate.installDir``, the folder an update writes
    its own appmanifest into; when it has a readable manifest, that install's
    newest manifest wins. Otherwise the roots derived from *exe_path* are
    searched. Within either install every manifest found for it is considered
    and the highest buildid wins, because Steam updates the outer Steam-library
    manifest while steamcmd updates a nested manifest inside the install folder.
    """
    configured = (install_dir or "").strip()
    if configured:
        buildid = _read_install_dir_build(configured)
        if buildid is not None:
            return buildid

    if exe_path:
        paths = []
        for root in _palserver_install_roots(exe_path):
            for path in _manifest_paths(root):
                if path not in paths:
                    paths.append(path)
        return _highest_manifest_build(paths)
    return None


def update_verdict(installed_build, latest_build):
    """The verdict for an installed and a latest build, either possibly None.

    Unknown installed with a known latest is *offerable*, never "up to date";
    a check that resolved no latest build at all stays unknown.
    """
    if latest_build is None:
        return VERDICT_UNKNOWN
    if installed_build is None:
        return VERDICT_INSTALLED_UNKNOWN
    if installed_build >= latest_build:
        return VERDICT_UP_TO_DATE
    return VERDICT_UPDATE_AVAILABLE


def check_server_update(
    exe_path,
    steamcmd_path=None,
    *,
    get=None,
    timeout=MIRROR_TIMEOUT_SECONDS,
    run=None,
    install_dir=None,
    on_process=None,
):
    """One build check: the mirror first, steamcmd as the fallback.

    Never raises. ``check_failed`` is True when every source that ran
    resolved no latest build, so the dashboard can say the check failed
    instead of claiming the server is up to date. *install_dir* is the
    configured install folder, so an update applied there reads back.
    *on_process* hands the steamcmd session to the caller, which can end it
    instead of waiting for the session's timeout.
    """
    payload = _fetch_mirror_payload(get=get, timeout=timeout)
    latest = parse_mirror_buildid(payload)
    download_bytes = parse_mirror_download_bytes(payload)
    check_failed = latest is None
    if latest is None and steamcmd_path and steamcmd_path.strip():
        latest = fetch_build_via_steamcmd(steamcmd_path, run=run, on_process=on_process)
        check_failed = latest is None
        # A transcript is not a trustworthy place to read a download size.
        download_bytes = None
    installed = read_installed_build(exe_path, install_dir)
    return ServerUpdateStatus(
        installed_build=installed,
        latest_build=latest,
        check_failed=check_failed,
        verdict=update_verdict(installed, latest),
        download_bytes=download_bytes,
    )


# ----------------------------------------------------------------------
# Applying
# ----------------------------------------------------------------------


def resolve_update_install_dir(exe_path, use_lgsm=False):
    """The folder ``+force_install_dir`` must point at: the one holding PalServer.

    SteamCMD writes an app's files directly into the ``+force_install_dir``
    folder, so that folder is wherever ``PalServer.exe``/``PalServer.sh``
    already is. A Steam-client install therefore resolves to the exe's own
    folder (``steamapps\\common\\PalServer``), never the ``common`` folder
    beside it, which would receive a second copy of the server; a standalone
    SteamCMD install resolves to the folder holding the exe. Under LinuxGSM the
    exe path is the instance's management script, and the game files it
    installs live in that instance's ``serverfiles`` folder.
    """
    if not exe_path:
        return ""
    roots = _palserver_install_roots(os.path.abspath(exe_path))
    # `_palserver_install_roots` models the same order: the exe's own folder
    # first, the LinuxGSM instance's `serverfiles` second.
    return roots[1] if use_lgsm else roots[0]


def staged_download_path(install_dir):
    """The folder SteamCMD stages this app's download in, or None."""
    if not install_dir:
        return None
    return os.path.join(install_dir, "steamapps", STAGED_DOWNLOAD_FOLDER, STEAM_APP_ID)


def staged_download_bytes(path):
    """Bytes SteamCMD has staged so far, or None when nothing is staged.

    The staging folder is created when a download starts and removed when the
    files are committed, so an absent folder is "no staged data yet", never
    zero bytes of a download. Symbolic links are not followed, so a staging
    folder cannot make the monitor walk the rest of the volume.
    """
    if not path or not os.path.isdir(path):
        return None
    total = 0
    pending = [path]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def install_has_manifest(install_dir):
    """Whether an appmanifest already describes this install folder.

    With one, an update transfers only changed chunks; without one, SteamCMD
    installs the whole app. This is the same manifest search
    ``read_installed_build`` uses, so an existing install is recognised however
    its manifest is placed: beside the files (standalone), under the folder's
    own ``steamapps`` (LinuxGSM's ``serverfiles``), or in the parent
    ``steamapps`` (a Steam-client install).
    """
    return any(os.path.isfile(path) for path in _manifest_paths(install_dir))


def resolve_download_total(install_dir, *, download_total=None, known_full_total=None):
    """The total a download is measured against, or None for indeterminate.

    An explicit total wins: a caller that knows the transfer size. The
    mirror's depot size is the size of a *fresh install*, while SteamCMD
    transfers only the changed chunks into an existing install — so it is
    used only when this folder has no appmanifest yet. Anything else stays
    None and the download is reported as indeterminate, never as a made-up
    percentage.
    """
    if download_total is not None and download_total > 0:
        return int(download_total)
    if (
        known_full_total is not None
        and known_full_total > 0
        and not install_has_manifest(install_dir)
    ):
        return int(known_full_total)
    return None


def _progress_key(record):
    """What makes two progress records duplicates: everything but elapsed."""
    return (record.phase, record.percent, record.bytes_done, record.bytes_total)


def _staged_progress(path, total):
    """One record from the staged folder, or None when it holds nothing."""
    done = staged_download_bytes(path)
    if done is None or done <= 0:
        return None
    if total:
        # 100 is the commit, which only steamcmd's success line confirms; a
        # staged folder that reaches the total stays one step short of it.
        percent = round(min(done / total * 100.0, MAX_DOWNLOAD_PERCENT), 1)
        return UpdateProgress(
            phase="downloading",
            percent=percent,
            bytes_done=done,
            bytes_total=total,
        )
    return UpdateProgress(phase="downloading", percent=None, bytes_done=done)


class _ChildTranscript:
    """Reads a child's stdout from a temp file, without blocking or a thread.

    A real steamcmd block-buffers its console output when stdout is not a
    terminal and holds every line until it exits. Waiting on a pipe read
    would stop the staged-folder poll for the whole download, so the child
    writes to a named file and this opens its own reader on it, taking
    whatever has arrived, on the same thread.
    """

    def __init__(self, path):
        self._path = path
        self._handle = None
        self._pending = b""

    def _read_new(self):
        if self._handle is None:
            try:
                # Held across polls on purpose: a context manager here would
                # close the reader between samples.
                self._handle = open(self._path, "rb")  # noqa: SIM115
            except OSError:
                return b""
        try:
            return self._handle.read()
        except OSError:
            return b""

    def read_lines(self):
        chunk = self._read_new()
        if chunk:
            self._pending += chunk
        lines = []
        while True:
            newline = self._pending.find(b"\n")
            if newline < 0:
                break
            raw = self._pending[:newline]
            self._pending = self._pending[newline + 1 :]
            lines.append(raw.rstrip(b"\r").decode("utf-8", "replace"))
        return lines

    def drain(self):
        lines = self.read_lines()
        if self._pending:
            lines.append(self._pending.rstrip(b"\r").decode("utf-8", "replace"))
            self._pending = b""
        return lines

    def close(self):
        if self._handle is not None:
            self._handle.close()
            self._handle = None


class _ProgressReporter:
    """Folds both progress sources into the records *progress* receives.

    Consecutive duplicates are dropped on everything but elapsed time, so a
    still download that repeats its console line reports once, while a stalled
    staged download gains a heartbeat record that keeps it visibly alive.
    """

    def __init__(self, progress, started):
        self._progress = progress
        self._started = started
        self._last_key = None
        self._last_bytes = None
        self._last_percent = None
        self._last_published = started
        self.confirmed = False
        self.confirmed_marker = None
        self.force_install_dir_warning = False
        self.disk_code = None

    def publish(self, record):
        # 100 is never published: only steamcmd's success line finishes an
        # update, so a console line claiming to be done early stops one step
        # short, the same cap the staged folder is held to.
        if record.percent is not None:
            record = replace(record, percent=min(record.percent, MAX_DOWNLOAD_PERCENT))
        record = replace(
            record, elapsed_seconds=round(time.monotonic() - self._started, 1)
        )
        self._last_key = _progress_key(record)
        if record.bytes_done is not None:
            self._last_bytes = record.bytes_done
        if record.percent is not None:
            self._last_percent = record.percent
        self._last_published = time.monotonic()
        if self._progress is not None:
            self._progress(record)

    def report_line(self, line):
        """Fold one console line in; True when it carried progress."""
        if FORCE_INSTALL_DIR_WARNING in line.casefold():
            self.force_install_dir_warning = True
        if self.confirmed_marker is None:
            if FULLY_INSTALLED_MARKER in line:
                self.confirmed = True
                self.confirmed_marker = "fully_installed"
            elif UP_TO_DATE_MARKER in line:
                self.confirmed = True
                self.confirmed_marker = "up_to_date"
        if self.disk_code is None:
            self.disk_code = next(
                (code for code in DISK_SPACE_CODES if code in line), None
            )
        record = parse_steamcmd_progress(line)
        if record is None or _progress_key(record) == self._last_key:
            return False  # a still download repeats identical lines
        self.publish(record)
        return True

    def sample_staged(self, path, total, heartbeat):
        """Publish one staged-folder sample when it says something new."""
        record = _staged_progress(path, total)
        if record is None:
            return
        # Never slide the bar backwards: a staged sample below what was already
        # reported (a console record, or the previous sample) is the same
        # download seen twice, not news.
        grown = self._last_bytes is None or record.bytes_done >= self._last_bytes
        percent_ok = (
            record.percent is None
            or self._last_percent is None
            or record.percent >= self._last_percent
        )
        if not (grown and percent_ok):
            return
        stalled = time.monotonic() - self._last_published >= heartbeat
        if _progress_key(record) != self._last_key or stalled:
            self.publish(record)

    def outcome(self, returncode, verify=None):
        if self.force_install_dir_warning:
            return False, (
                "steamcmd ignored +force_install_dir because it came after "
                "+login (steamcmd said: Please use force_install_dir before "
                "logon!)"
            )
        if self.confirmed:
            if verify is not None:
                ok, error = verify(self.confirmed_marker)
                if not ok:
                    return False, error
            return True, None
        if self.disk_code is not None:
            return False, (
                f"the install volume ran out of room (steamcmd {self.disk_code})"
            )
        if returncode != 0:
            return False, f"steamcmd exited with code {returncode}"
        return False, "steamcmd did not confirm the update"


def _pump_update(
    process, reader, reporter, staged_path, total, poll_interval, heartbeat
):
    """Read what arrived and measure the staged folder until the child exits."""
    while True:
        console_fed = False
        for line in reader.read_lines():
            if reporter.report_line(line):
                console_fed = True
        if not console_fed:
            reporter.sample_staged(staged_path, total, heartbeat)
        if process.poll() is not None:
            return
        time.sleep(poll_interval)


def _run_update_process(  # noqa: PLR0913 - internal run plumbing
    command,
    transcript,
    staged_path,
    total,
    progress,
    on_process,
    poll_interval,
    heartbeat,
    verify=None,
):
    """Run the child and report until it exits; returns ``(ok, error)``."""
    try:
        process = subprocess.Popen(command, stdout=transcript, stderr=subprocess.STDOUT)
    except OSError as exc:
        return False, f"steamcmd could not be started: {exc}"

    if on_process is not None:
        on_process(process)
    reporter = _ProgressReporter(progress, time.monotonic())
    reader = _ChildTranscript(transcript.name)
    try:
        _pump_update(
            process, reader, reporter, staged_path, total, poll_interval, heartbeat
        )
        for line in reader.drain():
            reporter.report_line(line)
        returncode = process.wait()
    finally:
        # An exception or close() ending the run must not leave an orphan.
        if process.poll() is None:
            with contextlib.suppress(OSError):
                process.kill()
            process.wait()
        reader.close()
    return reporter.outcome(returncode, verify)


def _verify_update_manifest(install_dir, marker, *, before_build, expected_build):
    """Whether the target install's manifest supports steamcmd's success line.

    Returns ``(ok, error)``. A missing or unreadable manifest is never guessed
    to be up to date: it is a failure with the reason. ``already up to date.``
    is only accepted when the newest build was known and the install's newest
    manifest reports at least that build. ``fully installed.`` is accepted when
    the install's newest manifest is readable and neither behind the expected
    build nor behind the build that was present before the run.
    """
    after_build = _read_install_dir_build(install_dir)
    if marker == "up_to_date":
        if expected_build is None:
            return False, (
                "steamcmd reported the app already up to date, but the newest "
                "build is unknown so that cannot be confirmed"
            )
        if after_build is None:
            return False, (
                "steamcmd reported the app already up to date, but the install "
                "manifest is unreadable"
            )
        if after_build < expected_build:
            return False, (
                "steamcmd reported the app already up to date, but the install "
                f"manifest reports build {after_build}, not the expected build "
                f"{expected_build}"
            )
        return True, None

    if after_build is None:
        return False, (
            "steamcmd reported the app fully installed, but the install "
            "manifest is unreadable"
        )
    if expected_build is not None and after_build < expected_build:
        return False, (
            "steamcmd reported the app fully installed, but the install "
            f"manifest reports build {after_build}, not the expected build "
            f"{expected_build}"
        )
    if before_build is not None and after_build < before_build:
        return False, (
            "steamcmd reported the app fully installed, but the install "
            f"manifest regressed from build {before_build} to {after_build}"
        )
    return True, None


def run_server_update(  # noqa: PLR0913 - the run's public knobs
    steamcmd_path,
    install_dir,
    *,
    validate=False,
    progress=None,
    on_process=None,
    launcher=None,
    download_total=None,
    known_full_total=None,
    expected_build=None,
    poll_interval=STAGED_POLL_INTERVAL_SECONDS,
    heartbeat=PROGRESS_HEARTBEAT_SECONDS,
):
    """Download (and optionally verify) the current PalServer build.

    Runs ``steamcmd @ShutdownOnFailedCommand 1 @NoPromptForPassword 1
    +force_install_dir <dir> +login anonymous +app_update <appid> [validate]
    +quit`` and reports progress from two sources, feeding every record to
    *progress*:

    * the bytes SteamCMD stages in ``<install>/steamapps/downloading/<appid>``,
      measured every *poll_interval* on this same thread — the source that
      works against a real steamcmd, which holds its console lines until exit;
    * steamcmd's own output, which a flushing build may emit as it goes.

    ``+force_install_dir`` precedes ``+login`` on purpose: steamcmd ignores a
    force_install_dir given after logon and reports success for its own
    default library instead.

    Console records win for the pass they arrive in; otherwise the staged
    folder is sampled, and consecutive duplicate records are dropped (a still
    download repeats itself), with a heartbeat record while the staged bytes
    stop growing so a stall reads as alive. With no trustworthy total
    (``download_total``, or the mirror's full-install size for a folder that
    has never been installed) the record carries no percent: the reader shows
    a wait, not a fake number. ``100`` is never published — only steamcmd's
    success line finishes an update.

    SteamCMD's exit codes are historically unreliable, so a run counts as an
    update only when the output confirms it and the target install's manifest
    supports that confirmation (see ``_verify_update_manifest``); a run that
    prints the force_install_dir warning is a failure even if it also prints a
    success line. *expected_build* is the newest build the check knows, used
    to cross-check the manifest. *launcher* overrides the command prefix (the
    test stand-in runs under ``sys.executable``). Returns ``(ok, error)``: a
    failure is always reported, never raised.
    """
    executable = shutil.which(steamcmd_path) or steamcmd_path
    if not executable or not os.path.isfile(executable):
        return False, f"steamcmd was not found at: {steamcmd_path}"

    command = list(launcher) if launcher else [executable]
    command += [
        "@ShutdownOnFailedCommand",
        "1",
        "@NoPromptForPassword",
        "1",
        "+force_install_dir",
        install_dir,
        "+login",
        "anonymous",
        "+app_update",
        STEAM_APP_ID,
    ]
    if validate:
        command.append("validate")
    command += ["+quit"]

    total = resolve_download_total(
        install_dir,
        download_total=download_total,
        known_full_total=known_full_total,
    )
    staged_path = staged_download_path(install_dir)
    if total is None:
        logger.info(
            "PalServer update: no trustworthy download total for this install; "
            "progress is reported without a percentage"
        )
    else:
        logger.info("PalServer update: measuring the download against %s bytes", total)

    before_build = _read_install_dir_build(install_dir)

    def verify(marker):
        return _verify_update_manifest(
            install_dir,
            marker,
            before_build=before_build,
            expected_build=expected_build,
        )

    try:
        # Kept open for the child's lifetime, then removed by name below.
        transcript = tempfile.NamedTemporaryFile(  # noqa: SIM115
            prefix="palworld-steamcmd-", suffix=".log", delete=False
        )
    except OSError as exc:
        return False, f"the update transcript could not be created: {exc}"
    try:
        with transcript:
            return _run_update_process(
                command,
                transcript,
                staged_path,
                total,
                progress,
                on_process,
                poll_interval,
                heartbeat,
                verify=verify,
            )
    finally:
        with contextlib.suppress(OSError):
            os.unlink(transcript.name)


_PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*%")
# The LGSM-style line: ``Update state (0x61) downloading, progress: 69.48
# (3554921851 / 5116137685)`` — a bare percentage value with raw byte counts.
_PROGRESS_VALUE = re.compile(r"progress:\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_TRANSFERRED = re.compile(
    r"([\d.,]+)\s*(B|KB|MB|GB|TB)?\s*/\s*([\d.,]+)\s*(B|KB|MB|GB|TB)?"
)
_UNIT_BYTES = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}


def _to_bytes(number, unit):
    """A steamcmd byte count as whole bytes, or None.

    An explicit unit converts; a bare number is a raw byte count, the way
    the ``Update state`` progress lines carry them.
    """
    try:
        value = float(number.replace(",", ""))
    except ValueError:
        return None
    return int(value * _UNIT_BYTES.get(unit, 1))


def parse_steamcmd_progress(line):
    """One progress record from a steamcmd output line, or None.

    Recognises the shapes steamcmd prints while downloading — a percentage
    with a transferred/total byte count (``Progress: 12.3% ( 100 MB /
    1000 MB )``), the ``Update state`` line (``… progress: 69.48 (3554921851
    / 5116137685)``), a bare percentage — and the ``Verifying`` line a
    validation pass prints. Any other line is not progress.
    """
    if not isinstance(line, str):
        return None
    if "verifying" in line.lower():
        return UpdateProgress(
            phase="validating", percent=None, bytes_done=None, bytes_total=None
        )
    # A percentage is progress only on the lines steamcmd prints progress
    # on; a stray number followed by % elsewhere in the log is not one.
    if "progress" not in line.lower():
        return None
    percent_match = _PERCENT.search(line) or _PROGRESS_VALUE.search(line)
    if percent_match is None:
        return None
    done = total = None
    transferred = _TRANSFERRED.search(line)
    if transferred is not None:
        done = _to_bytes(transferred.group(1), transferred.group(2))
        total = _to_bytes(transferred.group(3), transferred.group(4))
    return UpdateProgress(
        phase="downloading",
        percent=float(percent_match.group(1)),
        bytes_done=done,
        bytes_total=total,
    )


# ----------------------------------------------------------------------
# The background poller
# ----------------------------------------------------------------------


class ServerUpdateMonitor:
    """Polls the build check off the startup path, the way ``update_check`` does.

    One check shortly after startup, then every ``serverUpdate.checkInterval``
    seconds, on a daemon thread. ``request_check()`` wakes the loop early —
    after an applied update, so the card reflects the new build without
    waiting out the interval. ``stop()`` ends the loop, kills a steamcmd
    session still in flight and joins the thread, so a check can neither run
    to its timeout after the monitor closes nor report into a closed
    controller.
    """

    # How long stop() waits for the check thread once its child is killed.
    JOIN_TIMEOUT_SECONDS = 5.0

    def __init__(self, settings, report, *, get=None, timeout=MIRROR_TIMEOUT_SECONDS):
        self._settings = settings
        self._report = report
        self._get = get
        self._timeout = timeout
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._wake_callback = None
        self._process = None
        self._process_lock = threading.Lock()
        self.thread = None

    def start(self):
        """Start the polling thread. Returns it so callers can join it."""
        self.thread = threading.Thread(
            target=self._run, name="server-update-check", daemon=True
        )
        self.thread.start()
        return self.thread

    def attach_wake(self, callback):
        """Let an owner-managed worker supply the wake-up for a requested check.

        The lifecycle aux worker drives :meth:`run_one_check` itself; without a
        callback the standalone thread's own event is the only wake-up.
        """
        self._wake_callback = callback

    def stop(self, *, timeout=None):
        """End the loop, kill an in-flight check, and join its thread.

        A build check can hold a steamcmd session open for
        ``STEAMCMD_INFO_TIMEOUT_SECONDS``; leaving it would keep the app alive
        past ``close()`` and let its report reach a controller that has already
        closed. The child is killed first so the join returns.
        """
        self._stop.set()
        self._wake.set()
        self._kill_process()
        thread = self.thread
        if thread is None or thread is threading.current_thread():
            return
        thread.join(timeout=self.JOIN_TIMEOUT_SECONDS if timeout is None else timeout)
        if thread.is_alive():
            logger.warning("The PalServer build-check thread did not stop in time")

    def request_check(self):
        """Wake the loop so the next check runs now."""
        self._wake.set()
        callback = self._wake_callback
        if callback is not None:
            callback()

    def check_requested(self):
        """Whether a check was requested, clearing the request."""
        if self._wake.is_set():
            self._wake.clear()
            return True
        return False

    def next_check_delay(self):
        """Seconds until the next periodic check."""
        return max(int(self._settings.serverUpdate.checkInterval or 0), 1)

    def run_one_check(self):
        """Run one check and report it, on the calling thread.

        Returns the status, or ``None`` when the monitor is stopping or the
        check raised. A result that finishes after ``stop()`` began is not
        reported: the controller it would report to is closing or closed.
        """
        if self._stop.is_set():
            return None
        try:
            status = self._check()
        except Exception:
            logger.exception("PalServer build check failed")
            return None
        if not self._stop.is_set():
            try:
                self._report(status)
            except Exception:
                logger.exception("PalServer build status report failed")
        return status

    def check_now(self):
        """Run one check and report it, on the calling thread."""
        status = self._check()
        self._report(status)
        return status

    def _check(self):
        try:
            return check_server_update(
                self._settings.palserver.exePath,
                steamcmd_path=self._settings.serverUpdate.steamcmdPath,
                get=self._get,
                timeout=self._timeout,
                install_dir=self._settings.serverUpdate.installDir,
                on_process=self._adopt_process,
            )
        finally:
            with self._process_lock:
                self._process = None

    def _adopt_process(self, process):
        """Track the steamcmd session so ``stop()`` can end it.

        A session spawned after ``stop()`` began is killed here: the stop flag
        and the registration are read together, so either order ends the
        child rather than leaving it running unwatched.
        """
        with self._process_lock:
            self._process = process
            stopping = self._stop.is_set()
        if stopping:
            with contextlib.suppress(OSError):
                process.kill()

    def _kill_process(self):
        with self._process_lock:
            process = self._process
        if process is not None:
            with contextlib.suppress(OSError):
                process.kill()

    def _run(self):
        while not self._stop.is_set():
            self.run_one_check()
            self._wake.wait(self.next_check_delay())
            self._wake.clear()


def start_server_update_monitor(settings, report, *, get=None):
    """Build and start the build-check poller; returns it for the caller."""
    monitor = ServerUpdateMonitor(settings, report, get=get)
    monitor.start()
    return monitor
