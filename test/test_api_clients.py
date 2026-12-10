"""
Tests for the API clients module (RestClient and RconClient).
"""

import json
import logging

import pytest
from unittest.mock import patch, MagicMock
import requests
from src.api_clients import RestClient


@pytest.fixture
def mock_http_response():
    """Create a mock HTTP response with default values."""
    from test.support import create_mock_http_response

    return create_mock_http_response()


class TestRestClient:
    """Test suite for RestClient."""

    @pytest.mark.parametrize(
        "payload,expected",
        [
            (
                {"version": " v1.0.4 ", "servername": " My Palworld "},
                ("v1.0.4", "My Palworld"),
            ),
            ({"version": "v1.0.4", "servername": "   "}, ("v1.0.4", None)),
            ({"version": ""}, (None, None)),
            ([], (None, None)),
        ],
    )
    def test_get_server_info(self, settings, payload, expected):
        client = RestClient(
            settings,
        )
        with patch.object(client, "_make_get_request", return_value=payload) as get:
            assert client.get_server_info() == expected
        get.assert_called_once_with("info", timeout=2, expect_unavailable=False)

    @pytest.mark.parametrize(
        "value,expected",
        [(0, 0), (12345, 12345), (-1, None), (True, None), ("42", None), (None, None)],
    )
    def test_get_server_uptime(self, settings, value, expected):
        client = RestClient(
            settings,
        )
        with patch.object(
            client, "_make_get_request", return_value={"uptime": value}
        ) as get:
            assert client.get_server_uptime() == expected
        get.assert_called_once_with("metrics", timeout=2, expect_unavailable=False)

    def test_make_request_success(self, settings, mock_http_response):
        """Test successful HTTP request returns expected data."""
        mock_http_response.content = b'{"success": true, "data": "test"}'
        mock_http_response.json.return_value = {"success": True, "data": "test"}

        with patch("requests.get", return_value=mock_http_response):
            client = RestClient(
                settings,
            )
            result = client._make_get_request("test")

            # Test behavior: request returns the expected data
            assert result == {"success": True, "data": "test"}

    @pytest.mark.parametrize(
        "status_code,expected",
        [(200, True), (204, False), (400, False), (401, False), (500, False)],
    )
    def test_moderation_post_returns_true_only_on_success(
        self, settings, status_code, expected
    ):
        """Moderation returns a boolean even when PalServer sends no body."""
        mock_response = MagicMock()
        mock_response.status_code = status_code
        mock_response.content = b""
        mock_response.raise_for_status.return_value = None

        with patch("requests.post", return_value=mock_response):
            client = RestClient(
                settings,
            )
            result = client._make_post_request("test")

            assert result is expected

    def test_make_request_connection_error(self, settings):
        """Test failed HTTP request with connection error."""
        with patch(
            "requests.get",
            side_effect=requests.exceptions.ConnectionError("Connection failed"),
        ):
            client = RestClient(
                settings,
            )
            result = client._make_get_request("test")

            assert result is None

    def test_make_request_timeout(self, settings):
        """Test HTTP request timeout."""
        with patch(
            "requests.get", side_effect=requests.exceptions.Timeout("Request timeout")
        ):
            client = RestClient(
                settings,
            )
            result = client._make_get_request("test")

            assert result is None

    def test_make_request_http_error(self, settings):
        """Test HTTP request with HTTP error status."""
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "Server error"
        )

        with patch("requests.get", return_value=mock_response):
            client = RestClient(
                settings,
            )
            result = client._make_get_request("test")

            assert result is None

    @pytest.mark.parametrize(
        "players_data,expected_count",
        [
            ([{"name": "P1"}, {"name": "P2"}], 2),
            ([], 0),
        ],
    )
    def test_get_player_count(
        self, settings, mock_http_response, players_data, expected_count
    ):
        """Test getting player count with various scenarios."""
        mock_http_response.content = json.dumps({"players": players_data}).encode()
        mock_http_response.json.return_value = {"players": players_data}

        with patch("requests.get", return_value=mock_http_response):
            client = RestClient(
                settings,
            )
            count = client.get_player_count()

            assert count == expected_count

    def test_get_player_count_request_fails(self, settings):
        """Test getting player count when request fails."""
        with patch(
            "requests.get", side_effect=requests.exceptions.RequestException("Error")
        ):
            client = RestClient(
                settings,
            )
            count = client.get_player_count()

            assert count is None

    def test_get_player_names(self, settings, mock_http_response):
        """Test getting player names."""
        player_data = [{"name": "P1", "userId": "u1", "playerId": "p1", "level": "5"}]
        mock_http_response.content = json.dumps(player_data).encode()
        mock_http_response.json.return_value = player_data

        with patch("requests.get", return_value=mock_http_response):
            client = RestClient(
                settings,
            )
            players = client.get_player_names()

            assert len(players) == 1
            assert players[0] == ["P1", "p1", "u1", "5"]

    def test_get_player_names_empty_success_is_an_empty_roster(
        self, settings, mock_http_response
    ):
        mock_http_response.content = json.dumps({"players": []}).encode()
        mock_http_response.json.return_value = {"players": []}

        with patch("requests.get", return_value=mock_http_response):
            assert (
                RestClient(
                    settings,
                ).get_player_names()
                == []
            )

    def test_get_player_names_failure_is_unavailable(self, settings):
        """A failed REST call must not look like a successful empty roster."""
        with patch(
            "requests.get",
            side_effect=requests.exceptions.ConnectionError("Connection failed"),
        ):
            assert (
                RestClient(
                    settings,
                ).get_player_names()
                is None
            )

    def test_get_player_names_http_error_is_unavailable(
        self, settings, mock_http_response
    ):
        mock_http_response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "Server error"
        )

        with patch("requests.get", return_value=mock_http_response):
            assert (
                RestClient(
                    settings,
                ).get_player_names()
                is None
            )

    @pytest.mark.parametrize(
        "status_code,expected_result",
        [
            (200, True),
            (400, False),
            (500, False),
        ],
    )
    def test_kick_player(self, settings, status_code, expected_result):
        """Test kicking a player with success and failure scenarios."""
        mock_response = MagicMock()
        mock_response.status_code = status_code

        with patch("requests.post", return_value=mock_response) as mock_post:
            client = RestClient(
                settings,
            )
            player = {"steam_id": "123456789", "name": "TestPlayer"}
            result = client.kick_player(player)

            assert result == expected_result
            mock_post.assert_called_once()
            _, kwargs = mock_post.call_args
            assert kwargs["json"] == {"userid": "123456789"}

    @pytest.mark.parametrize(
        "status_code,expected_result",
        [
            (200, True),
            (400, False),
            (500, False),
        ],
    )
    def test_ban_player(self, settings, status_code, expected_result):
        """Test banning a player via REST API."""
        mock_response = MagicMock()
        mock_response.status_code = status_code

        with patch("requests.post", return_value=mock_response) as mock_post:
            client = RestClient(
                settings,
            )
            player = {"steam_id": "123456789", "name": "TestPlayer"}
            result = client.ban_player(player)

            assert result == expected_result
            mock_post.assert_called_once()
            _, kwargs = mock_post.call_args
            assert kwargs["json"] == {"userid": "123456789"}

    @pytest.mark.parametrize(
        "status_code,expected_result",
        [
            (200, True),
            (400, False),
            (500, False),
        ],
    )
    def test_unban_player(self, settings, status_code, expected_result):
        """Test unbanning a player via REST API."""
        mock_response = MagicMock()
        mock_response.status_code = status_code

        with patch("requests.post", return_value=mock_response) as mock_post:
            client = RestClient(
                settings,
            )
            player = {"steam_id": "123456789", "name": "TestPlayer"}
            result = client.unban_player(player)

            assert result == expected_result
            mock_post.assert_called_once()
            _, kwargs = mock_post.call_args
            assert kwargs["json"] == {"userid": "123456789"}

    def test_get_banned_players_is_unreadable_without_any_request(self, settings):
        """PalServer's REST API lists no bans, so the client must not invent them.

        Returning None (not an empty list) is what keeps the ban owner from
        rewriting `banlist.txt` against a list the server never gave.
        """
        with patch("requests.get") as mock_get, patch("requests.post") as mock_post:
            assert (
                RestClient(
                    settings,
                ).get_banned_players()
                is None
            )

        mock_get.assert_not_called()
        mock_post.assert_not_called()


