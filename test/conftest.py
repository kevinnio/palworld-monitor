"""
Pytest configuration and shared fixtures for the entire test suite.
"""

import sys
import os
import pytest
import tempfile
import shutil
from unittest.mock import MagicMock

# Add project root and src directory to path (once, at module level)
project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, project_root)
sys.path.insert(0, os.path.join(project_root, "src"))

# Fix Windows console encoding for emoji support
if sys.platform == "win32":
    import io

    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")


@pytest.fixture
def test_sleep_script():
    """Path to the dummy PalServer sleep script."""
    return os.path.join(os.path.dirname(__file__), "e2e", "dummy", "PalServer-Dummy.py")


@pytest.fixture
def temp_dir():
    """Create a temporary directory for test files."""
    temp_path = tempfile.mkdtemp()
    yield temp_path
    shutil.rmtree(temp_path, ignore_errors=True)


@pytest.fixture(autouse=True)
def cleanup_pid_files():
    """Remove PID files written by process-manager tests."""
    yield
    pid_files = [
        "palworld_server.win.pid",
        "palworld_server.linux.pid",
        "palworld_server.lgsm.pid",
    ]
    for pid_file in pid_files:
        if os.path.exists(pid_file):
            try:
                os.remove(pid_file)
            except Exception:
                pass


@pytest.fixture
def settings():
    """The settings instance the objects under test are constructed with.

    A real ``Settings`` carrying the values the shared fixture set before, written
    through the same section paths the settings file uses. Nothing patches a
    module-level settings: each test passes this instance to the constructor of
    the object it exercises, so that object reads only the instance it was given.
    """
    from src.settings import Settings

    settings = Settings()
    settings.palserver.host = "localhost"
    settings.palserver.port = 8211
    settings.palserver.restPort = 8212
    settings.palserver.adminPassword = "test_admin_password"
    settings.palserver.exePath = "/path/to/PalServer.exe"
    settings.palserver.exeArguments = "-test-args"
    settings.palserver.pollingRate = 5
    settings.web.enabled = True
    settings.web.port = 8213
    settings.web.username = "test_admin"
    settings.web.password = "test_web_password"
    settings.web.controlServer = True
    settings.web.showServerIP = False
    settings.security.sessionSecretKey = (
        "test_secret_key_123456789012345678901234567890"
    )
    settings.security.sessionTimeout = 3600
    settings.security.maxLoginAttempts = 5
    settings.security.lockoutDuration = 300
    settings.security.rateLimitEnabled = True
    settings.security.rateLimitRequests = 100
    settings.security.rateLimitWindow = 60
    settings.autoStart.enabled = True
    settings.autoStop.enabled = True
    settings.autoStop.stopDelay = 120
    settings.updateCheck.enabled = False
    settings.playerTracking.enabled = True
    return settings


@pytest.fixture
def client(web_app_factory, settings):
    """Create an unauthenticated Flask test client with proper credentials configured."""
    return web_app_factory.app.test_client()


@pytest.fixture
def web_app_factory(
    settings,
):
    from src.events import EventBus
    from src.web_server import WebServer

    controller = MagicMock()
    controller.get_snapshot.return_value = {
        "revision": 0,
        "state": "STOPPED",
        "playerData": "unknown",
        "playerCount": 0,
        "players": [],
        "banned_players": [],
    }
    controller.start_server.return_value = True
    controller.stop_server.return_value = True
    controller.kick_player.return_value = True
    controller.ban_player.return_value = True
    controller.unban_player.return_value = True

    server = WebServer(controller, settings=settings, bus=EventBus())
    # Ensure Flask app has a secret key for CSRF token generation in templates
    server.app.secret_key = "test_secret_key_123456789012345678901234567890"
    server.app.config["WTF_CSRF_ENABLED"] = False  # disable CSRF validation in tests

    return server


@pytest.fixture
def auth_client(web_app_factory, settings):
    """Create a Flask test client pre-authenticated as the admin user.

    This fixture logs in with valid credentials and returns a client that can access
    protected routes without needing to POST login first.

    Args:
        web_app_factory: Real WebServer instance with Flask app
        settings: Test credentials (username=test_admin, password=test_web_password)

    Returns:
        Flask test client with active session
    """
    # Create a test client and login as admin user
    auth_client = web_app_factory.app.test_client()
    response = auth_client.post(
        "/login",
        data={
            "username": settings.web.username,
            "password": settings.web.password,
        },
        follow_redirects=False,
    )

    assert response.status_code == 302, (
        f"Expected redirect after login, got {response.status_code}"
    )

    # Return the authenticated client
    return auth_client
