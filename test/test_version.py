import subprocess
from unittest.mock import patch

import pytest

from src.version import (
    REPO_FILE,
    VERSION_FILE,
    get_monitor_version,
    get_release_repo,
    repo_slug,
    resolve_git_repo,
    resolve_git_version,
    valid_repo_slug,
)


def test_release_tag_has_priority(tmp_path):
    with patch("src.version.subprocess.run") as run:
        run.return_value.stdout = "v1.20\n"
        assert resolve_git_version(tmp_path) == "v1.20"
    run.assert_called_once()
    assert "--exact-match" in run.call_args.args[0]


def test_untagged_checkout_uses_commit(tmp_path):
    tag_missing = subprocess.CalledProcessError(128, "git describe")
    sha = "abc123d"
    with patch(
        "src.version.subprocess.run",
        side_effect=[tag_missing, subprocess.CompletedProcess("git", 0, stdout=sha)],
    ) as run:
        assert resolve_git_version(tmp_path) == sha
    assert run.call_args.args[0] == ["git", "rev-parse", "--short=7", "HEAD"]


def test_version_is_unknown_without_git(tmp_path):
    with patch("src.version.subprocess.run", side_effect=FileNotFoundError):
        assert resolve_git_version(tmp_path) is None


@pytest.mark.parametrize("version", ["v1.20", "abc123d", None])
def test_frozen_build_reads_packaged_version_only(tmp_path, monkeypatch, version):
    monkeypatch.setattr("sys.frozen", True, raising=False)
    monkeypatch.setattr("sys._MEIPASS", str(tmp_path), raising=False)
    if version:
        (tmp_path / VERSION_FILE).write_text(version, encoding="utf-8")
    get_monitor_version.cache_clear()
    try:
        with patch("src.version.subprocess.run") as run:
            assert get_monitor_version() == version
        run.assert_not_called()
    finally:
        get_monitor_version.cache_clear()


@pytest.mark.parametrize(
    ("remote", "slug"),
    [
        (
            "https://github.com/kevinnio/palworld-monitor.git",
            "kevinnio/palworld-monitor",
        ),
        ("https://github.com/kevinnio/palworld-monitor", "kevinnio/palworld-monitor"),
        ("git@github.com:kevinnio/palworld-monitor.git", "kevinnio/palworld-monitor"),
        (
            "ssh://git@github.com/kevinnio/palworld-monitor.git",
            "kevinnio/palworld-monitor",
        ),
        ("https://github.com/owner/repo.git/", "owner/repo"),
        ("HTTPS://GITHUB.COM/owner/repo.git", "owner/repo"),
        ("not-a-url", None),
        ("https://github.com/only-one-part", None),
        ("", None),
        (None, None),
        # Non-GitHub and hostile remotes must never become a GitHub query.
        ("https://gitlab.com/owner/repo.git", None),
        ("git@gitlab.com:owner/repo.git", None),
        ("ssh://git@bitbucket.org/owner/repo.git", None),
        ("https://github.com.evil.com/owner/repo.git", None),
        ("https://notgithub.com/owner/repo.git", None),
        ("git@github.com.evil.com:owner/repo.git", None),
        # Traversal and extra path components are rejected.
        ("https://github.com/owner/../repo.git", None),
        ("https://github.com/owner/repo/extra.git", None),
        ("https://github.com/a/b/c.git", None),
        ("git@github.com:owner/repo/extra.git", None),
    ],
)
def test_repo_slug_parses_git_remote_urls(remote, slug):
    assert repo_slug(remote) == slug


@pytest.mark.parametrize(
    ("slug", "expected"),
    [
        ("kevinnio/palworld-monitor", "kevinnio/palworld-monitor"),
        ("kevinnio/palworld-monitor.git", "kevinnio/palworld-monitor"),
        ("owner/repo/extra", None),
        ("owner/../repo", None),
        ("gitlab.com/owner/repo", None),
        ("owner", None),
        ("owner//repo", None),
        ("owner/", None),
        (" /owner/repo/ ", "owner/repo"),
        ("", None),
        (None, None),
        (123, None),
    ],
)
def test_valid_repo_slug_rejects_hostile_or_malformed_input(slug, expected):
    assert valid_repo_slug(slug) == expected


def test_resolve_git_repo_reads_the_origin_remote(tmp_path):
    with patch("src.version.subprocess.run") as run:
        run.return_value.stdout = "https://github.com/kevinnio/palworld-monitor.git\n"
        assert resolve_git_repo(tmp_path) == "kevinnio/palworld-monitor"
    assert run.call_args.args[0] == ["git", "config", "--get", "remote.origin.url"]


def test_resolve_git_repo_rejects_a_non_github_remote(tmp_path):
    with patch("src.version.subprocess.run") as run:
        run.return_value.stdout = "https://gitlab.com/owner/repo.git\n"
        assert resolve_git_repo(tmp_path) is None


def test_resolve_git_repo_is_unknown_without_git(tmp_path):
    with patch("src.version.subprocess.run", side_effect=FileNotFoundError):
        assert resolve_git_repo(tmp_path) is None


def test_frozen_build_reads_packaged_repo_only(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.frozen", True, raising=False)
    monkeypatch.setattr("sys._MEIPASS", str(tmp_path), raising=False)
    (tmp_path / REPO_FILE).write_text("kevinnio/palworld-monitor", encoding="utf-8")
    get_release_repo.cache_clear()
    try:
        with patch("src.version.subprocess.run") as run:
            assert get_release_repo() == "kevinnio/palworld-monitor"
        run.assert_not_called()
    finally:
        get_release_repo.cache_clear()


@pytest.mark.parametrize(
    "slug", ["gitlab.com/owner/repo", "owner/repo/extra", "owner/../repo"]
)
def test_frozen_build_rejects_a_hostile_packaged_slug(tmp_path, monkeypatch, slug):
    monkeypatch.setattr("sys.frozen", True, raising=False)
    monkeypatch.setattr("sys._MEIPASS", str(tmp_path), raising=False)
    (tmp_path / REPO_FILE).write_text(slug, encoding="utf-8")
    get_release_repo.cache_clear()
    try:
        assert get_release_repo() is None
    finally:
        get_release_repo.cache_clear()


def test_frozen_build_without_packaged_repo_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.frozen", True, raising=False)
    monkeypatch.setattr("sys._MEIPASS", str(tmp_path), raising=False)
    get_release_repo.cache_clear()
    try:
        assert get_release_repo() is None
    finally:
        get_release_repo.cache_clear()