class TestRestClientLogging:
    """The GET log level says whether the server was expected to answer.

    A server that is still booting (or already stopping) has no REST API yet,
    and the runtime polls it every few seconds: that must not be an ERROR per
    request. A server that answers with a 4xx/5xx is a real fault.
    """

    def test_a_boot_time_connection_failure_is_not_an_error(self, settings, caplog):
        with patch(
            "requests.get",
            side_effect=requests.exceptions.ConnectionError("connect timeout"),
        ):
            with caplog.at_level(logging.DEBUG):
                assert RestClient(settings)._make_get_request("players") is None

        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "REST API unavailable" in warnings[0].getMessage()

    def test_one_warning_per_outage_and_one_line_when_it_returns(
        self, settings, caplog, mock_http_response
    ):
        client = RestClient(settings)
        with patch(
            "requests.get",
            side_effect=requests.exceptions.ConnectionError("connection refused"),
        ):
            with caplog.at_level(logging.INFO):
                for endpoint in ("info", "metrics", "players"):
                    assert client._make_get_request(endpoint) is None

        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

        caplog.clear()
        with patch("requests.get", return_value=mock_http_response):
            with caplog.at_level(logging.INFO):
                assert client._make_get_request("players") == {"success": True}

        assert caplog.text.count("REST API available again") == 1

    def test_an_expected_absent_api_is_debug_only(self, settings, caplog):
        with patch(
            "requests.get",
            side_effect=requests.exceptions.ConnectionError("connection refused"),
        ):
            with caplog.at_level(logging.DEBUG):
                assert (
                    RestClient(settings)._make_get_request(
                        "players", expect_unavailable=True
                    )
                    is None
                )

        assert not [r for r in caplog.records if r.levelno >= logging.INFO]

    def test_an_http_error_from_a_running_server_is_still_an_error(
        self, settings, caplog, mock_http_response
    ):
        mock_http_response.status_code = 500
        mock_http_response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "500 Server Error"
        )

        with patch("requests.get", return_value=mock_http_response):
            with caplog.at_level(logging.DEBUG):
                assert RestClient(settings)._make_get_request("players") is None

        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "Error making GET request to players" in errors[0].getMessage()
