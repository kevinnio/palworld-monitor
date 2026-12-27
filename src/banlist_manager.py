from dataclasses import dataclass, field
from typing import List, Optional
import os
import logging
import getpass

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
            return "ban sync: no changes needed"
        confirmed = (
            "confirmed by the server"
            if self.reconciled
            else "server confirmation unavailable"
        )
        return f"ban sync: {changes} ({confirmed})"


class BanlistManager:
    """Coordinate PalServer ban state without replacing its persistent file.

    ``banlist.txt`` lives in PalServer's save-game directory and PalServer
    writes it when its REST ban/unban endpoints succeed. The monitor reads that
    file for the dashboard, but never rewrites it: replacing the whole file can
    erase a ban PalServer appended concurrently. Mutations go through REST, and
    reconciliation uses those same per-player endpoints.
    """

    def __init__(self, bus: EventBus, settings, banlist_path=None, client=None):
        self._settings = settings
        self.banlist_path = banlist_path or self._detect_banlist_path()
        self.client = client
        self.bus = bus
        self._warn_if_unusable()

    @property
    def can_sync_bans(self) -> bool:
        """Whether the configured REST client can report the server's ban list."""
        return self.client is not None and bool(
            getattr(self.client, "supports_ban_list", False)
        )

    def _warn_if_unusable(self):
        """Log access problems when the player-tracking dashboard is enabled."""
        if not self._settings.web.enabled or not self._settings.playerTracking.enabled:
            return
        for warning in self.access_warnings():
            logging.warning(warning)

    def _detect_banlist_path(self):
        """Detect the server-owned banlist.txt path based on the executable."""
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
                        return os.path.join(
                            base, "Pal", "Saved", "SaveGames", "banlist.txt"
                        )
                root = os.path.dirname(root)

            for path in possible_paths:
                if os.path.exists(path):
                    return path
            # Keep the legacy fallback for an unrecognized layout. It is still
            # read-only; PalServer remains responsible for any mutation.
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
    def _current_user():
        try:
            return getpass.getuser()
        except Exception:
            return "unknown"

    def access_warnings(self) -> List[str]:
        """Return startup warnings for a banlist that cannot be read."""
        user = self._current_user()
        if not self.banlist_path:
            return [
                f"PalServer banlist not found (running as user '{user}'): banned "
                "players will not be shown and ban/unban requires the REST API."
            ]
        if not self._is_readable(self.banlist_path):
            return [
                f"Cannot read the PalServer banlist at {self.banlist_path} (running as "
                f"user '{user}'): banned players and ban status will be unavailable."
            ]
        return []

    @staticmethod
    def _steam_id(line):
        line = line.strip()
        return (
            line.split(",", 1)[0].strip() if line and not line.startswith("#") else None
        )

    @staticmethod
    def _is_usable_id(steam_id) -> bool:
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

    def get_banned_players(self) -> Optional[List[str]]:
        """Return banned IDs, or None when the server-owned file is unavailable."""
        if not self.banlist_path:
            logging.warning("Banlist path not configured, cannot read banned players")
            return None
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
            return None

    def is_banned(self, steam_id: str) -> Optional[bool]:
        """Return whether an ID is banned, or None when that is unknown."""
        banned_players = self.get_banned_players()
        return None if banned_players is None else steam_id in banned_players

    def _mutate_server(self, steam_id: str, method: str, event: str) -> bool:
        """Ask PalServer for one mutation; never edit its banlist file."""
        if not self._is_usable_id(steam_id):
            return False
        if self.client is None:
            logging.error("No REST client configured, cannot change a ban")
            return False
        try:
            accepted = getattr(self.client, method)({"steam_id": steam_id})
        except Exception:
            logging.exception(f"Error calling {method} for Steam ID {steam_id}")
            return False
        if not accepted:
            logging.error(f"Server refused {method} for Steam ID: {steam_id}")
            return False
        server_ids = self._read_server_bans()
        if server_ids is not None:
            is_banned = steam_id in server_ids
            if (method == "ban_player") != is_banned:
                logging.error(
                    f"Server did not confirm {method} for Steam ID: {steam_id}"
                )
                return False
        if server_ids is None:
            logging.info(f"Server accepted {method} for Steam ID: {steam_id}")
        else:
            logging.info(f"Server confirmed {method} for Steam ID: {steam_id}")
        self.bus.publish(event, {"steam_id": steam_id})
        return True

    def ban(self, steam_id: str) -> bool:
        """Ban through PalServer; its own REST handler updates banlist.txt."""
        return self._mutate_server(steam_id, "ban_player", Event.BAN_ADDED)

    def unban(self, steam_id: str) -> bool:
        """Unban through PalServer; its own REST handler updates banlist.txt."""
        return self._mutate_server(steam_id, "unban_player", Event.BAN_REMOVED)

    # Keep the old public names as API-compatible aliases. They deliberately do
    # not provide a file-writing fallback: without REST there is no safe writer.
    def add_ban(self, steam_id: str) -> bool:
        return self.ban(steam_id)

    def remove_ban(self, steam_id: str) -> bool:
        return self.unban(steam_id)

    def apply_server_bans(self, server_ids) -> BanSyncReport:
        """Apply a readable server ban list through per-player REST calls.

        The file is read only to determine the differences. No whole-file
        replacement is performed, so a server-side append cannot be lost.
        """
        if not self.banlist_path:
            return self._report_failure("banlist path not configured")
        if server_ids is None:
            return self._report_failure("server ban list is not readable")

        ids, unusable = [], []
        for steam_id in dict.fromkeys(server_ids):
            (ids if self._is_usable_id(steam_id) else unusable).append(steam_id)
        if unusable:
            logging.warning(f"Ignoring server ban IDs that cannot be used: {unusable}")

        try:
            lines = self._read_lines()
        except Exception:
            logging.exception(f"Error reading banlist from {self.banlist_path}")
            return self._report_failure("banlist read failed")

        current_ids = list(
            dict.fromkeys(
                steam_id for line in lines if (steam_id := self._steam_id(line))
            )
        )
        current = set(current_ids)
        desired = set(ids)
        added = [steam_id for steam_id in ids if steam_id not in current]
        removed = [steam_id for steam_id in current_ids if steam_id not in desired]

        for steam_id in removed:
            if not self.unban(steam_id):
                return self._report_failure(f"server unban failed for {steam_id}")
        for steam_id in added:
            if not self.ban(steam_id):
                return self._report_failure(f"server ban failed for {steam_id}")

        # The readable server list is the confirmation for these API calls.
        # The file is PalServer's persistent representation and may be updated
        # asynchronously; the monitor must not rewrite it to make it match.
        report = BanSyncReport(ok=True, added=added, removed=removed, reconciled=True)
        logging.info(report.summary())
        return report

    def sync_with_server(self) -> BanSyncReport:
        """Reconcile through REST when the client can list the server's bans."""
        return self.apply_server_bans(self._read_server_bans())

    @staticmethod
    def _report_failure(reason: str) -> BanSyncReport:
        report = BanSyncReport(ok=False, reason=reason)
        logging.warning(report.summary())
        return report
