"""A background check for a newer monitor release on GitHub.

The check runs at startup and then once per ``updateCheck.checkInterval``, on a
daemon thread with a short timeout, so it never blocks or delays startup. It
never raises: offline, rate-limited, and malformed responses all resolve to no
notice, and a failed request keeps the last notice the worker published. Exactly
one request to the public releases API per check, with no identifiers and no
telemetry.

A notice carries the release notes as a light list of blocks — headings, list
items and text lines — parsed once here, so the dashboard can show what changed
without fetching anything itself and without a markdown renderer. It also
carries the download the dashboard offers: the release asset matching this host,
chosen here once, with the release page as the fallback. Publishing is silent
unless the notice appears or points at a different release tag.
"""

import logging
import re
import sys
import threading
from dataclasses import dataclass
from urllib.parse import quote

import requests
from packaging.version import InvalidVersion, Version

from src.version import get_monitor_version, get_release_repo

logger = logging.getLogger(__name__)

RELEASES_API_TIMEOUT_SECONDS = 5.0

# Release notes are shown in a details element, not stored: enough to describe a
# release, bounded so one oversized body cannot fill the dashboard snapshot.
MAX_NOTES_CHARS = 4000
NOTES_TRUNCATED_MARKER = "\n\n… (release notes truncated)"

# How long close() waits for the check thread to notice the stop, so a release
# check still waiting on its HTTP timeout cannot hold shutdown.
DEFAULT_CLOSE_TIMEOUT_SECONDS = 2.0

# The block kinds a release body is reduced to. A light subset of markdown is
# recognised; everything else stays literal text, and nothing here builds markup.
NOTE_HEADING = "heading"
NOTE_ITEM = "item"
NOTE_TEXT = "text"

_HEADING = re.compile(r"#{1,3}[ \t]+(\S.*)")
_ITEM = re.compile(r"[*+-][ \t]+(\S.*)")
_FENCE = "```"
# Inline markers are dropped, never turned into markup: bold and italic markers
# pair up around text, an inline-code span loses its backticks, and a link keeps
# its label. An image (`![alt](src)`) is deliberately not a link and stays as is.
_INLINE_LINK = re.compile(r"(?<!!)\[([^\]]*)\]\(([^)]*)\)")
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_INLINE_BOLD_STAR = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_INLINE_ITALIC_STAR = re.compile(r"(?<!\*)\*(?=\S)([^*\n]+?)(?<=\S)\*(?!\*)")
_INLINE_BOLD_UNDERSCORE = re.compile(r"(?<![\w])__(?=\S)(.+?)(?<=\S)__(?![\w])")
_INLINE_ITALIC_UNDERSCORE = re.compile(r"(?<![\w])_(?=\S)([^_\n]+?)(?<=\S)_(?![\w])")


@dataclass(frozen=True)
class NoteBlock:
    """One line of release notes, reduced to what a dashboard draws.

    ``kind`` is one of ``heading``, ``item`` or ``text``; consecutive ``item``
    blocks belong to one list, and a ``text`` block may hold several lines from
    a fenced code block. ``text`` is plain text: no markup ever comes out of it.
    """

    kind: str
    text: str


@dataclass(frozen=True)
class ReleaseAsset:
    """One file attached to a release, kept only when its URL is a GitHub page."""

    name: str
    url: str


@dataclass(frozen=True)
class LatestRelease:
    """The newest release the API reports: its tag, page, notes, and files."""

    tag: str
    url: str
    notes: str = ""
    assets: tuple[ReleaseAsset, ...] = ()


@dataclass(frozen=True)
class UpdateNotice:
    """A newer release, with the running version, where to get it, and notes.

    ``notes`` are parsed blocks, not the release body: the raw text is bounded
    and reduced in `parse_release_notes()` and never travels further.
    ``download_url``/``download_label`` are the asset chosen for this host, or
    the release page when no asset matches; both are None when the page is not
    a GitHub URL, since nothing else is offered as a link.
    """

    current: str
    latest: str
    url: str
    notes: tuple[NoteBlock, ...] = ()
    download_url: str | None = None
    download_label: str | None = None


