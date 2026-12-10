"""
Request-level integration tests for PalWorld Monitor web interface.

These tests use Flask's test client to exercise the full HTTP request/response pipeline,
including template rendering, session management, CSRF protection, and all API routes.
Tests run in-process without needing an actual HTTP server or browser.
"""

from html import unescape
from urllib.parse import parse_qs, urlsplit
import threading
import time

import pytest


class TestLoginPageRendering:
    """Test suite for login page rendering."""

    def test_login_page_renders(self, client):
        """GET /login renders the login template with no errors."""
        response = client.get("/login")
        assert response.status_code == 200
        assert b"<title>palworld-monitor</title>" in response.data
        assert b'rel="icon" href="/static/cattiva-icon.png"' in response.data
        assert b"Admin Login" in response.data
        assert b"theme-icon-system" in response.data
        assert b"theme-icon-dark" in response.data
        assert b"theme-icon-light" in response.data

    def test_cattiva_icon_is_served_as_png(self, client):
        response = client.get("/static/cattiva-icon.png")
        assert response.status_code == 200
        assert response.mimetype == "image/png"
        assert response.data.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.parametrize("path", ["/login", "/"])
@pytest.mark.parametrize("version", [None, "v1.20+rc", "cfddaa1"])
def test_bug_report_link_prefills_only_monitor_version(
    auth_client, monkeypatch, path, version
):
    monkeypatch.setattr("src.web_server.get_monitor_version", lambda: version)
    html = auth_client.get(path).get_data(as_text=True)
    href = html.split('class="bug-report-link" href="', 1)[1].split('"', 1)[0]

    url = urlsplit(unescape(href))
    assert url.scheme == "https"
    assert url.netloc == "github.com"
    assert url.path == "/kevinnio/palworld-monitor/issues/new"
    expected = {"template": ["bug_report.yml"]}
    if version is not None:
        expected["monitor-version"] = [version]
    assert parse_qs(url.query) == expected
    assert 'rel="noopener noreferrer"' in html


