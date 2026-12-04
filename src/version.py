"""Monitor version and release repo for source checkouts and packaged releases."""

import subprocess
import sys
from functools import cache
from pathlib import Path
from urllib.parse import urlparse

VERSION_FILE = "monitor-version.txt"
REPO_FILE = "monitor-repo.txt"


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


def repo_slug(remote_url: str | None) -> str | None:
    """The `owner/name` of a GitHub remote URL, or None when it isn't one.

    Accepts the HTTPS and SSH forms `git` reports: ``https://github.com/o/r.git``,
    ``git@github.com:o/r.git`` and ``ssh://git@github.com/o/r.git``.
    """
    if not remote_url:
        return None
    text = str(remote_url).strip()
    if not text:
        return None
    if "://" not in text and "@" in text and ":" in text:
        text = text.rsplit(":", 1)[-1]  # scp-style: git@github.com:owner/repo.git
    else:
        text = urlparse(text).path
    text = text.strip("/")
    if text.endswith(".git"):
        text = text[: -len(".git")]
    parts = [part for part in text.split("/") if part]
    if len(parts) < 2:
        return None
    return f"{parts[-2]}/{parts[-1]}"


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
            return (Path(sys._MEIPASS) / REPO_FILE).read_text(
                encoding="utf-8"
            ).strip() or None
        except OSError:
            return None
    return resolve_git_repo(Path(__file__).resolve().parents[1])
