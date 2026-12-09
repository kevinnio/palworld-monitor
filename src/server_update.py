"""PalServer build detection and updates through Steam.

Palworld clients will not join a server on an older build, so the monitor
watches for upgrades: the newest build comes from Steam's build mirror first
(``api.steamcmd.net``), with a configured ``steamcmd`` binary as the fallback,
and the installed build is read from the Steam appmanifest next to the server
files. Applying an update runs ``steamcmd +app_update`` against the install
directory — one code path for native, Steam-client and LinuxGSM installs —
with progress parsed from steamcmd's own output.

Nothing here raises: a failed check is an unknown build, never "up to date",
the same convention ``RestClient.get_player_names()`` and the release check in
``src/update_check.py`` set.
"""

import logging
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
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

# SteamCMD's exit codes are historically unreliable, so a run counts as an
# update only on the lines steamcmd itself confirms with.
SUCCESS_MARKERS = (
    f"Success! App '{STEAM_APP_ID}' fully installed.",
    "already up to date.",
)
# Staging happens on the install volume: steamcmd's 0x202 (and 0x602/0x606
# for write failures) mean the volume ran out of room, not that the update
# is broken. Named instead of pre-checked against free space.
DISK_SPACE_CODES = ("0x202", "0x602", "0x606")

# The three verdicts a build check can produce, plus "unknown" for a check
# that resolved nothing at all (never checked yet, or every source failed).
VERDICT_UNKNOWN = "unknown"
VERDICT_UP_TO_DATE = "up_to_date"
VERDICT_UPDATE_AVAILABLE = "update_available"
VERDICT_INSTALLED_UNKNOWN = "installed_unknown"

APP_MANIFEST_NAME = f"appmanifest_{STEAM_APP_ID}.acf"
# How far above the executable to look for a `steamapps` folder holding the
# manifest (a Steam-client install nests the server two levels below it).
_MANIFEST_WALK_UP_LEVELS = 6


@dataclass(frozen=True)
class ServerUpdateStatus:
    """One build check: what is installed, what is newest, and the verdict."""

    installed_build: Optional[int] = None
    latest_build: Optional[int] = None
    check_failed: bool = False
    verdict: str = VERDICT_UNKNOWN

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
    """One progress record parsed from steamcmd's output."""

    phase: str
    percent: Optional[float] = None
    bytes_done: Optional[int] = None
    bytes_total: Optional[int] = None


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


