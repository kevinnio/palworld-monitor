"""One-shot check at startup for a newer monitor release on GitHub.

Runs on a daemon thread with a short timeout, so it never blocks or delays
startup, and it never raises: offline, rate-limited, and malformed responses
all resolve to no notice. Exactly one request to the public releases API, with
no identifiers and no telemetry.
"""

import logging
import threading
from dataclasses import dataclass
from urllib.parse import quote

import requests
from packaging.version import InvalidVersion, Version

from src.version import get_monitor_version, get_release_repo

logger = logging.getLogger(__name__)

RELEASES_API_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class UpdateNotice:
    """A newer release, with the running version and where to get it."""

    current: str
    latest: str
    url: str


def releases_url(repo: str) -> str:
    """The public releases API URL for *repo* (`owner/name`), path segments quoted."""
    owner, _, name = repo.partition("/")
    return (
        "https://api.github.com/repos/"
        f"{quote(owner, safe='')}/{quote(name, safe='')}/releases/latest"
    )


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
    """Return `(tag_name, html_url)` for the latest release, or `(None, None)`.

    Any failure — offline, rate-limited, an HTTP error, a malformed body, or a
    non-string field — returns no release instead of raising.
    """
    try:
        response = get(releases_url(repo), timeout=timeout)
        response.raise_for_status()
        data = response.json()
    except Exception:
        logger.debug("Release check failed")
        return None, None
    if not isinstance(data, dict):
        return None, None
    tag = data.get("tag_name")
    url = data.get("html_url")
    if not isinstance(tag, str) or not tag.strip():
        return None, None
    if not isinstance(url, str) or not url.strip():
        return None, None
    return tag, url


def check_for_update(
    current_version=None,
    repo=None,
    get=requests.get,
    timeout=RELEASES_API_TIMEOUT_SECONDS,
):
    """Return an `UpdateNotice` when a newer release exists, else None.

    Never raises: a missing version, an unparseable tag, or a failed request
    all mean no notice.
    """
    if not repo:
        return None
    current = current_version or get_monitor_version()
    if not current:
        return None
    latest, url = fetch_latest_release(repo, get=get, timeout=timeout)
    if not latest or not url:
        return None
    if not newer_release(current, latest):
        return None
    return UpdateNotice(current=current, latest=latest, url=url)


def run_update_check():
    """Resolve the repo and log a notice when a newer release is available."""
    try:
        notice = check_for_update(repo=get_release_repo())
    except Exception:
        return  # the check itself catches; never let the caller raise
    if notice is None:
        return
    logger.info(
        "A newer monitor release is available: %s -> %s (%s)",
        notice.current,
        notice.latest,
        notice.url,
    )


# The old private name, kept for callers that imported it.
_run_check = run_update_check


def start_update_check():
    """Run the release check on a daemon thread, off the startup path.

    The app itself schedules :func:`run_update_check` on the lifecycle aux
    worker; this standalone thread remains for tests and direct callers.
    """
    thread = threading.Thread(target=run_update_check, name="update-check", daemon=True)
    thread.start()
    return thread
