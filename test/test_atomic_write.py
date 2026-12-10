"""
Tests for the whole-file replacement every app-owned state file writes through.

App-owned state is replaced whole, never written in place: a temp file in the
target's own folder, then `os.replace`. These tests are the contract itself,
independent of the roster and banlist callers that use it.
"""

import pytest
import sys
import os
import json
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src import atomic_write


def directory_names(directory):
    """Every file name left in a test directory."""
    return sorted(entry.name for entry in directory.iterdir())


class TestWholeReplacement:
    """The target file is only ever seen whole: the previous content, or the new one."""

    def test_a_replacement_lands_as_the_target_file_alone(self, tmp_path):
        target = tmp_path / "players.json"
        target.write_text('{"version": 1, "players": {}}', encoding="utf-8")

        atomic_write.replace_json(
            str(target),
            {"version": 1, "players": {"111": {"name": "Kévin"}}},
            prefix=".players.json.",
            suffix=".tmp",
        )

        written = target.read_text(encoding="utf-8")
        assert "Kévin" in written
        assert json.loads(written) == {
            "version": 1,
            "players": {"111": {"name": "Kévin"}},
        }
        assert directory_names(tmp_path) == ["players.json"]

    def test_the_temp_file_is_renamed_from_the_targets_own_directory(self, tmp_path):
        """`os.replace` is a rename in the target's folder, honoring caller prefix/suffix."""
        target = tmp_path / "players.json"
        target.write_text("previous\n", encoding="utf-8")
        real_replace = os.replace
        renames = []

        def record_rename(source, destination):
            renames.append(
                (os.path.dirname(source), os.path.basename(source), destination)
            )
            return real_replace(source, destination)

        with patch("src.atomic_write.os.replace", side_effect=record_rename):
            atomic_write.replace_text(
                str(target), ["new\n"], prefix=".players.json.", suffix=".tmp"
            )

        assert len(renames) == 1
        src_dir, src_name, dest = renames[0]
        assert src_dir == str(tmp_path)
        assert dest == str(target)
        assert src_name.startswith(".players.json.")
        assert src_name.endswith(".tmp")
        assert target.read_text(encoding="utf-8") == "new\n"

    def test_the_target_reads_whole_while_the_write_is_under_way(self, tmp_path):
        """A reader of the target mid-write sees the previous content, never a half file."""
        target = tmp_path / "players.json"
        target.write_text("previous\n", encoding="utf-8")
        observed = []

        def lines_to_write():
            # Iterated as the write happens, so this reads the target mid-write.
            observed.append(target.read_text(encoding="utf-8"))
            yield "new\n"

        atomic_write.replace_text(str(target), lines_to_write())

        assert observed == ["previous\n"]
        assert target.read_text(encoding="utf-8") == "new\n"

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Windows keeps only the read-only bit"
    )
    def test_a_replacement_keeps_the_targets_permission_bits(self, tmp_path):
        """`tempfile` creates 0600; the file it replaces must not narrow to that.

        The server's own banlist may be group-writable for the account running
        PalServer, and a replacement that dropped that would lock it out.
        """
        target = tmp_path / "banlist.txt"
        target.write_text("steam_1\n", encoding="utf-8")
        os.chmod(target, 0o664)

        atomic_write.replace_text(str(target), ["steam_1\n", "steam_2\n"])

        assert (os.stat(target).st_mode & 0o777) == 0o664

    def test_a_relative_path_resolves_against_the_working_directory(
        self, tmp_path, monkeypatch
    ):
        """The app runs with its own folder as the working directory; a state file's
        relative path lands there, in the folder its replacement is written in."""
        monkeypatch.chdir(tmp_path)

        resolved = atomic_write.target_directory("players.json")
        assert os.path.isabs(resolved)
        assert os.path.normcase(resolved) == os.path.normcase(str(tmp_path))


class TestFailedReplacement:
    """A failed write leaves the file the next reader opens, and nothing else."""

    def test_a_failed_rename_keeps_the_previous_file_and_leaves_no_temp(self, tmp_path):
        target = tmp_path / "players.json"
        target.write_text("previous\n", encoding="utf-8")

        with patch(
            "src.atomic_write.os.replace",
            side_effect=PermissionError("access denied"),
        ):
            with pytest.raises(PermissionError):
                atomic_write.replace_text(
                    str(target), ["new\n"], prefix=".players.json.", suffix=".tmp"
                )

        assert target.read_text(encoding="utf-8") == "previous\n"
        assert directory_names(tmp_path) == ["players.json"]

    def test_a_kill_mid_write_leaves_the_previous_file_and_no_temp(
        self, tmp_path, monkeypatch
    ):
        """A process stopped while the content was being written is a failure, not a stray file."""
        target = tmp_path / "players.json"
        target.write_text('{"version": 1, "players": {}}', encoding="utf-8")

        def stop_the_process_midway(_payload, file, **_kwargs):
            file.write('{"version": 1, "players": {"76561198000000002"')
            file.flush()
            raise SystemExit(0)

        monkeypatch.setattr("src.atomic_write.json.dump", stop_the_process_midway)

        with pytest.raises(SystemExit):
            atomic_write.replace_json(
                str(target),
                {"version": 1, "players": {"76561198000000002": {"name": "Bob"}}},
                prefix=".players.json.",
                suffix=".tmp",
            )

        assert json.loads(target.read_text(encoding="utf-8")) == {
            "version": 1,
            "players": {},
        }
        assert directory_names(tmp_path) == ["players.json"]

    def test_a_missing_directory_is_the_callers_to_create(self, tmp_path):
        """The helper writes only where the caller says the folder exists."""
        target = tmp_path / "data" / "players.json"

        with pytest.raises(FileNotFoundError):
            atomic_write.replace_text(str(target), ["new\n"])

        assert not (tmp_path / "data").exists()
        assert directory_names(tmp_path) == []
