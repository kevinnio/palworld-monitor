from typing import List, Dict, Any, Optional
import contextlib
import copy
import json
import os
import tempfile
import time
import threading
import logging
from src.events import EventBus, Event

logger = logging.getLogger(__name__)


class PlayerManager:
    """Manages player data including online and offline players with timestamps."""

    def __init__(self, bus: EventBus, settings, data_file: Optional[str] = None):
        self._settings = settings
        self.players = {}  # Single dict: {steam_id: player_data}
        self.data_file = data_file or os.path.join("data", "players.json")
        self.version = 1
        self._lock = threading.RLock()
        self.bus = bus
        self._load_player_data()

    def _load_player_data(self):
        """Load player data from JSON file. Migrate if needed."""
        try:
            data = self._load_raw_player_data()
            if data is None:
                self.players = {}
                return
            if self._is_migration_needed(data):
                self.players = self._migrate_uid_to_steamid(data)
                self._save_player_data()
            else:
                self.players = data.get("players", {})
        except Exception as e:
            logger.error(f"Error loading player data: {e}")
            self.players = {}

    def _load_raw_player_data(self) -> Optional[dict]:
        """Load and return raw player data from file, or None if not found."""
        if not os.path.exists(self.data_file):
            return None
        with open(self.data_file, "r", encoding="utf-8") as f:
            return json.load(f)

    def _is_migration_needed(self, data: dict) -> bool:
        """Return True if migration from uid to steam_id is needed."""
        file_version = data.get("version")
        return not file_version or file_version < 1

    def _migrate_uid_to_steamid(self, data: dict) -> dict:
        """Migrate player data from uid-keyed to steam_id-keyed dict."""
        old_players = data.get("players", {})
        new_players = {}
        for player in old_players.values():
            steam_id = player.get("steam_id")
            if steam_id and steam_id != "Unknown":
                player.pop("uid", None)
                new_players[steam_id] = player
        return new_players

    def _save_player_data(self):
        """Persist the current roster. Startup paths only."""
        with self._lock:
            players = self._roster_snapshot_locked()
        self.write_player_data(players)

    def write_player_data(self, players: Dict[str, Any]):
        """Write a roster snapshot to JSON. Holds no lock while writing.

        Callers pass a copy taken at commit time, so the file write blocks
        only the worker that asked for it - never a snapshot read.

        The file is replaced whole: a temp file in the same folder, then
        `os.replace`. A kill mid-write leaves the previous roster, not a
        truncated file the next start would read as corrupt.
        """
        temp_path = None
        try:
            directory = os.path.dirname(os.path.abspath(self.data_file))
            os.makedirs(directory, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=directory,
                prefix=f".{os.path.basename(self.data_file)}.",
                suffix=".tmp",
                delete=False,
            ) as file:
                temp_path = file.name
                json.dump(
                    {"version": self.version, "players": players},
                    file,
                    indent=2,
                    ensure_ascii=False,
                )

            os.replace(temp_path, self.data_file)
            temp_path = None
        except Exception as e:
            logger.error(f"Error saving player data: {e}")
        finally:
            if temp_path is not None:
                with contextlib.suppress(OSError):
                    os.unlink(temp_path)

    def _roster_snapshot_locked(self) -> Dict[str, Any]:
        """Copy of the tracked roster. Call with ``self._lock`` held."""
        return copy.deepcopy(self.players)

    def _extract_player_info(self, player_info: List[str]) -> Optional[Dict[str, str]]:
        """Extract player information from server data."""
        if len(player_info) < 4:
            return None
        return {
            "name": player_info[0],
            # 'uid' is ignored for storage, but can be included for compatibility if needed
            "steam_id": player_info[2] if len(player_info) > 2 else "Unknown",
            "level": player_info[3] if len(player_info) > 3 else "Unknown",
        }

    def _mark_offline(self, steam_id: str, player_data: dict):
        if player_data.get("currently_online"):
            self.bus.publish(Event.PLAYER_LEFT, {"steam_id": steam_id})
        player_data["currently_online"] = False

    def update_players_from_server(
        self, current_players: List[List[str]]
    ) -> Dict[str, Any]:
        """Apply a successful roster and track online/offline status.

        Returns the committed roster to persist. No file I/O: the caller
        defers the write to its worker.
        """
        if not self._settings.playerTracking.enabled:
            with self._lock:
                self.players = {}
            return {}

        current_time = time.time()
        current_player_steam_ids = set()

        with self._lock:
            # Update current online players
            for player_info in current_players:
                extracted_info = self._extract_player_info(player_info)
                if extracted_info and extracted_info["steam_id"] != "Unknown":
                    steam_id = extracted_info["steam_id"]
                    current_player_steam_ids.add(steam_id)
                    # Update or add player as online
                    if steam_id not in self.players:
                        self.bus.publish(
                            Event.PLAYER_JOINED,
                            {"steam_id": steam_id, **extracted_info},
                        )
                    self.players[steam_id] = {
                        **extracted_info,
                        "currently_online": True,
                        "last_online": current_time,
                    }

            # Mark players as offline if they're not in current list
            for steam_id, player_data in self.players.items():
                if steam_id not in current_player_steam_ids:
                    self._mark_offline(steam_id, player_data)

            return self._roster_snapshot_locked()

    def mark_all_offline(self) -> Dict[str, Any]:
        """Release tracked players when the server goes down.

        Keeps the records (last-known players, last-seen time) so the
        dashboard can still show who was online. Returns the committed roster
        to persist; no file I/O.
        """
        if not self._settings.playerTracking.enabled:
            with self._lock:
                self.players = {}
            return {}

        with self._lock:
            for steam_id, player_data in self.players.items():
                self._mark_offline(steam_id, player_data)
            return self._roster_snapshot_locked()

    def get_all_players(self) -> List[Dict[str, Any]]:
        """Get all players (online and offline) with their status."""
        with self._lock:
            return [dict(player_data) for player_data in self.players.values()]

    def get_online_players(self) -> List[Dict[str, Any]]:
        """Get currently online players."""
        with self._lock:
            return [
                dict(player_data)
                for player_data in self.players.values()
                if player_data.get("currently_online", False)
            ]

    def get_offline_players(self) -> List[Dict[str, Any]]:
        """Get currently offline players with last online timestamps."""
        with self._lock:
            return [
                dict(player_data)
                for player_data in self.players.values()
                if not player_data.get("currently_online", False)
            ]

    def get_player_count(self) -> int:
        """Get count of online players."""
        with self._lock:
            return len(
                [p for p in self.players.values() if p.get("currently_online", False)]
            )

    def get_total_player_count(self) -> int:
        """Get total count of all players (online + offline)."""
        with self._lock:
            return len(self.players)
