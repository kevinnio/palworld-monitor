# Copyright (c) 2024 Nomomo
# Copyright (c) 2026 Kevin Perez - Modified work

import logging

import requests
from requests.auth import HTTPBasicAuth


def _extract_steam_id(player):
    """Extract Steam ID from a dict or raw string."""
    return player.get("steam_id") if isinstance(player, dict) else player


def _clean_str(value) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


class RestClient:
    """REST API client for communicating with PalWorld server."""

    supports_ban_list = False

    def __init__(self, settings):
        self._settings = settings
        self.base_url = (
            f"http://{self._settings.palserver.host}"
            f":{self._settings.palserver.restPort}/v1/api"
        )
        self.headers = {"Content-Type": "application/json"}
        self.auth = HTTPBasicAuth("admin", self._settings.palserver.adminPassword)

    def _make_get_request(self, endpoint, *, timeout=10):
        try:
            url = f"{self.base_url}/{endpoint}"
            response = requests.get(
                url, headers=self.headers, auth=self.auth, timeout=timeout
            )
            response.raise_for_status()
            return response.json() if response.content else {}
        except requests.exceptions.RequestException as e:
            logging.error(f"Error making GET request to {endpoint}: {e}")
            return None
        except Exception:
            logging.exception(f"Unexpected error in GET request to {endpoint}")
            return None

    def _make_post_request(self, endpoint, data=None):
        if data is None:
            data = {}
        try:
            url = f"{self.base_url}/{endpoint}"
            response = requests.post(
                url, headers=self.headers, json=data, auth=self.auth, timeout=10
            )
            if response.status_code == 200:
                return True
            logging.error(f"Failed to {endpoint} (status: {response.status_code})")
            return False
        except requests.exceptions.RequestException as e:
            logging.error(f"Error making POST request to {endpoint}: {e}")
            return False
        except Exception:
            logging.exception(f"Unexpected error in POST request to {endpoint}")
            return False

    def get_player_count(self):
        players = self.get_player_names()
        return len(players) if players is not None else None

    def get_server_info(self) -> tuple[str | None, str | None]:
        info = self._make_get_request("info", timeout=2)
        if not isinstance(info, dict):
            return None, None

        return _clean_str(info.get("version")), _clean_str(info.get("servername"))

    def get_server_uptime(self) -> int | None:
        metrics = self._make_get_request("metrics", timeout=2)
        uptime = metrics.get("uptime") if isinstance(metrics, dict) else None
        return uptime if type(uptime) is int and uptime >= 0 else None

    def get_player_names(self):
        try:
            players_data = self._make_get_request("players")
            if players_data is None:
                return None
            if isinstance(players_data, dict):
                players_data = players_data.get("players", [])
            if not isinstance(players_data, list):
                return None
            keys = ("name", "playerId", "userId", "level")
            return [[str(p.get(k, "Unknown")) for k in keys] for p in players_data]
        except Exception as e:
            logging.error(f"Error getting player names: {e}")
            return None

    def get_banned_players(self):
        """Return the Steam IDs PalServer currently bans, or None when unreadable.

        PalServer's REST API has no endpoint that lists bans
        (https://docs.palworldgame.com/category/rest-api): the server's ban set
        is only observable through its own `banlist.txt`, which is why the
        monitor's ban owner keeps that file. Returning None keeps this module's
        rule that an unreadable answer is never an empty roster, so a caller
        cannot rewrite the banlist from a list the server never gave it.
        """
        return None

    def kick_player(self, player):
        return self._make_post_request("kick", {"userid": _extract_steam_id(player)})

    def ban_player(self, player):
        return self._make_post_request("ban", {"userid": _extract_steam_id(player)})

    def unban_player(self, player):
        return self._make_post_request("unban", {"userid": _extract_steam_id(player)})

    def save_server(self) -> bool:
        """Ask PalServer to write its world to disk now (REST ``/save``).

        Only the update path calls it, once before the stop that lets an
        update run: Pocketpair documents no final save on shutdown, and the
        download is the one place a lost world would be blamed on the monitor.
        """
        return self._make_post_request("save")