def fetch_latest_build(get=None, timeout=MIRROR_TIMEOUT_SECONDS):
    """The newest public build from Steam's mirror, or None.

    Any failure — offline, an HTTP error, a malformed body — resolves to
    unknown instead of raising, the way ``fetch_latest_release`` does.
    """
    try:
        response = (get or requests.get)(STEAMCMD_INFO_URL, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
    except Exception:
        logger.debug("Steam build mirror check failed")
        return None
    return parse_mirror_buildid(payload)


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


def _run_steamcmd_info(command, timeout):
    """Run a steamcmd session; return ``(returncode, stdout)``."""
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return completed.returncode, completed.stdout


def fetch_build_via_steamcmd(
    steamcmd_path, run=None, timeout=STEAMCMD_INFO_TIMEOUT_SECONDS
):
    """The newest public build via a steamcmd ``app_info_print``, or None.

    A missing binary, a failed session or an unparseable transcript all
    resolve to unknown; an empty *steamcmd_path* never reaches here.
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
        returncode, output = (run or _run_steamcmd_info)(command, timeout=timeout)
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


def _manifest_candidates(exe_path, install_dir=None):
    """Where the appmanifest may live, closest to the server files first.

    A configured ``serverUpdate.installDir`` comes first: it is the folder
    ``+force_install_dir`` names, so the appmanifest steamcmd writes there is
    the build that is installed, whatever the executable's own neighbourhood
    holds. After that come the roots
    ``setup_wizard._palserver_install_roots()`` knows, each with a
    ``steamapps`` folder beneath it (the LinuxGSM layout), and — for a
    Steam-client install such as ``...\\steamapps\\common\\PalServer\\PalServer.exe``
    — the ``steamapps`` folder found by walking up from the executable, which
    is where the manifest sits two levels above the exe's own directory.
    """
    candidates = []

    def add(path):
        if path not in candidates:
            candidates.append(path)

    configured = (install_dir or "").strip()
    if configured:
        add(os.path.join(configured, APP_MANIFEST_NAME))
        add(os.path.join(configured, "steamapps", APP_MANIFEST_NAME))

    for root in _palserver_install_roots(exe_path):
        add(os.path.join(root, APP_MANIFEST_NAME))
        add(os.path.join(root, "steamapps", APP_MANIFEST_NAME))

    folder = os.path.dirname(os.path.abspath(exe_path))
    for _ in range(_MANIFEST_WALK_UP_LEVELS):
        parent = os.path.dirname(folder)
        if parent == folder:
            break  # a filesystem root
        folder = parent
        if os.path.basename(folder) == "steamapps":
            add(os.path.join(folder, APP_MANIFEST_NAME))
    return candidates


def read_installed_build(exe_path, install_dir=None):
    """The build the appmanifest reports, or None when it cannot be read.

    Unreadable stays unknown, never "up to date": a manifest that is missing
    or malformed means the installed build cannot be confirmed. *install_dir*
    is the configured ``serverUpdate.installDir``, the folder an update writes
    its own appmanifest into.
    """
    for candidate in _manifest_candidates(exe_path, install_dir):
        buildid = _read_manifest_buildid(candidate)
        if buildid is not None:
            return buildid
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
):
    """One build check: the mirror first, steamcmd as the fallback.

    Never raises. ``check_failed`` is True when every source that ran
    resolved no latest build, so the dashboard can say the check failed
    instead of claiming the server is up to date. *install_dir* is the
    configured install folder, so an update applied there reads back.
    """
    latest = fetch_latest_build(get=get, timeout=timeout)
    check_failed = latest is None
    if latest is None and steamcmd_path and steamcmd_path.strip():
        latest = fetch_build_via_steamcmd(steamcmd_path, run=run)
        check_failed = latest is None
    installed = read_installed_build(exe_path, install_dir)
    return ServerUpdateStatus(
        installed_build=installed,
        latest_build=latest,
        check_failed=check_failed,
        verdict=update_verdict(installed, latest),
    )


# ----------------------------------------------------------------------
# Applying
# ----------------------------------------------------------------------


def resolve_update_install_dir(exe_path, use_lgsm=False):
    """The folder ``+force_install_dir`` must point at: the one holding PalServer.

    A Steam-client install lives in ``steamapps\\common\\PalServer``, so the
    install directory is ``steamapps\\common``; a standalone install is its
    own directory; under LinuxGSM it is the instance root the script lives
    in, and steamcmd runs against the instance's own install dir.
    """
    exe_dir = os.path.dirname(os.path.abspath(exe_path)) if exe_path else ""
    if use_lgsm:
        return exe_dir
    if exe_dir:
        parent = os.path.dirname(exe_dir)
        grandparent = os.path.dirname(parent)
        if (
            os.path.basename(exe_dir) == "PalServer"
            and os.path.basename(parent) == "common"
            and os.path.basename(grandparent) == "steamapps"
        ):
            return parent
    return exe_dir


def run_server_update(
    steamcmd_path,
    install_dir,
    *,
    validate=False,
    progress=None,
    on_process=None,
    launcher=None,
):
    """Download (and optionally verify) the current PalServer build.

    Runs ``steamcmd @ShutdownOnFailedCommand 1 @NoPromptForPassword 1
    +login anonymous +force_install_dir <dir> +app_update <appid> [validate]
    +quit`` and parses progress from its output, feeding every record to
    *progress*. SteamCMD's exit codes are historically unreliable, so a run
    counts as an update only when the output confirms it — a success line,
    whatever the process exited with; everything else is a failure with a
    reason, including a full install volume named from steamcmd's own codes.
    Consecutive duplicate progress records are dropped, the way a LinuxGSM
    filter drops them before logging. *launcher* overrides the command prefix
    (the test stand-in runs under ``sys.executable``). Returns ``(ok,
    error)``: a failure is always reported, never raised.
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
        "+login",
        "anonymous",
        "+force_install_dir",
        install_dir,
        "+app_update",
        STEAM_APP_ID,
    ]
    if validate:
        command.append("validate")
    command += ["+quit"]

    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,  # line buffered: the bar tracks the download, not clumps
        )
    except OSError as exc:
        return False, f"steamcmd could not be started: {exc}"

    if on_process is not None:
        on_process(process)
    confirmed = False
    disk_code = None
    last_record = None
    try:
        for line in process.stdout:
            if not confirmed and any(marker in line for marker in SUCCESS_MARKERS):
                confirmed = True
            if disk_code is None:
                disk_code = next(
                    (code for code in DISK_SPACE_CODES if code in line), None
                )
            record = parse_steamcmd_progress(line)
            if record is None or record == last_record:
                continue  # a still download repeats identical lines
            last_record = record
            if progress is not None:
                progress(record)
        returncode = process.wait()
    finally:
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()

    if confirmed:
        return True, None
    if disk_code is not None:
        return False, f"the install volume ran out of room (steamcmd {disk_code})"
    if returncode != 0:
        return False, f"steamcmd exited with code {returncode}"
    return False, "steamcmd did not confirm the update"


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
    waiting out the interval.
    """

    def __init__(self, settings, report, *, get=None, timeout=MIRROR_TIMEOUT_SECONDS):
        self._settings = settings
        self._report = report
        self._get = get
        self._timeout = timeout
        self._stop = threading.Event()
        self._wake = threading.Event()
        self.thread = None

    def start(self):
        """Start the polling thread. Returns it so callers can join it."""
        self.thread = threading.Thread(
            target=self._run, name="server-update-check", daemon=True
        )
        self.thread.start()
        return self.thread

    def stop(self):
        """Ask the polling loop to end; the thread is a daemon either way."""
        self._stop.set()
        self._wake.set()

    def request_check(self):
        """Wake the loop so the next check runs now."""
        self._wake.set()

    def check_now(self):
        """Run one check and report it, on the calling thread."""
        status = self._check()
        self._report(status)
        return status

    def _check(self):
        return check_server_update(
            self._settings.palserver.exePath,
            steamcmd_path=self._settings.serverUpdate.steamcmdPath,
            get=self._get,
            timeout=self._timeout,
            install_dir=self._settings.serverUpdate.installDir,
        )

    def _run(self):
        while not self._stop.is_set():
            try:
                status = self._check()
            except Exception:
                logger.exception("PalServer build check failed")
                status = None
            if status is not None:
                try:
                    self._report(status)
                except Exception:
                    logger.exception("PalServer build status report failed")
            delay = int(self._settings.serverUpdate.checkInterval or 0)
            self._wake.wait(max(delay, 1))
            self._wake.clear()


def start_server_update_monitor(settings, report, *, get=None):
    """Build and start the build-check poller; returns it for the caller."""
    monitor = ServerUpdateMonitor(settings, report, get=get)
    monitor.start()
    return monitor