def releases_url(repo: str) -> str:
    """The public releases API URL for *repo* (`owner/name`), path segments quoted."""
    owner, _, name = repo.partition("/")
    return (
        "https://api.github.com/repos/"
        f"{quote(owner, safe='')}/{quote(name, safe='')}/releases/latest"
    )


def release_notes(body) -> str:
    """The release body as plain text, capped at a line boundary.

    A missing or non-string body is empty notes, never a failed notice. The
    response's line endings are normalised, and a body that exceeds the cap is
    cut at the last complete line before it, with a marker saying so.
    """
    if not isinstance(body, str):
        return ""
    text = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) <= MAX_NOTES_CHARS:
        return text
    cut = text[:MAX_NOTES_CHARS]
    boundary = cut.rfind("\n")
    if boundary > 0:
        cut = cut[:boundary]
    return cut.rstrip() + NOTES_TRUNCATED_MARKER


def _inline_notes_text(text: str) -> str:
    """*text* with inline markdown markers reduced to the words they wrap.

    Nothing is turned into markup: bold, italic and inline-code markers are
    dropped, a link keeps its label, and a bare URL stays text. A link is only
    recognised when its `[` is not part of an image (`![alt](src)`).
    """
    text = _INLINE_LINK.sub(r"\1", text)
    text = _INLINE_CODE.sub(r"\1", text)
    text = _INLINE_BOLD_STAR.sub(r"\1", text)
    text = _INLINE_ITALIC_STAR.sub(r"\1", text)
    text = _INLINE_BOLD_UNDERSCORE.sub(r"\1", text)
    text = _INLINE_ITALIC_UNDERSCORE.sub(r"\1", text)
    return text


def parse_release_notes(notes) -> tuple[NoteBlock, ...]:
    """The release body as blocks a dashboard draws, without a markdown engine.

    Recognised: ``#``/``##``/``###`` headings, ``*``/``-``/``+`` list items, and
    triple-backtick fenced code. Every other non-blank line is a text block, and
    blank lines only separate blocks. Anything unrecognised — tables, images,
    HTML tags — stays literal text; no block ever carries markup.
    """
    if not isinstance(notes, str):
        return ()
    text = notes.replace("\r\n", "\n").replace("\r", "\n")

    blocks: list[NoteBlock] = []
    code_lines: list[str] = []
    fenced = False
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith(_FENCE):
            if fenced:
                _append_code_block(blocks, code_lines)
                code_lines = []
            fenced = not fenced
            continue
        if fenced:
            code_lines.append(line.rstrip())
            continue
        if not stripped:
            continue
        heading = _HEADING.match(line)
        if heading:
            blocks.append(NoteBlock(NOTE_HEADING, _inline_notes_text(heading[1])))
            continue
        item = _ITEM.match(line)
        if item:
            blocks.append(NoteBlock(NOTE_ITEM, _inline_notes_text(item[1])))
            continue
        blocks.append(NoteBlock(NOTE_TEXT, _inline_notes_text(stripped)))
    if fenced:
        # An unterminated fence reads to the end of the body as code.
        _append_code_block(blocks, code_lines)
    return tuple(blocks)


def _append_code_block(blocks: list[NoteBlock], lines: list[str]) -> None:
    """Keep a fenced block's lines as one literal text block, fence removed."""
    body = "\n".join(lines)
    if body.strip():
        blocks.append(NoteBlock(NOTE_TEXT, body))


def github_release_url(url):
    """*url* when it is an https://github.com/ page, else None.

    The notice's link is the release page the API named; anything that is not a
    plain GitHub URL is not rendered as a link at all.
    """
    if not isinstance(url, str):
        return None
    text = url.strip()
    if not text.lower().startswith("https://github.com/"):
        return None
    if any(character.isspace() or character in "\"'<>" for character in text):
        return None
    return text


