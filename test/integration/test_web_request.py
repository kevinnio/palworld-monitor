"""
Request-level integration tests for PalWorld Monitor web interface.

These tests use Flask's test client to exercise the full HTTP request/response pipeline,
including template rendering, session management, CSRF protection, and all API routes.
Tests run in-process without needing an actual HTTP server or browser.
"""

from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import logging
import re
import shutil
import subprocess
import threading
import time

import pytest

from src.web_server import DEFAULT_PALETTE, PALETTES


class TestLoginPageRendering:
    """Test suite for login page rendering."""

    def test_login_page_renders(self, client):
        """GET /login renders the login template with no errors."""
        response = client.get("/login")
        assert response.status_code == 200
        assert b"palworld-monitor" in response.data
        assert b"Admin Login" in response.data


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

    def test_successful_login_redirects_and_authenticates_session(self, auth_client):
        """POST valid credentials redirects to / and authenticates subsequent requests."""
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

        dashboard = auth_client.get("/")
        assert dashboard.status_code == 200
        assert b'id="serverName"' in dashboard.data
        assert b"Player roster" in dashboard.data

    @pytest.mark.parametrize(
        "target",
        ["https://evil.example", "//evil.example", "/\\evil.example", "relative"],
    )
    def test_login_redirect_rejects_external_targets(self, client, settings, target):
        response = client.post(
            "/login",
            query_string={"redirect": target},
            data={
                "username": settings.web.username,
                "password": settings.web.password,
            },
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.headers["Location"] == "/"

    def test_login_redirect_keeps_a_local_path(self, client, settings):
        response = client.post(
            "/login",
            query_string={"redirect": "/players"},
            data={
                "username": settings.web.username,
                "password": settings.web.password,
            },
            follow_redirects=False,
        )

        assert response.headers["Location"] == "/players"


class TestFailedLoginFlow:
    """Test suite for failed login and lockout flow."""

    def test_failed_attempts_count_down_then_lock_out(self, web_app_factory):
        """Failures show errors, warn as attempts run low, and block even valid credentials."""
        client = web_app_factory.app.test_client()

        def fail_login():
            return client.post(
                "/login",
                data={"username": "admin", "password": "wrong_password"},
                follow_redirects=False,
            )

        # settings.security.maxLoginAttempts is 5; warnings start at two remaining.
        first = fail_login()
        assert first.status_code == 200
        first_html = first.get_data(as_text=True)
        assert "Invalid credentials" in first_html
        assert "attempts remaining" not in first_html

        assert "attempts remaining" not in fail_login().get_data(as_text=True)
        assert "2 attempts remaining before lockout" in fail_login().get_data(
            as_text=True
        )
        assert "1 attempts remaining before lockout" in fail_login().get_data(
            as_text=True
        )
        assert "Too many failed attempts. Account locked." in fail_login().get_data(
            as_text=True
        )

        locked = client.post(
            "/login",
            data={"username": "test_admin", "password": "test_web_password"},
            follow_redirects=False,
        )
        locked_html = locked.get_data(as_text=True)
        assert "Too many failed attempts. Try again in" in locked_html
        assert "Locked Out" in locked_html
        assert client.get("/").status_code == 302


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

        assert 'id="palServerVersion"' in html
        assert "v1.0.4" in html
        assert 'id="monitorVersion"' in html
        assert "v1.20" in html
        assert 'id="uptime"' in html
        assert "0s" in html
        assert "Palpagos Dedicated" in html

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

        assert "1h 12m 5s" in html
        assert 'data-active="true"' in html
        assert "1m 15s" in html

        snapshot["autoStopRemainingSeconds"] = None
        html_idle = auth_client.get("/").get_data(as_text=True)
        assert "10m" in html_idle

    def test_server_ip_uses_game_port_and_includes_copy_button(
        self, auth_client, settings
    ):
        settings.web.showServerIP = True
        settings.palserver.port = 8211
        settings.web.port = 8213

        html = auth_client.get("/").get_data(as_text=True)

        assert f':{settings.palserver.port}"' in html
        assert f':{settings.web.port}"' not in html
        assert 'id="revealIpBtn"' in html
        assert 'data-copy-target="IP"' in html
        assert "••••••••</span>" in html
        copy_tag = html.split('id="copyIpBtn"', 1)[1].split(">", 1)[0]
        assert "display: none;" in copy_tag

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
        assert f'<html lang="en" data-theme="{theme}" data-palette="cattiva">' in html
        mode_button = self._radio_button(html, "theme-mode-option", "data-mode", theme)
        assert 'aria-checked="true"' in mode_button
        assert 'tabindex="0"' in mode_button

    @pytest.mark.parametrize("path", ["/", "/login"])
    @pytest.mark.parametrize(
        "cookie,expected",
        [
            ("cattiva", "cattiva"),
            ("sekhmet", "sekhmet"),
            ("solenne", "solenne"),
            ("chillet", "chillet"),
            ("dupin", "dupin"),
            ("eidrolon", "eidrolon"),
            ("zoe", "zoe"),
            ("lamball", "lamball"),
            ("nonexistent", "cattiva"),
            (None, "cattiva"),
        ],
    )
    def test_dashboard_and_login_share_palette_preference(
        self, auth_client, path, cookie, expected
    ):
        if cookie is not None:
            auth_client.set_cookie("palette", cookie)
        html = auth_client.get(path).get_data(as_text=True)
        assert f'<html lang="en" data-theme="system" data-palette="{expected}">' in html
        assert (
            f'<img class="mascot" data-mascot-img src="/static/mascots/{expected}.webp"'
            f' alt="" data-mascot-palette="{expected}">' in html
        )
        palette_button = self._radio_button(
            html, "theme-swatch-option", "data-palette", expected
        )
        assert 'aria-checked="true"' in palette_button
        assert 'tabindex="0"' in palette_button

    @pytest.mark.parametrize("path", ["/", "/login"])
    def test_missing_mascot_asset_falls_back_to_default_and_warns(
        self, settings, tmp_path, caplog, path
    ):
        static_dir = tmp_path / "static"
        (static_dir / "mascots").mkdir(parents=True)
        (static_dir / "mascots" / "cattiva.webp").write_bytes(b"")

        with caplog.at_level(logging.WARNING):
            server = make_settings_server(settings, static_folder=static_dir)

        assert any(
            "Mascot asset missing for palette 'chillet'" in rec.message
            and DEFAULT_PALETTE.mascot in rec.message
            for rec in caplog.records
        )

        test_client = server.app.test_client()
        if path == "/":
            login = test_client.post(
                "/login",
                data={
                    "username": settings.web.username,
                    "password": settings.web.password,
                },
                follow_redirects=False,
            )
            assert login.status_code == 302
        test_client.set_cookie("palette", "chillet")
        html = test_client.get(path).get_data(as_text=True)

        assert 'data-palette="chillet"' in html
        assert (
            f'<img class="mascot" data-mascot-img src="/static/{DEFAULT_PALETTE.mascot}"'
            ' alt="" data-mascot-palette="cattiva">' in html
        )

    def test_missing_static_folder_and_missing_default_mascot_warnings(
        self, settings, tmp_path, caplog
    ):
        missing_static = tmp_path / "missing_static"
        with caplog.at_level(logging.WARNING):
            make_settings_server(settings, static_folder=missing_static)

        static_warnings = [
            rec.message for rec in caplog.records if rec.levelno == logging.WARNING
        ]
        assert len(static_warnings) == 1
        assert "Static folder unavailable" in static_warnings[0]

        caplog.clear()
        static_dir = tmp_path / "static"
        (static_dir / "mascots").mkdir(parents=True)
        with caplog.at_level(logging.WARNING):
            make_settings_server(settings, static_folder=static_dir)

        default_warnings = [
            rec.message
            for rec in caplog.records
            if DEFAULT_PALETTE.mascot in rec.message
            and "Default mascot asset missing" in rec.message
        ]
        assert len(default_warnings) == 1
        assert "falling back to mascots/cattiva.webp" not in default_warnings[0]

    def test_palettes_have_matching_css_rules_and_mascot_assets(self):
        static_dir = Path(__file__).resolve().parents[2] / "src" / "static"
        styles = (static_dir / "styles.css").read_text(encoding="utf-8")

        for palette in PALETTES:
            assert f':root[data-palette="{palette.id}"]' in styles
            assert f'.theme-swatch[data-palette="{palette.id}"]' in styles
            assert (static_dir / palette.mascot).is_file()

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

    @staticmethod
    def _radio_button(html, css_class, attr_name, attr_value):
        match = re.search(
            rf'<button\b[^>]*class="{re.escape(css_class)}"'
            rf'[^>]*{re.escape(attr_name)}="{re.escape(attr_value)}"[^>]*>',
            html,
        )
        assert match is not None
        return match.group(0)


class TestScriptModules:
    """The dashboard loads its browser code as ES modules from static/js/."""

    js_dir = Path(__file__).resolve().parents[2] / "src" / "static" / "js"
    import_pattern = re.compile(r"""\bfrom\s+['"](\./[^'"]+)['"]""")

    @pytest.mark.parametrize("path", ["/", "/login"])
    def test_pages_load_the_module_entry(self, auth_client, path):
        html = auth_client.get(path).get_data(as_text=True)

        assert '<script type="module" src="/static/js/main.js"></script>' in html
        assert "script.js" not in html

    def test_module_graph_resolves_and_has_no_cycles(self):
        graph = {}

        def walk(path):
            if path.name in graph:
                return
            targets = []
            for spec in self.import_pattern.findall(path.read_text(encoding="utf-8")):
                target = (path.parent / spec).resolve()
                assert target.parent == path.parent.resolve(), (
                    f"{path.name} imports outside its folder: {spec}"
                )
                assert target.is_file(), f"{path.name} imports missing module {spec}"
                targets.append(target)
            graph[path.name] = [target.name for target in targets]
            for target in targets:
                walk(target)

        walk(self.js_dir / "main.js")
        assert set(graph) == {path.name for path in self.js_dir.glob("*.js")}

        visiting, visited = set(), set()

        def visit(name, stack):
            assert name not in visiting, (
                f"circular import: {' -> '.join(stack + [name])}"
            )
            if name in visited:
                return
            visiting.add(name)
            for target in graph[name]:
                visit(target, stack + [name])
            visiting.remove(name)
            visited.add(name)

        visit("main.js", [])

    def test_static_serves_every_module(self, auth_client):
        modules = sorted(self.js_dir.glob("*.js"))
        assert modules

        for path in modules:
            response = auth_client.get(f"/static/js/{path.name}")

            assert response.status_code == 200, path.name
            assert "javascript" in response.content_type, path.name
            assert response.data == path.read_bytes(), path.name

    @pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
    def test_modules_parse_as_javascript(self):
        node = shutil.which("node")
        for path in sorted(self.js_dir.glob("*.js")):
            result = subprocess.run(
                [node, "--check", str(path)], capture_output=True, text=True
            )
            assert result.returncode == 0, f"{path.name}: {result.stderr.strip()}"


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

    @pytest.mark.parametrize(
        "action,method",
        [("startServer", "start_server"), ("stopServer", "stop_server")],
    )
    def test_disabled_controls_do_not_reach_controller(
        self, auth_client, web_app_factory, settings, action, method
    ):
        settings.web.controlServer = False

        response = auth_client.post("/action", data={"action": action})

        assert response.status_code == 200
        assert response.get_json()["success"] is False
        getattr(web_app_factory.palworld_controller, method).assert_not_called()


class TestPlayerModerationActions:
    """Test suite for kick/ban/unban player actions."""

    @pytest.mark.parametrize(
        "endpoint,method",
        [
            ("/kick", "kick_player"),
            ("/ban", "ban_player"),
            ("/unban", "unban_player"),
        ],
    )
    def test_moderation_action_routes_to_controller(
        self, auth_client, web_app_factory, endpoint, method
    ):
        """POST moderation endpoint routes the Steam ID to the controller."""
        response = auth_client.post(
            endpoint,
            data={"steam_id": "123456789"},
            content_type="application/x-www-form-urlencoded",
        )

        assert response.status_code == 200
        assert response.get_json()["success"] is True
        getattr(web_app_factory.palworld_controller, method).assert_called_once_with(
            "123456789"
        )


class TestBanStateUpdates:
    def test_unavailable_ban_list_is_not_an_empty_list(
        self, auth_client, web_app_factory
    ):
        controller = web_app_factory.palworld_controller
        snapshot = dict(controller.get_snapshot.return_value)
        snapshot.update(banned_players=None, banlistAvailable=False)
        controller.get_snapshot.return_value = snapshot

        payload = auth_client.get("/banned").get_json()

        assert payload["success"] is False
        assert payload["banned_players"] is None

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
        path = tmp_path / "banlist.txt"
        path.write_text("")

        class Server:
            def ban_player(self, player):
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(f"{player['steam_id']}\n")
                return True

            def unban_player(self, player):
                path.write_text("", encoding="utf-8")
                return True

            def get_banned_players(self):
                return None

        manager = BanlistManager(server.bus, settings, str(path), client=Server())
        controller.ban_player.side_effect = manager.ban
        controller.unban_player.side_effect = manager.unban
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


class TestSessionTimeoutRedirectsToLogin:
    """Test suite for session timeout behavior."""

    def test_session_timeout_redirects_to_login(self, client):
        """An unauthenticated request is sent to the login page."""
        response = client.get("/")

        assert response.status_code == 302
        assert "/login" in response.headers["Location"]


def make_settings_server(settings, static_folder=None):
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
    server = WebServer(
        controller, settings=settings, bus=EventBus(), static_folder=static_folder
    )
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
