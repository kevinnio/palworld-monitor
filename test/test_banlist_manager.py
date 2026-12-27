"""
Tests for the BanlistManager module.
"""

import pytest
import sys
import os
import logging
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.banlist_manager import BanlistManager
from src.events import EventBus

# File permissions only restrict a non-root POSIX user; root bypasses them.
POSIX_PERMISSIONS_ENFORCED = os.name != "nt" and os.geteuid() != 0


class TestBanlistManager:
    """Test suite for BanlistManager class."""

    @pytest.mark.parametrize(
        "exe_dir", [".", "Pal/Binaries/Win64", "Pal/Binaries/Linux"]
    )
    @pytest.mark.parametrize("exists", [False, True])
    def test_detects_native_banlist(self, tmp_path, settings, exe_dir, exists):
        binaries = tmp_path / "Pal/Binaries"
        binaries.mkdir(parents=True)
        native = tmp_path / "Pal/Saved/SaveGames/banlist.txt"
        if exists:
            native.parent.mkdir(parents=True)
            native.write_text("steam_123,UID123\n")

        settings.palserver.exePath = str(tmp_path / exe_dir / "PalServer.exe")
        manager = BanlistManager(EventBus(), settings)

        assert manager.banlist_path == str(native)
        assert manager.get_banned_players() == (["steam_123"] if exists else [])

    def test_detects_lgsm_banlist_under_serverfiles(self, tmp_path, settings):
        serverfiles = tmp_path / "serverfiles/Pal/Binaries/Linux"
        serverfiles.mkdir(parents=True)
        settings.palserver.exePath = str(tmp_path / "pwserver")

        manager = BanlistManager(EventBus(), settings)

        assert manager.banlist_path == str(
            tmp_path / "serverfiles/Pal/Saved/SaveGames/banlist.txt"
        )

    def test_default_banlist_is_next_to_the_server_when_nothing_is_found(
        self, tmp_path, settings, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        settings.palserver.exePath = "python"

        manager = BanlistManager(EventBus(), settings)

        # The e2e dummy and any unrecognized layout rely on this: no Pal tree,
        # so the banlist stays a plain banlist.txt next to the executable.
        assert manager.banlist_path == str(tmp_path / "banlist.txt")

    def test_native_pairs_are_unique_ids(self, tmp_path, settings):
        path = tmp_path / "banlist.txt"
        path.write_text(
            "# Bans\n\n  steam_123,UID123  \nsteam_123\n\n steam_456,UID456 \n"
        )
        manager = BanlistManager(EventBus(), settings, str(path))

        assert manager.get_banned_players() == ["steam_123", "steam_456"]
        assert manager.is_banned("steam_123") is True
        assert manager.is_banned("steam_999") is False

    def test_native_layout_does_not_use_stale_legacy_banlist(self, tmp_path, settings):
        binaries = tmp_path / "Pal/Binaries/Win64"
        binaries.mkdir(parents=True)
        (binaries / "banlist.txt").write_text("steam_stale\n")
        settings.palserver.exePath = str(binaries / "PalServer.exe")

        manager = BanlistManager(EventBus(), settings)

        assert manager.banlist_path == str(tmp_path / "Pal/Saved/SaveGames/banlist.txt")

    @pytest.mark.parametrize("steam_id", ["", "steam_123,UID", "steam_123\nsteam_456"])
    def test_invalid_id_does_not_change_file(self, tmp_path, steam_id, settings):
        path = tmp_path / "banlist.txt"
        path.write_text("steam_123,UID123\n")
        manager = BanlistManager(EventBus(), settings, str(path))

        assert manager.add_ban(steam_id) is False
        assert manager.remove_ban(steam_id) is False
        assert path.read_text() == "steam_123,UID123\n"

    def test_add_preserves_native_entries_and_comments(self, tmp_path, settings):
        path = tmp_path / "banlist.txt"
        original = "# Bans\nsteam_123,UID123"
        path.write_text(original)
        server = FakeBanServer(banlist_path=str(path))
        manager = BanlistManager(EventBus(), settings, str(path), client=server)

        assert manager.add_ban("steam_123") is True
        assert path.read_text() == original
        assert manager.add_ban("steam_456") is True
        assert path.read_text() == original + "\nsteam_456\n"

    def test_remove_preserves_other_native_entries(self, tmp_path, settings):
        path = tmp_path / "banlist.txt"
        path.write_text("# Bans\nsteam_123,UID123\nsteam_123\n\nsteam_456,UID456\n")
        server = FakeBanServer(banlist_path=str(path))
        manager = BanlistManager(EventBus(), settings, str(path), client=server)

        assert manager.remove_ban("steam_123") is True
        assert manager.remove_ban("nonexistent") is True
        assert path.read_text() == "# Bans\n\nsteam_456,UID456\n"

    @pytest.mark.parametrize("action", ["add_ban", "remove_ban"])
    def test_read_failure_does_not_overwrite_bans(self, tmp_path, action, settings):
        path = tmp_path / "banlist.txt"
        path.write_text("steam_123,UID123\n")
        manager = BanlistManager(EventBus(), settings, str(path))

        with patch.object(
            manager, "_read_lines", side_effect=PermissionError("read denied")
        ):
            assert getattr(manager, action)("steam_123") is False

        assert path.read_text() == "steam_123,UID123\n"

    def test_monitor_never_replaces_the_server_banlist(self, tmp_path, settings):
        path = tmp_path / "banlist.txt"
        path.write_text("steam_123,UID123\nsteam_456,UID456\n")
        server = FakeBanServer(banlist_path=str(path))
        manager = BanlistManager(EventBus(), settings, str(path), client=server)

        with patch("src.banlist_manager.os.replace") as replace:
            assert manager.remove_ban("steam_123") is True

        replace.assert_not_called()
        assert path.read_text() == "steam_456,UID456\n"

    def test_notification_does_not_hold_file_lock(self, tmp_path, settings):
        import threading
        from src.events import Event

        bus = EventBus()
        path = tmp_path / "banlist.txt"
        server = FakeBanServer(banlist_path=str(path))
        manager = BanlistManager(bus, settings, str(path), client=server)
        read_done = threading.Event()
        observed = []

        def subscriber(data):
            worker = threading.Thread(
                target=lambda: (manager.get_banned_players(), read_done.set())
            )
            worker.start()
            observed.append(read_done.wait(1))
            worker.join(timeout=1)

        bus.subscribe(Event.BAN_ADDED, subscriber)
        assert manager.add_ban("steam_123") is True
        assert observed == [True]

    def test_get_banned_players_empty_file(self, tmp_path, settings):
        """Test reading from empty banlist file."""
        path = tmp_path / "banlist.txt"
        path.write_text("")
        manager = BanlistManager(
            settings=settings, bus=EventBus(), banlist_path=str(path)
        )
        assert manager.get_banned_players() == []

    def test_unreadable_file_is_unknown_not_empty(self, tmp_path, settings):
        path = tmp_path / "banlist.txt"
        path.write_text("steam_123\n")
        manager = BanlistManager(EventBus(), settings, str(path))

        with patch.object(
            manager, "_read_lines", side_effect=PermissionError("read denied")
        ):
            assert manager.get_banned_players() is None
            assert manager.is_banned("steam_123") is None

    @pytest.mark.parametrize(
        "rel_path,create",
        [
            ("banlist.txt", True),
            ("banlist.txt", False),
            ("missing/dir/banlist.txt", False),
        ],
    )
    def test_access_warnings_writable_targets(
        self, tmp_path, settings, rel_path, create
    ):
        path = tmp_path / rel_path
        if create:
            path.write_text("steam_123,UID123\n")

        assert BanlistManager(EventBus(), settings, str(path)).access_warnings() == []

    @pytest.mark.skipif(
        not POSIX_PERMISSIONS_ENFORCED, reason="needs a non-root POSIX account"
    )
    def test_access_warnings_unreadable_file(self, tmp_path, settings):
        path = tmp_path / "banlist.txt"
        path.write_text("")
        path.chmod(0o200)  # appendable, but not readable

        warnings = BanlistManager(EventBus(), settings, str(path)).access_warnings()

        assert len(warnings) == 1
        assert "Cannot read" in warnings[0]
        import getpass

        assert f"running as user '{getpass.getuser()}'" in warnings[0]

    @pytest.mark.skipif(
        not POSIX_PERMISSIONS_ENFORCED, reason="needs a non-root POSIX account"
    )
    def test_unwritable_file_does_not_disable_rest_mutations(self, tmp_path, settings):
        path = tmp_path / "banlist.txt"
        path.write_text("")
        path.chmod(0o400)  # readable, but not writable by the monitor

        assert BanlistManager(EventBus(), settings, str(path)).access_warnings() == []

    def test_access_warnings_no_banlist_path(self, settings):
        settings.palserver.exePath = None

        warnings = BanlistManager(EventBus(), settings).access_warnings()

        assert len(warnings) == 1
        assert "not found" in warnings[0]

    @pytest.mark.parametrize(
        "web_enabled, player_tracking",
        [(False, True), (True, False)],
    )
    def test_startup_warning_skipped_when_feature_disabled(
        self, tmp_path, settings, monkeypatch, caplog, web_enabled, player_tracking
    ):
        settings.web.enabled = web_enabled
        settings.playerTracking.enabled = player_tracking
        monkeypatch.setattr(
            BanlistManager, "access_warnings", lambda _self: ["banlist problem"]
        )

        with caplog.at_level(logging.WARNING):
            BanlistManager(EventBus(), settings, str(tmp_path / "banlist.txt"))

        assert "banlist problem" not in caplog.text

    def test_startup_warning_logged_when_features_enabled(
        self, tmp_path, settings, monkeypatch, caplog
    ):
        settings.web.enabled = True
        settings.playerTracking.enabled = True
        monkeypatch.setattr(
            BanlistManager, "access_warnings", lambda _self: ["banlist problem"]
        )

        with caplog.at_level(logging.WARNING):
            BanlistManager(EventBus(), settings, str(tmp_path / "banlist.txt"))

        assert "banlist problem" in caplog.text


class FakeBanServer:
    """A PalServer stand-in whose ban set is readable.

    PalServer's REST API has no endpoint listing bans, so a real
    ``RestClient.get_banned_players()`` always answers None. This fake supplies
    the ban set the reconciliation is written for.
    """

    def __init__(self, banned=(), accepts=True, readable=True, banlist_path=None):
        self.banned = list(banned)
        self.accepts = accepts
        self.readable = readable
        self.calls = []
        self.banlist_path = banlist_path

    def _update_file(self, steam_id, banned):
        if self.banlist_path is None:
            return
        try:
            with open(self.banlist_path, encoding="utf-8") as handle:
                lines = handle.readlines()
        except FileNotFoundError:
            lines = []
        ids = [line.split(",", 1)[0].strip() for line in lines if line.strip()]
        if banned:
            if steam_id not in ids:
                if lines and not lines[-1].endswith("\n"):
                    lines[-1] += "\n"
                lines.append(f"{steam_id}\n")
        else:
            lines = [
                line for line in lines if line.split(",", 1)[0].strip() != steam_id
            ]
        with open(self.banlist_path, "w", encoding="utf-8") as handle:
            handle.writelines(lines)

    def ban_player(self, player):
        self.calls.append(("ban", player["steam_id"]))
        if not self.accepts:
            return False
        self.banned.append(player["steam_id"])
        self._update_file(player["steam_id"], banned=True)
        return True

    def unban_player(self, player):
        self.calls.append(("unban", player["steam_id"]))
        if not self.accepts:
            return False
        self.banned = [s for s in self.banned if s != player["steam_id"]]
        self._update_file(player["steam_id"], banned=False)
        return True

    def get_banned_players(self):
        return list(self.banned) if self.readable else None


class TestBanOwnershipAndReconciliation:
    """The monitor coordinates bans through REST and never replaces the file."""

    NATIVE = "# Bans\nsteam_123,UID123\nsteam_456,UID456\n"

    def managed(self, tmp_path, client, settings, content=NATIVE):
        """A manager over a real file, plus that file."""
        path = tmp_path / "banlist.txt"
        path.write_text(content)
        if hasattr(client, "banlist_path"):
            client.banlist_path = str(path)
        return BanlistManager(EventBus(), settings, str(path), client=client), path

    def recorded(self, manager):
        """Every ban event the manager publishes, in order."""
        from src.events import Event

        events = []
        manager.bus.subscribe(
            Event.BAN_ADDED, lambda data: events.append(("added", data["steam_id"]))
        )
        manager.bus.subscribe(
            Event.BAN_REMOVED,
            lambda data: events.append(("removed", data["steam_id"])),
        )
        return events

    def test_apply_server_bans_converges_in_both_directions(
        self, tmp_path, caplog, settings
    ):
        server = FakeBanServer(banned=["steam_123", "steam_789"])
        manager, path = self.managed(tmp_path, server, settings)
        events = self.recorded(manager)

        with caplog.at_level(logging.INFO):
            report = manager.apply_server_bans(server.banned)

        assert (report.ok, report.reconciled) == (True, True)
        assert report.added == ["steam_789"]
        assert report.removed == ["steam_456"]
        assert path.read_text() == "# Bans\nsteam_123,UID123\nsteam_789\n"
        assert events == [("removed", "steam_456"), ("added", "steam_789")]
        assert any(r.levelno == logging.INFO for r in caplog.records)

    def test_apply_server_bans_leaves_a_matching_file_untouched(
        self, tmp_path, settings
    ):
        manager, path = self.managed(tmp_path, FakeBanServer(), settings)

        report = manager.apply_server_bans(["steam_456", "steam_123"])

        assert (report.ok, report.added, report.removed) == (True, [], [])
        assert path.read_text() == self.NATIVE

    def test_apply_server_bans_drops_every_entry_the_server_no_longer_bans(
        self, tmp_path, settings
    ):
        content = "# Bans\nsteam_123,UID123\nsteam_123\nsteam_456\n"
        manager, path = self.managed(
            tmp_path, FakeBanServer(), settings=settings, content=content
        )

        report = manager.apply_server_bans([])

        assert report.removed == ["steam_123", "steam_456"]
        assert path.read_text() == "# Bans\n"

    def test_apply_server_bans_ignores_ids_that_cannot_be_stored(
        self, tmp_path, settings
    ):
        manager, path = self.managed(tmp_path, FakeBanServer(), settings)

        report = manager.apply_server_bans(
            ["steam_789,UID789", "steam_123", "steam_789"]
        )

        assert report.ok is True
        assert report.added == ["steam_789"]
        assert report.removed == ["steam_456"]
        assert path.read_text() == "# Bans\nsteam_123,UID123\nsteam_789\n"

    def test_unreadable_file_does_not_trigger_reconciliation(self, tmp_path, settings):
        manager, path = self.managed(tmp_path, FakeBanServer(), settings)

        with patch.object(
            manager, "_read_lines", side_effect=PermissionError("read denied")
        ):
            report = manager.apply_server_bans(["steam_123", "steam_789"])

        assert report.ok is False
        assert "read failed" in report.reason
        assert path.read_text() == self.NATIVE

    def test_sync_reports_the_server_list_and_leaves_the_file_alone(
        self, tmp_path, settings
    ):
        """The sync path is complete; PalServer gives no ban list to converge with."""
        manager, path = self.managed(tmp_path, FakeBanServer(readable=False), settings)

        report = manager.sync_with_server()

        assert (report.ok, report.reconciled) == (False, False)
        assert "not readable" in report.reason
        assert path.read_text() == self.NATIVE

    def test_ban_writes_the_file_after_the_server_accepts(self, tmp_path, settings):
        server = FakeBanServer(banned=["steam_123"])
        manager, path = self.managed(tmp_path, server, settings)
        events = self.recorded(manager)

        assert manager.ban("steam_789") is True

        assert ("ban", "steam_789") in server.calls
        assert path.read_text() == self.NATIVE + "steam_789\n"
        assert events == [("added", "steam_789")]

    def test_ban_preserves_a_line_the_server_appended(self, tmp_path, settings):
        """The monitor never replaces a line PalServer appended."""
        server = FakeBanServer(banned=["steam_123"])
        manager, path = self.managed(tmp_path, server, settings)
        from_server = self.NATIVE + "steam_777\n"
        path.write_text(from_server)

        assert manager.ban("steam_789") is True

        assert path.read_text() == from_server + "steam_789\n"

    def test_rest_mutation_does_not_write_the_monitor_file(self, tmp_path, settings):
        server = FakeBanServer(banned=["steam_123"], banlist_path=None)
        manager, path = self.managed(tmp_path, server, settings)
        server.banlist_path = None
        events = self.recorded(manager)

        assert manager.ban("steam_789") is True

        assert path.read_text() == self.NATIVE
        assert events == [("added", "steam_789")]

    def test_monitor_does_not_create_the_server_banlist_directory(
        self, tmp_path, settings
    ):
        server = FakeBanServer(banned=["steam_123"])
        path = tmp_path / "missing" / "banlist.txt"
        manager = BanlistManager(EventBus(), settings, str(path), client=server)

        assert manager.ban("steam_789") is True
        assert not path.parent.exists()

    def test_refused_server_ban_writes_nothing(self, tmp_path, settings):
        server = FakeBanServer(accepts=False)
        manager, path = self.managed(tmp_path, server, settings)
        events = self.recorded(manager)

        assert manager.ban("steam_789") is False

        assert path.read_text() == self.NATIVE
        assert events == []

    def test_unban_reconciles_the_file_with_the_server(self, tmp_path, settings):
        server = FakeBanServer(banned=["steam_123", "steam_456"])
        manager, path = self.managed(tmp_path, server, settings)
        events = self.recorded(manager)

        assert manager.unban("steam_123") is True

        assert ("unban", "steam_123") in server.calls
        assert path.read_text() == "# Bans\nsteam_456,UID456\n"
        assert events == [("removed", "steam_123")]

    def test_unban_fails_when_the_server_keeps_banning_the_player(
        self, tmp_path, settings
    ):
        """A 200 that leaves the player banned is not an unban."""

        class KeepsBanning(FakeBanServer):
            def unban_player(self, player):
                self.calls.append(("unban", player["steam_id"]))
                return True

        server = KeepsBanning(banned=["steam_123"])
        manager, path = self.managed(tmp_path, server, settings)
        events = self.recorded(manager)

        assert manager.unban("steam_123") is False

        assert manager.is_banned("steam_123") is True
        assert path.read_text() == self.NATIVE
        assert events == []

    def test_unban_without_a_server_list_drops_only_the_target(
        self, tmp_path, caplog, settings
    ):
        server = FakeBanServer(banned=["steam_123", "steam_456"], readable=False)
        manager, path = self.managed(tmp_path, server, settings)

        with caplog.at_level(logging.INFO):
            assert manager.unban("steam_123") is True

        assert path.read_text() == "# Bans\nsteam_456,UID456\n"
        assert any(r.levelno == logging.INFO for r in caplog.records)

    def test_refused_server_unban_writes_nothing(self, tmp_path, settings):
        server = FakeBanServer(accepts=False)
        manager, path = self.managed(tmp_path, server, settings)
        events = self.recorded(manager)

        assert manager.unban("steam_123") is False

        assert path.read_text() == self.NATIVE
        assert events == []

    @pytest.mark.parametrize("action", ["ban", "unban"])
    def test_ban_needs_a_rest_client(self, tmp_path, action, settings):
        manager, path = self.managed(tmp_path, settings=settings, client=None)

        assert getattr(manager, action)("steam_123") is False
        assert path.read_text() == self.NATIVE

    @pytest.mark.parametrize("action", ["ban", "unban"])
    def test_invalid_id_never_reaches_the_server(self, tmp_path, action, settings):
        server = FakeBanServer()
        manager, path = self.managed(tmp_path, server, settings)

        assert getattr(manager, action)("steam_123,UID") is False

        assert server.calls == []
        assert path.read_text() == self.NATIVE

    def test_reconcile_publishes_outside_the_file_lock(self, tmp_path, settings):
        import threading

        from src.events import Event

        server = FakeBanServer(banned=["steam_789"])
        manager, path = self.managed(tmp_path, server, settings)
        read_done = threading.Event()
        observed = []

        def subscriber(data):
            # A notification that held the file lock would block this reader.
            worker = threading.Thread(
                target=lambda: (manager.get_banned_players(), read_done.set())
            )
            worker.start()
            observed.append(read_done.wait(1))
            worker.join(timeout=1)

        manager.bus.subscribe(Event.BAN_REMOVED, subscriber)
        report = manager.apply_server_bans(server.banned)

        assert report.ok is True
        assert report.removed == ["steam_123", "steam_456"]
        assert observed == [True] * len(report.removed)
        assert path.read_text() == "# Bans\nsteam_789\n"

    def test_reconcile_appends_when_file_has_no_trailing_newline(
        self, tmp_path, settings
    ):
        """A banlist without a trailing newline verifies cleanly after appending."""
        manager, path = self.managed(
            tmp_path,
            client=FakeBanServer(),
            settings=settings,
            content="steam_123,UID123",
        )

        report = manager.apply_server_bans(["steam_123", "steam_456"])

        assert report.ok is True
        assert report.added == ["steam_456"]
        assert path.read_text() == "steam_123,UID123\nsteam_456\n"

    @pytest.mark.parametrize("action", ["ban", "unban"])
    def test_client_exception_returns_false_without_touching_file(
        self, tmp_path, action, settings
    ):
        class FailingClient:
            def ban_player(self, player):
                raise RuntimeError("boom")

            def unban_player(self, player):
                raise RuntimeError("boom")

        manager, path = self.managed(tmp_path, FailingClient(), settings)

        assert getattr(manager, action)("steam_123") is False
        assert path.read_text() == self.NATIVE
