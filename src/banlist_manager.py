from dataclasses import dataclass, field
from typing import List, Optional
import os
import logging
import threading
import getpass
from uuid import uuid4
from src import atomic_write
from src.events import EventBus, Event


@dataclass(frozen=True)
class BanSyncReport:
    """What one ban reconciliation did, and whether the server confirmed it."""

    ok: bool
    added: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    reconciled: bool = False
    reason: str = ""

    def summary(self) -> str:
        """Describe the outcome for the log, including what it could not confirm."""
        changes = f"added {self.added}, removed {self.removed}"
        if self.reason:
            return f"ban sync failed: {self.reason}"
        if not (self.added or self.removed):
            return "ban sync: banlist.txt already matches the server"
        confirmed = (
            "confirmed by the server"
            if self.reconciled
            else "server ban list unreadable"
        )
        return f"ban sync: {changes} ({confirmed})"


class BanlistManager:
    """Owns the Palworld server's ban state: the file and every ban mutation.

    `banlist.txt` is the server's file and stays the only ban store. This class
    is the single writer of that file: the dashboard, the REST ban/unban calls
    and the reconciliation all reach it here, so the file the server reads and
    the list the dashboard shows come from one place.
    """

    def __init__(self, bus: EventBus, settings, banlist_path=None, client=None):
        """Initialize the banlist manager.

        Args:
            bus: Notification bus for BAN_ADDED/BAN_REMOVED.
            settings: The application settings instance this app runs with.
            banlist_path: Optional path to banlist.txt. If None, will try to auto-detect.
            client: Optional REST client for the server side of ban and unban.
                Ban mutations that need it report a failure without it.
        """
        self._settings = settings
        self.banlist_path = banlist_path or self._detect_banlist_path()
        self.client = client
        self._lock = threading.RLock()
        self.bus = bus
        self._warn_if_unusable()

    @property
    def can_sync_bans(self) -> bool:
        """Whether the configured REST client can report the server's ban list."""
        return self.client is not None and bool(self.client.supports_ban_list)

    def _warn_if_unusable(self):
        """Log access problems when the player-tracking dashboard is enabled."""
        if not self._settings.web.enabled or not self._settings.playerTracking.enabled:
            return
        for warning in self.access_warnings():
            logging.warning(warning)

    def _detect_banlist_path(self):
        """Detect the banlist.txt file path based on server executable path.

        Returns:
            str or None: Path to banlist.txt or None if not found
        """
        try:
            server_exe_path = self._settings.palserver.exePath
            if not server_exe_path:
                return None
            server_dir = os.path.dirname(os.path.abspath(server_exe_path))
            # LGSM keeps the game files in `serverfiles/` next to its script.
            possible_paths = [
                os.path.join(server_dir, "Pal", "Saved", "SaveGames", "banlist.txt"),
                os.path.join(
                    server_dir,
                    "serverfiles",
                    "Pal",
                    "Saved",
                    "SaveGames",
                    "banlist.txt",
                ),
                os.path.join(
                    server_dir, "Pal", "Saved", "SaveGames", "0", "banlist.txt"
                ),
                os.path.join(server_dir, "Pal", "Saved", "banlist.txt"),
                os.path.join(server_dir, "banlist.txt"),
            ]
            root = server_dir
            for _ in range(4):
                for base in (root, os.path.join(root, "serverfiles")):
                    if os.path.isdir(os.path.join(base, "Pal", "Binaries")):
                        native_path = os.path.join(
                            base, "Pal", "Saved", "SaveGames", "banlist.txt"
                        )
                        return native_path

                root = os.path.dirname(root)

            for path in possible_paths:
                if os.path.exists(path):
                    return path
            # Nothing found: keep the old default, a `banlist.txt` next to the
            # executable, so an unrecognized layout behaves as it always did.
            default_path = os.path.join(server_dir, "banlist.txt")
            logging.debug(f"Using default banlist path: {default_path}")
            return default_path
        except Exception:
            logging.exception("Error detecting banlist path")
            return None

    def _read_lines(self):
        if not os.path.exists(self.banlist_path):
            return []

        with open(self.banlist_path, "r", encoding="utf-8") as file:
            return file.readlines()

    @staticmethod
    def _is_readable(path):
        """Return True when an existing banlist can be read."""
        try:
            with open(path, "rb"):
                return True
        except FileNotFoundError:
            return True
        except OSError:
            return False

    @staticmethod
    def _is_writable(path):
        """Return True when bans can be appended and the file replaced."""
        if os.path.exists(path):
            try:
                with open(path, "ab"):
                    pass
            except OSError:
                return False

        # Unbanning replaces the file, so the containing directory must be writable.
        directory = os.path.dirname(os.path.abspath(path))
        while directory and not os.path.isdir(directory):
            parent = os.path.dirname(directory)
            if parent == directory:
                return False
            directory = parent

        # On Windows tempfile can retry PermissionError when os.access reports
        # that a directory is writable despite its ACL. Probe only once.
        probe = os.path.join(directory, f".palworld-monitor-{uuid4().hex}.tmp")
        try:
            fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.close(fd)
            finally:
                os.unlink(probe)
        except OSError:
            return False
        return True

    @staticmethod
    def _current_user():
        """Return the account running the monitor, or 'unknown' if unavailable."""
        try:
            return getpass.getuser()
        except Exception:
            return "unknown"

    def access_warnings(self) -> List[str]:
        """Return startup warnings for a banlist that cannot be read or written."""
        user = self._current_user()
        if not self.banlist_path:
            return [
                f"PalServer banlist not found (running as user '{user}'): banned "
                "players will not be shown and ban/unban from the dashboard will fail."
            ]

        path = self.banlist_path
        warnings = []
        if not self._is_readable(path):
            warnings.append(
                f"Cannot read the PalServer banlist at {path} (running as user "
                f"'{user}'): banned players will not be shown in the dashboard."
            )
        if not self._is_writable(path):
            warnings.append(
                f"Cannot write the PalServer banlist at {path} (running as user "
                f"'{user}'): ban and unban from the dashboard will fail. Make it "
                "writable by that account."
            )
        return warnings

    @staticmethod
    def _steam_id(line):
        line = line.strip()
        return (
            line.split(",", 1)[0].strip() if line and not line.startswith("#") else None
        )

    @staticmethod
    def _is_usable_id(steam_id) -> bool:
        """Return True for a Steam ID that can be stored as one banlist field."""
        return bool(steam_id) and not any(char in steam_id for char in ",\r\n")

    def _read_server_bans(self) -> Optional[List[str]]:
        """Ask the REST client which players the server bans, None when unreadable."""
        if self.client is None:
            return None
        try:
            return self.client.get_banned_players()
        except Exception:
            logging.exception("Error reading the server ban list")
            return None

    def _plan_banlist(self, lines, server_ids):
        """Plan the file lines that hold exactly the players the server bans.

        Args:
            lines: Current banlist lines.
            server_ids: Ordered, unique Steam IDs the server bans.

        Returns:
            tuple: (lines to write, IDs added, IDs removed). Comments, blank
            lines and every entry the server still bans keep their text and
            order; entries the server no longer bans are dropped, and players
            the server bans that the file does not hold are appended.
        """
        kept = []
        present = set()
        removed = []
        banned = set(server_ids)
        for line in lines:
            steam_id = self._steam_id(line)
            if steam_id is None:
                kept.append(line)
            elif steam_id in banned:
                present.add(steam_id)
                kept.append(line)
            elif steam_id not in removed:
                removed.append(steam_id)

        added = [steam_id for steam_id in server_ids if steam_id not in present]
        if added:
            if kept and not kept[-1].endswith("\n"):
                kept[-1] = f"{kept[-1]}\n"
            kept.extend(f"{steam_id}\n" for steam_id in added)

        return kept, added, removed

    def _write_verified(self, lines, restore=None) -> bool:
        """Replace the banlist with *lines*, then confirm the file holds them.

        The file is replaced whole through `src/atomic_write.py`, so a failed
        sync cannot truncate other bans. Reading the result back, and restoring
        the previous content when that check fails, is this owner's layer on top
        of the replacement: only this class writes the server's file.

        PalServer writes this same file. The lock this class takes covers its own
        writers only, so a line the server appends between the caller's read and
        this replacement is lost; `add_ban` re-reads under the lock immediately
        before writing to keep that window to the write itself. Closing it
        entirely would need a lock the server honours, which it does not offer.

        Every failure of the write itself — including a folder that cannot be
        created — is reported as False; nothing here raises to the caller, which
        reaches this from a web request.

        Args:
            lines: Exact lines the file must hold afterwards.
            restore: Content to write back when the replacement cannot be
                confirmed, so a failed sync never leaves a half-applied
                banlist the server disagrees with.

        Returns:
            True when the file reads back with the requested lines.
        """
        try:
            os.makedirs(atomic_write.target_directory(self.banlist_path), exist_ok=True)
            atomic_write.replace_text(self.banlist_path, lines)
        except Exception:
            logging.exception(f"Error writing banlist at {self.banlist_path}")
            return False

        try:
            if self._read_lines() == lines:
                return True
            logging.error(
                f"Banlist at {self.banlist_path} did not read back as written"
            )
        except Exception:
            logging.exception(f"Error verifying banlist at {self.banlist_path}")

        if restore is not None and restore != lines:
            if self._write_verified(restore):
                logging.error("Restored the previous banlist content")
            return False

        return False

    def _publish_ban_changes(self, added: List[str], removed: List[str]):
        """Notify the added and removed bans, outside the file lock."""
        for steam_id in removed:
            self.bus.publish(Event.BAN_REMOVED, {"steam_id": steam_id})
        for steam_id in added:
            self.bus.publish(Event.BAN_ADDED, {"steam_id": steam_id})

    def get_banned_players(self) -> List[str]:
        """Read and return list of banned Steam IDs from banlist.txt.

        Returns:
            List of Steam IDs (as strings)
        """
        if not self.banlist_path:
            logging.warning("Banlist path not configured, cannot read banned players")
            return []
        with self._lock:
            try:
                banned_steam_ids = list(
                    dict.fromkeys(
                        steam_id
                        for line in self._read_lines()
                        if (steam_id := self._steam_id(line))
                    )
                )
                logging.debug(
                    f"Loaded {len(banned_steam_ids)} banned players from {self.banlist_path}"
                )
                return banned_steam_ids
            except Exception:
                logging.exception(f"Error reading banlist from {self.banlist_path}")
                return []

    def is_banned(self, steam_id: str) -> bool:
        """Check if a Steam ID is banned.

        Args:
            steam_id: Steam ID to check

        Returns:
            True if banned, False otherwise
        """
        banned_players = self.get_banned_players()
        return steam_id in banned_players

    def add_ban(self, steam_id: str) -> bool:
        """Add a Steam ID to the banlist.

        Args:
            steam_id: Steam ID to ban

        Returns:
            True if successful, False otherwise
        """
        if not self.banlist_path:
            logging.error("Banlist path not configured, cannot add ban")
            return False

        if not self._is_usable_id(steam_id):
            return False

        with self._lock:
            try:
                lines = self._read_lines()
                if any(self._steam_id(line) == steam_id for line in lines):
                    logging.debug(f"Steam ID {steam_id} is already banned")
                    return True
            except Exception:
                logging.exception(f"Error adding ban for Steam ID {steam_id}")
                return False

            try:
                # PalServer writes this file too, so the entry is appended to
                # what it holds now, not to the copy checked above: an in-game
                # ban written in between survives this one.
                current = self._read_lines()
            except Exception:
                logging.exception(f"Error adding ban for Steam ID {steam_id}")
                return False

            updated = list(current)
            if updated and not updated[-1].endswith("\n"):
                updated[-1] = f"{updated[-1]}\n"
            updated.append(f"{steam_id}\n")

            if not self._write_verified(updated, restore=current):
                return False

            logging.info(f"Successfully added ban for Steam ID: {steam_id}")

        self.bus.publish(Event.BAN_ADDED, {"steam_id": steam_id})
        return True

    def remove_ban(self, steam_id: str) -> bool:
        """Remove a Steam ID from the banlist (unban).

        Args:
            steam_id: Steam ID to unban

        Returns:
            True if successful, False otherwise
        """
        if not self.banlist_path:
            logging.error("Banlist path not configured, cannot remove ban")
            return False

        if not self._is_usable_id(steam_id):
            return False

        with self._lock:
            try:
                lines = self._read_lines()
                remaining = [line for line in lines if self._steam_id(line) != steam_id]
                if remaining == lines:
                    logging.debug(f"Steam ID {steam_id} is not banned")
                    return True
            except Exception:
                logging.exception(f"Error removing ban for Steam ID {steam_id}")
                return False

            try:
                # Re-read before replacing: every other entry in the file, which
                # PalServer also appends to, is kept as it is now.
                current = self._read_lines()
            except Exception:
                logging.exception(f"Error removing ban for Steam ID {steam_id}")
                return False
            remaining = [line for line in current if self._steam_id(line) != steam_id]

            if not self._write_verified(remaining, restore=current):
                return False

            logging.info(f"Successfully removed ban for Steam ID: {steam_id}")

        self.bus.publish(Event.BAN_REMOVED, {"steam_id": steam_id})
        return True

    def ban(self, steam_id: str) -> bool:
        """Ban a player on the server and in its banlist as one operation.

        Args:
            steam_id: Steam ID to ban

        Returns:
            True when the server accepted the ban and the file bans that
            player. A refused REST call is a failure and never writes the file.
        """
        if not self._is_usable_id(steam_id):
            return False

        if self.client is None:
            logging.error("No REST client configured, cannot ban a player")
            return False

        try:
            accepted = self.client.ban_player({"steam_id": steam_id})
        except Exception:
            logging.exception(f"Error banning Steam ID {steam_id} on the server")
            return False

        if not accepted:
            logging.error(f"Server refused the ban for Steam ID: {steam_id}")
            return False

        return self.add_ban(steam_id)

    def unban(self, steam_id: str) -> bool:
        """Unban a player on the server, then converge the file with it.

        Args:
            steam_id: Steam ID to unban

        Returns:
            True when the server accepted the unban and the file no longer
            bans that player. A refused REST call is a failure and never
            writes the file.
        """
        if not self._is_usable_id(steam_id):
            return False

        if self.client is None:
            logging.error("No REST client configured, cannot unban a player")
            return False

        try:
            accepted = self.client.unban_player({"steam_id": steam_id})
        except Exception:
            logging.exception(f"Error unbanning Steam ID {steam_id} on the server")
            return False

        if not accepted:
            logging.error(f"Server refused the unban for Steam ID: {steam_id}")
            return False

        server_ids = self._read_server_bans()
        if server_ids is None:
            # PalServer's REST API reports no ban list, so the file cannot be
            # reconciled against the server. Drop only the player it just
            # unbanned, and say so: never rewrite the file from a guess.
            logging.info(
                f"Unbanned Steam ID {steam_id}; the server's ban list is not "
                "readable, so banlist.txt was not reconciled against it."
            )
            return self.remove_ban(steam_id)

        report = self.apply_server_bans(server_ids)
        return report.ok and steam_id not in server_ids

    def apply_server_bans(self, server_ids) -> BanSyncReport:
        """Reconcile banlist.txt with the players the server bans.

        Args:
            server_ids: Steam IDs the server bans, in the order it reports
                them, or None when its ban list could not be read.

        Returns:
            BanSyncReport: what changed and whether the server's own list
                confirmed it. Nothing is written when the server's list is
                unavailable, so the file is never rewritten from a guess.
        """
        if not self.banlist_path:
            return self._report_failure("banlist path not configured")

        if server_ids is None:
            return self._report_failure("server ban list is not readable")

        ids, unusable = [], []
        for steam_id in dict.fromkeys(server_ids):
            (ids if self._is_usable_id(steam_id) else unusable).append(steam_id)
        if unusable:
            logging.warning(
                f"Ignoring server ban IDs that cannot be stored: {unusable}"
            )

        with self._lock:
            try:
                lines = self._read_lines()
            except Exception:
                logging.exception(f"Error reading banlist from {self.banlist_path}")
                return self._report_failure("banlist read failed")

            planned, added, removed = self._plan_banlist(lines, ids)
            if planned == lines:
                report = BanSyncReport(ok=True, reconciled=True)
                logging.info(report.summary())
                return report

            if not self._write_verified(planned, restore=lines):
                return self._report_failure("banlist write could not be verified")

        report = BanSyncReport(ok=True, added=added, removed=removed, reconciled=True)
        logging.info(report.summary())
        self._publish_ban_changes(added, removed)
        return report

    def sync_with_server(self) -> BanSyncReport:
        """Converge banlist.txt with the ban list the server reports.

        PalServer's REST API has no endpoint listing bans, so today the report
        says the server's list is unreadable and the file stays untouched. The
        reconciliation itself is complete: it converges in both directions as
        soon as a readable ban list is given.
        """
        return self.apply_server_bans(self._read_server_bans())

    @staticmethod
    def _report_failure(reason: str) -> BanSyncReport:
        """Log a sync failure and return it for the caller to show."""
        report = BanSyncReport(ok=False, reason=reason)
        logging.warning(report.summary())
        return report