class TestSuccessfulLoginFlow:
    """Test suite for successful login flow."""

    def test_successful_login_redirects_to_index(self, auth_client):
        """POST valid credentials returns 302 redirect to /."""
        # Login with valid credentials
        response = auth_client.post(
            "/login",
            data={
                "username": "test_admin",
                "password": "test_web_password",
            },
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.headers["Location"] == "/"

    def test_login_creates_session(self, auth_client):
        """After successful login, session is created and subsequent requests are authenticated."""
        # Login with valid credentials
        auth_client.post(
            "/login",
            data={
                "username": "test_admin",
                "password": "test_web_password",
            },
            follow_redirects=False,
        )

        # Access protected route - should work without redirecting to login
        response = auth_client.get("/")
        assert response.status_code == 200
        assert b'id="dashboardTitle">Dashboard<' in response.data
        assert b"<title>palworld-monitor</title>" in response.data


class TestFailedLoginFlow:
    """Test suite for failed login flow."""

    def test_failed_login_shows_error(self, client):
        """POST invalid credentials returns 200 with error message."""
        response = client.post(
            "/login",
            data={
                "username": "admin",
                "password": "wrong_password",
            },
            follow_redirects=False,
        )

        assert response.status_code == 200
        assert b"Invalid credentials" in response.data

    def test_failed_attempts_count_down_then_lock_out(self, web_app_factory):
        """Each failure decrements the allowance, warns, then locks the account."""
        client = web_app_factory.app.test_client()

        def fail_login():
            return client.post(
                "/login",
                data={"username": "admin", "password": "wrong_password"},
                follow_redirects=False,
            ).get_data(as_text=True)

        # settings.security.maxLoginAttempts is 5; warnings start at two remaining.
        assert "attempts remaining" not in fail_login()
        assert "attempts remaining" not in fail_login()
        assert "2 attempts remaining before lockout" in fail_login()
        assert "1 attempts remaining before lockout" in fail_login()
        assert "Too many failed attempts. Account locked." in fail_login()


class TestRememberMeCheckbox:
    """Test suite for remember me functionality."""

    def test_remember_me_checkbox_value_sets_cookie(self, client):
        """The rendered Remember Me checkbox value sets a remember cookie on login."""
        login_html = client.get("/login").get_data(as_text=True)
        checkbox_tag = login_html.split('id="remember"', 1)[1].split(">", 1)[0]
        value = checkbox_tag.split('value="', 1)[1].split('"', 1)[0]
        assert value == "on"

        response = client.post(
            "/login",
            data={
                "username": "test_admin",
                "password": "test_web_password",
                "remember": value,
            },
            follow_redirects=False,
        )

        assert response.status_code == 302
        cookies = response.headers.getlist("Set-Cookie")
        remember_cookies = [c for c in cookies if "remember" in c]
        assert len(remember_cookies) > 0


class TestLogoutFlow:
    """Test suite for logout flow."""

    def test_logout_redirects_to_login(self, auth_client):
        """POST /logout redirects to login page and clears session."""
        response = auth_client.post("/logout", follow_redirects=False)

        assert response.status_code == 302
        assert response.headers["Location"] == "/login"


class TestIndexPageRendering:
    """Test suite for index/dashboard page rendering."""

    def test_server_and_monitor_versions_are_separate(
        self, auth_client, web_app_factory, monkeypatch
    ):
        monkeypatch.setattr("src.web_server.get_monitor_version", lambda: "v1.20")
        snapshot = web_app_factory.palworld_controller.get_snapshot.return_value
        snapshot.update(
            state="RUNNING",
            palServerName="Palpagos Dedicated",
            palServerVersion="v1.0.4",
            uptimeSeconds=0,
        )

        html = auth_client.get("/").get_data(as_text=True)

        assert '<dt>PalServer version</dt><dd id="palServerVersion">v1.0.4</dd>' in html
        assert '<dt>Monitor version</dt><dd id="monitorVersion">v1.20</dd>' in html
        assert '<dt>Uptime</dt><dd id="uptime">0s</dd>' in html
        assert 'id="serverName" class="hero-subtitle">Palpagos Dedicated</p>' in html

    def test_ssr_formats_uptime_and_auto_stop_countdown(
        self, auth_client, web_app_factory, settings
    ):
        settings.autoStop.enabled = True
        settings.autoStop.stopDelay = 600
        snapshot = dict(web_app_factory.palworld_controller.get_snapshot.return_value)
        snapshot.update(
            state="RUNNING", uptimeSeconds=4325, autoStopRemainingSeconds=75
        )
        web_app_factory.palworld_controller.get_snapshot.return_value = snapshot

        html = auth_client.get("/").get_data(as_text=True)

        assert '<dt>Uptime</dt><dd id="uptime">1h 12m 5s</dd>' in html
        assert 'data-active="true"' in html
        assert 'Auto-stopping in <strong id="ServerAutoOffTime">1m 15s</strong>' in html

        snapshot["autoStopRemainingSeconds"] = None
        html_idle = auth_client.get("/").get_data(as_text=True)
        assert (
            'Auto-stop after <strong id="ServerAutoOffTime">10m</strong>' in html_idle
        )

    def test_server_ip_uses_game_port_and_includes_copy_button(
        self, auth_client, settings
    ):
        settings.web.showServerIP = True
        settings.palserver.port = 8211
        settings.web.port = 8213

        html = auth_client.get("/").get_data(as_text=True)

        assert f":{settings.palserver.port}</span>" in html
        assert f":{settings.web.port}</span>" not in html
        assert 'data-copy-target="IP"' in html

    @pytest.mark.parametrize(
        "enabled,running", [(False, False), (False, True), (True, False), (True, True)]
    )
    def test_auto_stop_notice_matches_settings_and_state(
        self, auth_client, web_app_factory, settings, enabled, running
    ):
        settings.autoStop.enabled = enabled
        snapshot = dict(web_app_factory.palworld_controller.get_snapshot.return_value)
        snapshot["state"] = "RUNNING" if running else "STOPPED"
        snapshot["playerData"] = "ok"
        web_app_factory.palworld_controller.get_snapshot.return_value = snapshot
        html = auth_client.get("/").get_data(as_text=True)

        assert ('id="autoStopNotice"' in html) is enabled
        if enabled:
            assert (
                "display: none;"
                in html.split('id="autoStopNotice"', 1)[1].split(">", 1)[0]
            ) is not running

    def test_auto_stop_notice_is_hidden_while_the_roster_is_unreadable(
        self, auth_client, web_app_factory, settings
    ):
        """A countdown needs an empty roster it can confirm; without one, hide it."""
        settings.autoStop.enabled = True
        snapshot = dict(web_app_factory.palworld_controller.get_snapshot.return_value)
        snapshot.update(
            state="RUNNING", playerData="unavailable", autoStopRemainingSeconds=None
        )
        web_app_factory.palworld_controller.get_snapshot.return_value = snapshot

        html = auth_client.get("/").get_data(as_text=True)

        assert (
            "display: none;" in html.split('id="autoStopNotice"', 1)[1].split(">", 1)[0]
        )

    def test_index_page_renders_when_logged_in(self, auth_client):
        """GET / renders the dashboard with player data when authenticated."""
        response = auth_client.get("/")
        assert response.status_code == 200
        assert b'id="dashboardTitle">Dashboard<' in response.data
        # Should contain status indicators and action buttons
        assert b"Update Server Status" in response.data or b"getStatus" in response.data

    @pytest.mark.parametrize(
        "state,visible,hidden",
        [("STOPPED", "onBtn", "offBtn"), ("RUNNING", "offBtn", "onBtn")],
    )
    def test_dashboard_offers_the_action_that_matches_the_state(
        self, auth_client, web_app_factory, state, visible, hidden
    ):
        """The dashboard renders only the start/stop button the state allows."""
        snapshot = dict(web_app_factory.palworld_controller.get_snapshot.return_value)
        snapshot["state"] = state
        web_app_factory.palworld_controller.get_snapshot.return_value = snapshot

        html = auth_client.get("/").get_data(as_text=True)

        assert "display: none" not in self._tag(html, visible)
        assert "display: none" in self._tag(html, hidden)

    @pytest.mark.parametrize("path", ["/", "/login"])
    @pytest.mark.parametrize(
        "cookie,theme", [("dark", "dark"), ("light", "light"), ("invalid", "system")]
    )
    def test_dashboard_and_login_share_theme_preference(
        self, auth_client, path, cookie, theme
    ):
        auth_client.set_cookie("theme", cookie)
        html = auth_client.get(path).get_data(as_text=True)
        assert f'<html lang="en" data-theme="{theme}">' in html

    def test_dashboard_hides_controls_when_web_control_is_disabled(
        self, auth_client, settings
    ):
        settings.web.controlServer = False

        html = auth_client.get("/").get_data(as_text=True)

        assert 'id="onBtn"' not in html
        assert 'id="offBtn"' not in html
        # Refresh Status is read-only and stays available.
        assert 'id="getStatusBtn"' in html
        assert 'id="confirmDialog"' in html
        assert 'id="playerSearch"' in html

    @staticmethod
    def _tag(html, element_id):
        start = html.index(f'id="{element_id}"')
        return html[start : html.index(">", start)]


class TestStatusUpdatePolling:
    """Test suite for server status update polling."""

    def test_get_status_returns_the_committed_snapshot(self, auth_client):
        """POST /action returns the same JSON view of the committed state."""
        response = auth_client.post(
            "/action",
            data={"action": "getStatus"},
            content_type="application/x-www-form-urlencoded",
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["data"]["state"] == "STOPPED"
        assert data["data"]["playerData"] == "unknown"


class TestSnapshotFreshnessOnRequests:
    """No request path answers with data older than the newest committed snapshot."""

    @staticmethod
    def _commit_newer_snapshot(web_app_factory):
        """Move the dashboard to a newer snapshot, then lag the controller read.

        Returns the older snapshot the controller now answers with, so a request
        served from that read would show a stopped server at the old revision.
        """
        controller = web_app_factory.palworld_controller
        older = dict(controller.get_snapshot.return_value)
        controller.get_snapshot.return_value = {
            **older,
            "revision": 3,
            "state": "RUNNING",
            "palServerName": "Palpagos Dedicated",
        }
        web_app_factory._on_committed({"state": "RUNNING", "revision": 3})
        controller.get_snapshot.return_value = older
        return older

    def test_page_load_serves_the_committed_running_state(
        self, auth_client, web_app_factory
    ):
        self._commit_newer_snapshot(web_app_factory)

        html = auth_client.get("/").get_data(as_text=True)

        assert '<span id="serverStatusOn" class="status-on">Online</span>' in html
        assert (
            '<span id="serverStatusOff" class="status-off" style="display: none;">'
            in html
        )

    def test_action_response_serves_the_committed_revision(
        self, auth_client, web_app_factory
    ):
        self._commit_newer_snapshot(web_app_factory)

        response = auth_client.post(
            "/action",
            data={"action": "getStatus"},
            content_type="application/x-www-form-urlencoded",
        )

        body = response.get_json()
        assert body["data"]["revision"] == 3
        assert body["data"]["state"] == "RUNNING"

    def test_stream_connection_serves_the_committed_revision(
        self, auth_client, web_app_factory
    ):
        import json

        self._commit_newer_snapshot(web_app_factory)

        response = auth_client.get("/stream", buffered=False)
        try:
            event = json.loads(next(response.response).decode().removeprefix("data: "))
            assert event["data"]["revision"] == 3
            assert event["data"]["state"] == "RUNNING"
        finally:
            response.close()


class TestServerStartStopActions:
    """Test suite for server start/stop actions."""

    @pytest.mark.parametrize(
        "action,method",
        [("startServer", "start_server"), ("stopServer", "stop_server")],
    )
    def test_action_dispatches_to_controller(
        self, auth_client, web_app_factory, settings, action, method
    ):
        """POST /action drives the controller and returns the committed snapshot."""
        response = auth_client.post(
            "/action",
            data={"action": action},
            content_type="application/x-www-form-urlencoded",
        )

        assert response.status_code == 200
        getattr(web_app_factory.palworld_controller, method).assert_called_once()
        body = response.get_json()
        assert body["data"]["state"] == "STOPPED"
        assert body["autoStop"]["stopDelay"] == round(settings.autoStop.stopDelay)


class TestKickPlayerAction:
    """Test suite for kick player action."""

    def test_kick_player_returns_json(self, auth_client, web_app_factory):
        """POST /kick routes the Steam ID to the controller."""
        response = auth_client.post(
            "/kick",
            data={"steam_id": "123456789"},
            content_type="application/x-www-form-urlencoded",
        )

        assert response.status_code == 200
        assert response.get_json()["success"] is True
        web_app_factory.palworld_controller.kick_player.assert_called_once_with(
            "123456789"
        )


class TestBanPlayerAction:
    """Test suite for ban player action."""

    def test_ban_player_returns_json(self, auth_client, web_app_factory):
        """POST /ban routes the Steam ID to the controller."""
        response = auth_client.post(
            "/ban",
            data={"steam_id": "123456789"},
            content_type="application/x-www-form-urlencoded",
        )

        assert response.status_code == 200
        assert response.get_json()["success"] is True
        web_app_factory.palworld_controller.ban_player.assert_called_once_with(
            "123456789"
        )


class TestUnbanPlayerAction:
    """Test suite for unban player action."""

    def test_unban_player_returns_json(self, auth_client, web_app_factory):
        """POST /unban routes the Steam ID to the controller."""
        response = auth_client.post(
            "/unban",
            data={"steam_id": "123456789"},
            content_type="application/x-www-form-urlencoded",
        )

        assert response.status_code == 200
        assert response.get_json()["success"] is True
        web_app_factory.palworld_controller.unban_player.assert_called_once_with(
            "123456789"
        )


class TestBanStateUpdates:
    @pytest.mark.parametrize("endpoint", ["/kick", "/ban", "/unban"])
    @pytest.mark.parametrize(
        "steam_id", ["", "steam_123,UID", "steam_123\nsteam_456", "steam_'123"]
    )
    def test_invalid_id_is_rejected_before_api_call(
        self, auth_client, web_app_factory, endpoint, steam_id
    ):
        response = auth_client.post(endpoint, data={"steam_id": steam_id})

        assert response.status_code == 400
        method = {
            "/kick": "kick_player",
            "/ban": "ban_player",
            "/unban": "unban_player",
        }[endpoint]
        getattr(web_app_factory.palworld_controller, method).assert_not_called()

    def test_ban_and_unban_update_response_and_sse_without_polling(
        self, auth_client, web_app_factory, tmp_path, settings
    ):
        import json
        import queue
        from src.banlist_manager import BanlistManager

        server = web_app_factory
        controller = server.palworld_controller
        manager = BanlistManager(server.bus, settings, str(tmp_path / "banlist.txt"))
        controller.ban_player.side_effect = manager.add_ban
        controller.unban_player.side_effect = manager.remove_ban
        snapshot = dict(controller.get_snapshot.return_value)
        controller.get_snapshot.side_effect = lambda: {
            **snapshot,
            "banned_players": manager.get_banned_players(),
        }
        events = queue.Queue()
        server._sse_clients.append(events)

        for endpoint, expected in [("/ban", ["steam_123"]), ("/unban", [])]:
            response = auth_client.post(endpoint, data={"steam_id": "steam_123"})
            body = response.get_json()
            assert body["success"] is True
            assert body["data"]["banned_players"] == expected
            event = json.loads(events.get_nowait().removeprefix("data: "))
            assert event["data"]["banned_players"] == expected
            assert auth_client.get("/banned").get_json()["banned_players"] == expected

    def test_stale_poll_cannot_restore_removed_ban(self, auth_client, web_app_factory):
        server = web_app_factory
        assert (
            server.palworld_controller.get_snapshot.return_value["banned_players"] == []
        )

        server._on_committed({"banned_players": ["steam_old"]})

        assert server.snapshot["banned_players"] == []
        assert auth_client.get("/banned").get_json()["banned_players"] == []

    def test_stream_reads_current_banlist(self, auth_client, web_app_factory):
        import json

        controller = web_app_factory.palworld_controller
        controller.get_snapshot.return_value = {
            **controller.get_snapshot.return_value,
            "banned_players": ["steam_123"],
        }
        response = auth_client.get("/stream", buffered=False)
        try:
            event = json.loads(next(response.response).decode().removeprefix("data: "))
            assert event["data"]["banned_players"] == ["steam_123"]
        finally:
            response.close()


class TestSessionTimeoutRedirectsToLogin:
    """Test suite for session timeout behavior."""

    def test_session_timeout_redirects_to_login(self, client):
        """An unauthenticated request is sent to the login page."""
        response = client.get("/")

        assert response.status_code == 302
        assert "/login" in response.headers["Location"]


class TestLockedOutUserCantLogin:
    """Test suite for account lockout behavior."""

    def test_locked_out_user_cannot_login(self, web_app_factory):
        """After max failed attempts the login page is replaced by a lockout notice.

        The countdown and per-attempt behaviour is covered in
        TestFailedLoginFlow; this pins the locked-out page itself.
        """
        client = web_app_factory.app.test_client()
        for attempt in range(5):
            response = client.post(
                "/login",
                data={"username": "admin", "password": f"wrong_password_{attempt}"},
                follow_redirects=False,
            )
            assert response.status_code == 200

        locked = client.post(
            "/login",
            data={"username": "test_admin", "password": "test_web_password"},
            follow_redirects=False,
        )

        html = locked.get_data(as_text=True)
        assert "Too many failed attempts. Try again in" in html
        assert "Locked Out" in html
        assert client.get("/").status_code == 302


def make_settings_server(settings):
    """Build a WebServer from *settings* so its own section values are wired in."""
    from unittest.mock import MagicMock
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
    server = WebServer(controller, settings=settings, bus=EventBus())
    server.app.config["WTF_CSRF_ENABLED"] = False
    return server


class TestRateLimiting:
    """Requests are limited in-process, with no Flask-Limiter threads."""

    def test_requests_over_the_limit_are_refused(self, settings):
        settings.security.rateLimitRequests = 2
        client = make_settings_server(settings).app.test_client()

        assert client.get("/").status_code == 302
        assert client.get("/").status_code == 302

        refused = client.get("/")
        assert refused.status_code == 429
        assert refused.headers["Retry-After"].isdigit()

    def test_login_is_exempt(self, settings):
        """LoginAttemptTracker owns login throttling, so the limiter skips it."""
        settings.security.rateLimitRequests = 1
        client = make_settings_server(settings).app.test_client()

        assert client.get("/").status_code == 302
        assert client.get("/").status_code == 429

        assert client.get("/login").status_code == 200
        assert client.get("/login").status_code == 200

    def test_disabled_limiter_never_refuses(self, settings):
        settings.security.rateLimitEnabled = False
        settings.security.rateLimitRequests = 1
        client = make_settings_server(settings).app.test_client()

        assert [client.get("/").status_code for _ in range(5)] == [302] * 5


class TestNoTimerThreads:
    def test_serving_requests_starts_no_timer_threads(self, settings, monkeypatch):
        """Limiter storage must not spawn a threading.Timer per request."""
        timers = []
        real_timer = threading.Timer

        def recording_timer(*args, **kwargs):
            timers.append(args)
            return real_timer(*args, **kwargs)

        monkeypatch.setattr(threading, "Timer", recording_timer)

        client = make_settings_server(settings).app.test_client()
        client.get("/login")
        client.get("/")

        assert timers == []
        assert [t for t in threading.enumerate() if isinstance(t, real_timer)] == []


class TestStreamShutdown:
    def test_close_wakes_a_waiting_stream(self, auth_client, web_app_factory):
        """A stream blocked in its 30 s wait returns as soon as the server closes."""
        response = auth_client.get("/stream", buffered=False)
        try:
            next(response.response)  # initial snapshot; the stream is now waiting
            done = threading.Event()

            def read_next():
                try:
                    next(response.response)
                except StopIteration:
                    pass
                done.set()

            reader = threading.Thread(target=read_next, daemon=True)
            reader.start()
            time.sleep(0.05)  # let the reader block in the stream's wait

            started = time.monotonic()
            web_app_factory.close()

            assert done.wait(timeout=5)
            assert time.monotonic() - started < 1
        finally:
            response.close()


class TestStartOnExit:
    def test_on_exit_is_called_when_the_server_stops(self, settings):
        import socket

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            settings.web.port = probe.getsockname()[1]
        server = make_settings_server(settings)
        exited = threading.Event()

        server.start(on_exit=exited.set)
        try:
            assert server.is_serving() is True
        finally:
            server.close()

        assert exited.wait(timeout=5)
