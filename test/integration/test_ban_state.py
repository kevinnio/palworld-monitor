"""Ban state has one owner: banlist.txt and the server's bans stay together.

The real BanlistManager runs against the dummy PalServer REST API, through the
facade and the dashboard request path. The dummy mirrors the real API: ban and
unban answer an empty 200, and no endpoint lists the server's bans. So the
behavior these tests pin down is what a real server gives too - the file
follows every accepted mutation, and a sync that cannot read the server's ban
list reports that instead of rewriting the file.
"""

import socket
import subprocess
import sys
from pathlib import Path

import psutil
import requests
from requests.auth import HTTPBasicAuth

import pytest

from src.api_clients import RestClient
from src.banlist_manager import BanlistManager
from src.events import EventBus
from src.palworld_control import PalWorldController
from src.web_server import WebServer
from test.support import wait_until

DUMMY_SCRIPT = str(
    Path(__file__).resolve().parents[1] / "e2e" / "dummy" / "PalServer-Dummy.py"
)

AUTH = HTTPBasicAuth("admin", "palworld123")
BASE = "http://127.0.0.1:8212/v1/api"


@pytest.fixture
def dummy_process():
    """Start a fresh dummy server for each test so mutations cannot leak."""
    with socket.socket() as listener:
        listener.settimeout(1)
        if listener.connect_ex(("127.0.0.1", 8212)) == 0:
            pytest.skip("Dummy server port 8212 is already in use")

    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", 8212))
        except OSError:
            pytest.skip("Dummy server port 8212 is already in use")

    proc = subprocess.Popen(
        [sys.executable, DUMMY_SCRIPT],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    process = psutil.Process(proc.pid)
    try:

        def ready():
            assert proc.poll() is None, "Dummy server exited during startup"
            try:
                return (
                    requests.get(f"{BASE}/info", auth=AUTH, timeout=1).status_code
                    == 200
                )
            except requests.ConnectionError:
                return False

        wait_until(ready, message="Dummy API did not become ready")
        yield proc
    finally:
        if process.is_running():
            children = process.children(recursive=True)
            for child in children:
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
            proc.kill()
            psutil.wait_procs(children, timeout=5)
        proc.wait(timeout=5)


@pytest.fixture
def rest_client(settings, dummy_process):
    """A RestClient aimed at the dummy, with its password."""
    settings.palserver.adminPassword = "palworld123"
    return RestClient(
        settings,
    )


def ban_manager(rest_client, tmp_path, settings, content=""):
    path = tmp_path / "banlist.txt"
    path.write_text(content)
    return BanlistManager(
        settings=settings, bus=EventBus(), banlist_path=str(path), client=rest_client
    ), path


def server_roster():
    response = requests.get(f"{BASE}/players", auth=AUTH, timeout=5)
    return {player["userId"] for player in response.json()["players"]}


def test_ban_reaches_the_server_and_the_file(rest_client, tmp_path, settings):
    manager, path = ban_manager(rest_client, tmp_path, settings)

    assert manager.ban("steam_002") is True

    assert path.read_text() == "steam_002\n"
    assert "steam_002" not in server_roster()


def test_refused_server_ban_leaves_the_file_alone(settings, tmp_path):
    """A REST call that never lands is not a ban the file should record."""
    manager, path = ban_manager(rest_client_unavailable(settings), tmp_path, settings)

    assert manager.ban("steam_002") is False

    assert path.read_text() == ""


def rest_client_unavailable(settings):
    """A client whose server is not listening: every call fails."""
    settings.palserver.restPort = 8299
    settings.palserver.adminPassword = "palworld123"
    return RestClient(
        settings,
    )


def test_unban_drops_only_the_player_the_server_released(
    rest_client, tmp_path, caplog, settings
):
    manager, path = ban_manager(
        rest_client, tmp_path, settings=settings, content="steam_001\nsteam_002\n"
    )

    with caplog.at_level("INFO"):
        assert manager.unban("steam_002") is True

    assert path.read_text() == "steam_001\n"
    # PalServer lists no bans, so the file follows its answer, not a guess.
    assert "was not reconciled" in caplog.text


def test_sync_says_the_server_list_is_unreadable_and_writes_nothing(
    rest_client, tmp_path, settings
):
    manager, path = ban_manager(
        rest_client, tmp_path, settings=settings, content="steam_001\n"
    )

    report = manager.sync_with_server()

    assert (report.ok, report.reason) == (False, "server ban list is not readable")
    assert path.read_text() == "steam_001\n"


def dashboard(rest_client, tmp_path, settings):
    """The real facade and ban owner behind a Flask test client."""
    from unittest.mock import MagicMock

    player_manager = MagicMock()
    player_manager.get_player_count.return_value = 0
    player_manager.get_all_players.return_value = []

    bus = EventBus()
    banlist, path = ban_manager(
        rest_client, tmp_path, settings=settings, content="steam_001\n"
    )
    controller = PalWorldController(
        settings=settings,
        client=rest_client,
        process_manager=MagicMock(),
        player_manager=player_manager,
        banlist_manager=banlist,
        bus=bus,
    )
    server = WebServer(controller, settings=settings, bus=bus)
    server.app.secret_key = "test_secret_key_123456789012345678901234567890"
    server.app.config["WTF_CSRF_ENABLED"] = False
    client = server.app.test_client()
    client.post(
        "/login",
        data={
            "username": settings.web.username,
            "password": settings.web.password,
        },
        follow_redirects=False,
    )
    return client, path


def test_dashboard_ban_writes_the_file_through_the_ban_owner(
    rest_client, tmp_path, settings
):
    client, path = dashboard(rest_client, tmp_path, settings)

    response = client.post("/ban", data={"steam_id": "steam_003"})

    assert response.status_code == 200
    assert response.get_json()["success"] is True
    assert path.read_text() == "steam_001\nsteam_003\n"


def test_dashboard_unban_writes_the_file_through_the_ban_owner(
    rest_client, tmp_path, settings
):
    client, path = dashboard(rest_client, tmp_path, settings)

    response = client.post("/unban", data={"steam_id": "steam_001"})

    assert response.status_code == 200
    assert response.get_json()["success"] is True
    assert path.read_text() == ""


def test_dashboard_sync_reports_the_failure_and_keeps_the_file(
    rest_client, tmp_path, settings
):
    client, path = dashboard(rest_client, tmp_path, settings)

    page = client.get("/")
    assert page.status_code == 200
    assert b"syncBansBtn" not in page.data

    response = client.post("/action", data={"action": "syncBans"})

    payload = response.get_json()
    assert payload["success"] is False
    assert "not readable" in payload["message"]
    assert path.read_text() == "steam_001\n"


def test_dashboard_shows_sync_bans_for_a_client_that_can_list_bans(
    rest_client, tmp_path, settings
):
    """The gate is the client's capability, not the start/stop control setting."""
    client, _path = dashboard(rest_client, tmp_path, settings)

    # The shipped REST client lists no bans, so nothing advertises the button.
    assert b"syncBansBtn" not in client.get("/").data

    rest_client.supports_ban_list = True
    settings.web.controlServer = False

    assert b'id="syncBansBtn"' in client.get("/").data


def test_dashboard_shows_the_bans_the_owner_records(rest_client, tmp_path, settings):
    client, path = dashboard(rest_client, tmp_path, settings)

    assert client.post("/ban", data={"steam_id": "steam_003"}).get_json()["success"]

    banned = client.get("/banned").get_json()["banned_players"]
    assert banned == ["steam_001", "steam_003"]