def release_assets(value) -> tuple[ReleaseAsset, ...]:
    """The release's downloadable files, keeping only GitHub-hosted ones.

    The API's ``assets`` array is untrusted: an entry without a usable name or
    whose ``browser_download_url`` is not an https://github.com/ page is
    dropped, so no other host can ever reach the dashboard as a link.
    """
    if not isinstance(value, list):
        return ()
    assets = []
    for item in value:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        url = github_release_url(item.get("browser_download_url"))
        if not isinstance(name, str) or not name.strip() or url is None:
            continue
        assets.append(ReleaseAsset(name=name.strip(), url=url))
    return tuple(assets)


def choose_release_asset(
    assets: tuple[ReleaseAsset, ...], platform=None
) -> ReleaseAsset | None:
    """The asset that matches *platform*: the .exe on Windows, Linux elsewhere."""
    platform = sys.platform if platform is None else platform
    if platform.startswith("win"):
        for asset in assets:
            if asset.name.lower().endswith(".exe"):
                return asset
        return None
    for asset in assets:
        name = asset.name.lower()
        if "linux" in name and not name.endswith(".exe"):
            return asset
    for asset in assets:
        if not asset.name.lower().endswith((".exe", ".msi")):
            return asset
    return None


def select_download(tag, release_url, assets=(), platform=None):
    """The download URL and label the dashboard offers for *tag*.

    The host's asset wins — the release's .exe on Windows, its Linux binary
    elsewhere — and is labelled with its file name. With no matching asset the
    release page is the download, labelled with the release tag. A page that is
    not an https://github.com/ URL yields no link at all.
    """
    asset = choose_release_asset(assets, platform)
    if asset is not None:
        return asset.url, f"Download {asset.name}"
    page = github_release_url(release_url)
    if page is None:
        return None, None
    return page, f"Download {tag}"


def _is_release_tag(text: str) -> bool:
    """A release-tag shape a hexadecimal commit hash cannot satisfy.

    A tag carries the leading ``v`` this project resolves tags by, or has a dot
    between numeric components (``0.5.0``). A short hash — hex like ``3f90d51``
    or all-numeric like ``0000000`` — has neither.
    """
    return text[:1] == "v" or "." in text


def _parse_version(tag):
    """A comparable `Version`, or None when *tag* isn't a release tag.

    Accepts an optional leading ``v`` and full semantic versions; commit
    hashes, malformed suffixes and other non-versions are rejected, not coerced.
    """
    if not isinstance(tag, str):
        return None
    text = tag.strip()
    if not _is_release_tag(text):
        return None
    try:
        return Version(text)
    except InvalidVersion:
        return None


def newer_release(current: str, latest: str) -> bool:
    """True when *latest* is a strictly newer release tag than *current*."""
    current_version = _parse_version(current)
    latest_version = _parse_version(latest)
    if current_version is None or latest_version is None:
        return False
    return latest_version > current_version


def fetch_latest_release(repo, get=requests.get, timeout=RELEASES_API_TIMEOUT_SECONDS):
    """Return the latest `LatestRelease`, or None.

    Any failure — offline, rate-limited, an HTTP error, a malformed body, or a
    non-string field — returns no release instead of raising.
    """
    try:
        response = get(releases_url(repo), timeout=timeout)
        response.raise_for_status()
        data = response.json()
    except Exception:
        logger.debug("Release check failed")
        return None
    if not isinstance(data, dict):
        return None
    tag = data.get("tag_name")
    url = data.get("html_url")
    if not isinstance(tag, str) or not tag.strip():
        return None
    if not isinstance(url, str) or not url.strip():
        return None
    return LatestRelease(
        tag=tag,
        url=url,
        notes=release_notes(data.get("body")),
        assets=release_assets(data.get("assets")),
    )


