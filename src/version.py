"""Monitor version and release repo for source checkouts and packaged releases."""

import re
import subprocess
import sys
from functools import cache
from pathlib import Path
from urllib.parse import urlparse

VERSION_FILE = "monitor-version.txt"
REPO_FILE = "monitor-repo.txt"

_GITHUB_HOST = "github.com"
# GitHub owner and repo names: start with a letter or digit, then letters,
# digits, dots, underscores or hyphens. Rejects traversal ("..", "/") and any
# other separator by construction.
_REPO_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def resolve_git_version(root: Path) -> str | None:
    """Use a release tag on HEAD, never a tag from an earlier commit."""
    for args in (
        ["describe", "--tags", "--exact-match", "--match", "v[0-9]*", "HEAD"],
        ["rev-parse", "--short=7", "HEAD"],
    ):
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=root,
                capture_output=True,
                text=True,
                check=True,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if version := result.stdout.strip():
            return version
    return None


@cache
def get_monitor_version() -> str | None:
    if getattr(sys, "frozen", False):
        try:
            return (Path(sys._MEIPASS) / VERSION_FILE).read_text(
                encoding="utf-8"
            ).strip() or None
        except OSError:
            return None
    return resolve_git_version(Path(__file__).resolve().parents[1])


def valid_repo_slug(slug: str | None) -> str | None:
    """The normalized `owner/name`, or None when *slug* is not a valid repo.

    Used for both a parsed remote and the packaged ``monitor-repo.txt``, so a
    hand-edited or hostile value never becomes a GitHub query.
    """
    if not isinstance(slug, str):
        return None
    text = slug.strip().strip("/")
    if text.endswith(".git"):
        text = text[: -len(".git")]
    parts = text.split("/")
    if len(parts) != 2:
        return None
    owner, name = parts
    if not _REPO_SEGMENT.fullmatch(owner) or not _REPO_SEGMENT.fullmatch(name):
        return None
    return f"{owner}/{name}"


def repo_slug(remote_url: str | None) -> str | None:
    """The `owner/name` of a GitHub remote URL, or None when it isn't one.

    Accepts the HTTPS and SSH forms `git` reports — ``https://github.com/o/r.git``,
    ``git@github.com:o/r.git`` and ``ssh://git@github.com/o/r.git`` — and rejects
    any other host, traversal, or extra path components.
    """
    if not isinstance(remote_url, str) or not remote_url.strip():
        return None
    text = remote_url.strip()
    if "://" in text:
        parsed = urlparse(text)
        if (parsed.hostname or "").lower() != _GITHUB_HOST:
            return None
        return valid_repo_slug(parsed.path)
    if "@" in text and ":" in text:  # scp-style: git@github.com:owner/repo.git
        host, _, path = text.partition(":")
        if host.rsplit("@", 1)[-1].lower() != _GITHUB_HOST:
            return None
        return valid_repo_slug(path)
    return None


def resolve_git_repo(root: Path) -> str | None:
    """The repo's GitHub `owner/name` from the origin remote, if any."""
    try:
        result = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return repo_slug(result.stdout)


@cache
def get_release_repo() -> str | None:
    """The GitHub repo this build was cut from, for the release check."""
    if getattr(sys, "frozen", False):
        try:
            text = (Path(sys._MEIPASS) / REPO_FILE).read_text(encoding="utf-8")
        except OSError:
            return None
        return valid_repo_slug(text)
    return resolve_git_repo(Path(__file__).resolve().parents[1])