def check_for_update(
    current_version=None,
    repo=None,
    get=requests.get,
    timeout=RELEASES_API_TIMEOUT_SECONDS,
    platform=None,
):
    """Return an `UpdateNotice` when a newer release exists, else None.

    Never raises: a missing version, an unparseable tag, or a failed request
    all mean no notice. The download is chosen for *platform* (this host by
    default).
    """
    if not repo:
        return None
    current = current_version or get_monitor_version()
    if not current:
        return None
    release = fetch_latest_release(repo, get=get, timeout=timeout)
    if release is None:
        return None
    if not newer_release(current, release.tag):
        return None
    download_url, download_label = select_download(
        release.tag, release.url, release.assets, platform=platform
    )
    return UpdateNotice(
        current=current,
        latest=release.tag,
        url=release.url,
        notes=parse_release_notes(release.notes),
        download_url=download_url,
        download_label=download_label,
    )


class UpdateCheckWorker:
    """Checks for a newer release at startup, then every configured interval.

    The loop publishes a notice only when one appears or its release tag
    changes, so a quiet tick writes no log line and broadcasts nothing. A check
    that fails leaves the last published notice in place. ``close()`` sets the
    stop event and joins the thread with a budget, so shutdown is not held by an
    in-flight HTTP timeout; the thread is a daemon either way.
    """

    def __init__(
        self,
        settings,
        on_notice=None,
        *,
        check=None,
        interval=None,
        timeout=RELEASES_API_TIMEOUT_SECONDS,
    ):
        self._settings = settings
        self._on_notice = on_notice
        self._timeout = timeout
        self._check = check or (
            lambda: check_for_update(repo=get_release_repo(), timeout=self._timeout)
        )
        self._interval = interval
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._notice = None
        self.thread = None

    @property
    def notice(self):
        """The last notice published, or None."""
        with self._lock:
            return self._notice

    def start(self):
        """Start the check thread. Returns it so callers can join it."""
        if self.thread is not None and self.thread.is_alive():
            return self.thread
        self.thread = threading.Thread(
            target=self._run, name="monitor-update-check", daemon=True
        )
        self.thread.start()
        return self.thread

    def close(self, timeout=DEFAULT_CLOSE_TIMEOUT_SECONDS):
        """Ask the loop to stop and join its thread, waiting only *timeout*."""
        self._stop.set()
        thread = self.thread
        if thread is None or thread is threading.current_thread():
            return
        thread.join(timeout=timeout)
        if thread.is_alive():
            logger.warning("The monitor release check did not stop in time")

    def check_once(self):
        """Run one check and publish a newly seen release. True when published."""
        try:
            notice = self._check()
        except Exception:
            logger.exception("Monitor release check failed")
            return False
        # A check that finished after close() began is not published: the
        # dashboard it would report to is closing or closed.
        if notice is None or self._stop.is_set():
            return False
        return self._publish(notice)

    def _publish(self, notice) -> bool:
        """Publish *notice* when it is new, and report whether it was.

        A tick that finds the release already shown is silent: no log line and
        no notification to the dashboard.
        """
        with self._lock:
            previous = self._notice
            if previous is not None and previous.latest == notice.latest:
                return False
            self._notice = notice
        logger.info(
            "A newer monitor release is available: %s -> %s (%s)",
            notice.current,
            notice.latest,
            notice.url,
        )
        if self._on_notice is not None:
            try:
                self._on_notice(notice)
            except Exception:
                logger.exception("The monitor update notice could not be shown")
        return True

    def _delay(self) -> float:
        if self._interval is not None:
            return max(float(self._interval), 0.0)
        try:
            configured = float(self._settings.updateCheck.checkInterval)
        except (AttributeError, TypeError, ValueError):
            configured = 86400.0
        return max(configured, 1.0)

    def _run(self):
        while not self._stop.is_set():
            self.check_once()
            if self._stop.wait(self._delay()):
                return


def start_update_check(settings, on_notice=None, **kwargs):
    """Build and start the release-check worker; returns it for the caller."""
    worker = UpdateCheckWorker(settings, on_notice, **kwargs)
    worker.start()
    return worker
