# Copyright (c) 2024 Nomomo
# Copyright (c) 2026 Kevin Perez - Modified work
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.

import contextlib
import os
import sys
import socket
import json
import queue
import re
from urllib.parse import urlencode
from flask import Flask, render_template, request, jsonify, redirect, url_for, Response
from flask_login import (
    LoginManager,
    login_user,
    logout_user,
    login_required,
    current_user,
)
from flask_wtf.csrf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from datetime import timedelta
from src.palworld_control import PalWorldController
from src.events import EventBus, Event
from src.auth import User, LoginAttemptTracker
from src.version import get_monitor_version
import logging
import threading


BUG_REPORT_URL = "https://github.com/kevinnio/palworld-monitor/issues/new"


def format_duration(seconds) -> str:
    """Format a non-negative integer duration in seconds as e.g. '1h 2m 3s'."""
    if type(seconds) is not int or seconds < 0:
        return "—"

    parts = []
    remaining = seconds
    for size, label in ((86400, "d"), (3600, "h"), (60, "m"), (1, "s")):
        value, remaining = divmod(remaining, size)
        if value:
            parts.append(f"{value}{label}")
    return " ".join(parts) or "0s"


class WebServer:
    def __init__(
        self,
        palworld_controller: PalWorldController,
        bus: EventBus,
        settings,
    ):
        """Initialize the web server with a PalWorld controller instance.

        Args:
            palworld_controller: Instance of PalWorldController to handle server operations
            bus: Notification bus carrying committed lifecycle/roster state
            settings: The application settings instance this app runs with.
        """
        self._settings = settings
        self.palworld_controller = palworld_controller
        self.bus = bus

        if getattr(sys, "frozen", False):
            base = sys._MEIPASS
        else:
            base = os.path.dirname(__file__)
        self.app = Flask(
            __name__,
            template_folder=os.path.join(base, "templates"),
            static_folder=os.path.join(base, "static"),
        )
        self.ip = "Unknown"

        self._lock = threading.RLock()
        self.snapshot = self._read_snapshot()
        self._subscribed = False

        # Configure session
        self.app.secret_key = self._settings.sessionSecretKey
        self.app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(
            seconds=self._settings.sessionTimeout
        )

        # Initialize CSRF protection
        self.csrf = CSRFProtect(self.app)

        # Initialize rate limiter. Login is exempt: LoginAttemptTracker owns
        # that throttle, and both counting the same request would lock out
        # at an unpredictable attempt count.
        self.limiter = Limiter(
            app=self.app,
            key_func=get_remote_address,
            storage_uri="memory://",
            default_limits=[
                f"{self._settings.rateLimitRequests} per {self._settings.rateLimitWindow} seconds"
            ],
            enabled=self._settings.rateLimitEnabled,
        )

        # Initialize Flask-login
        self.login_manager = LoginManager()
        self.login_manager.init_app(self.app)
        self.login_manager.login_view = "login"
        self.login_manager.login_message = "Please log in to access this page."

        # Initialize login attempt tracker
        self.login_tracker = LoginAttemptTracker(
            max_attempts=self._settings.maxLoginAttempts,
            lockout_duration=self._settings.lockoutDuration,
        )

        # Register user loader
        @self.login_manager.user_loader
        def load_user(user_id):
            if user_id == self._settings.webUsername:
                return User(user_id)
            return None

        # Register template filters and routes
        self.app.add_template_filter(format_duration, "duration")
        self._register_routes()

        self._sse_clients: list[queue.Queue] = []
        self._sse_lock = threading.RLock()

        self._subscribe()

    # ------------------------------------------------------------------
    # Committed state
    # ------------------------------------------------------------------

    def _subscribe(self):
        if self._subscribed:
            return
        self.bus.subscribe(Event.SERVER_STARTED, self._on_committed)
        self.bus.subscribe(Event.SERVER_STOPPED, self._on_committed)
        self.bus.subscribe(Event.SERVER_STATUS, self._on_committed)
        self.bus.subscribe(Event.LIFECYCLE_CHANGED, self._on_committed)
        self.bus.subscribe(Event.BAN_ADDED, self._on_committed)
        self.bus.subscribe(Event.BAN_REMOVED, self._on_committed)
        self._subscribed = True

    def close(self):
        if not self._subscribed:
            return
        self.bus.unsubscribe(Event.SERVER_STARTED, self._on_committed)
        self.bus.unsubscribe(Event.SERVER_STOPPED, self._on_committed)
        self.bus.unsubscribe(Event.SERVER_STATUS, self._on_committed)
        self.bus.unsubscribe(Event.LIFECYCLE_CHANGED, self._on_committed)
        self.bus.unsubscribe(Event.BAN_ADDED, self._on_committed)
        self.bus.unsubscribe(Event.BAN_REMOVED, self._on_committed)
        self._subscribed = False

    def _read_snapshot(self) -> dict:
        snapshot = dict(self.palworld_controller.get_snapshot())
        snapshot["revision"] = snapshot.get("revision", 0)
        snapshot["players"] = list(snapshot.get("players", []))
        snapshot["banned_players"] = list(snapshot.get("banned_players", []))
        return snapshot

    def _cache_snapshot(self, snapshot: dict) -> dict:
        """Keep the newest snapshot; equal revisions refresh ban data."""
        if snapshot["revision"] >= self.snapshot.get("revision", 0):
            self.snapshot = snapshot
        return snapshot

    def _refresh_snapshot(self) -> dict:
        """Take one consistent snapshot and cache it for this notification."""
        with self._lock:
            return self._cache_snapshot(self._read_snapshot())

    def _on_committed(self, data=None):
        # Serialize refresh+broadcast so concurrent notifications and ban
        # request threads cannot emit snapshots out of revision order.
        with self._lock:
            snapshot = self._read_snapshot()
            if snapshot["revision"] < self.snapshot.get("revision", 0):
                return
            self.snapshot = snapshot
            self._broadcast_sse(self._payload(snapshot))

    def _payload(self, snapshot: dict) -> dict:
        return {
            "data": dict(snapshot),
            "autoStopDelay": round(self._settings.autoStopDelay),
        }

    def _register_routes(self):
        """Register Flask routes with the application."""

        @self.app.context_processor
        def monitor_context():
            version = get_monitor_version()
            params = {"template": "bug_report.yml"}
            if version:
                params["monitor-version"] = version
            return {
                "monitor_version": version,
                "bug_report_url": f"{BUG_REPORT_URL}?{urlencode(params)}",
            }

        @self.app.route("/login", methods=["GET", "POST"])
        @self.csrf.exempt
        @self.limiter.exempt
        def login():
            return self._handle_login()

        @self.app.route("/logout", methods=["POST"])
        @login_required
        def logout():
            logout_user()
            return redirect(url_for("login"))

        @self.app.route("/")
        @login_required
        def index():
            return self._handle_index()

        @self.app.route("/action", methods=["POST"])
        @login_required
        def web_server_action():
            return self._handle_action()

        @self.app.route("/kick", methods=["POST"])
        @login_required
        def kick_player():
            return self._handle_kick()

        @self.app.route("/ban", methods=["POST"])
        @login_required
        def ban_player():
            return self._handle_ban()

        @self.app.route("/unban", methods=["POST"])
        @login_required
        def unban_player():
            return self._handle_unban()

        @self.app.route("/banned", methods=["GET"])
        @login_required
        def get_banned_players():
            return self._handle_get_banned()

        @self.app.route("/stream")
        def stream():
            if not current_user.is_authenticated:
                return jsonify(error="Unauthorized"), 401
            return self._handle_stream()

    # ------------------------------------------------------------------
    # SSE helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _sse_message(payload) -> str:
        return f"data: {json.dumps(payload)}\n\n"

    def _broadcast_sse(self, payload):
        """Push *payload* to every connected SSE client."""
        text = self._sse_message(payload)
        with self._sse_lock:
            dead = []
            for q in self._sse_clients:
                try:
                    q.put_nowait(text)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._sse_clients.remove(q)

    def _handle_stream(self):
        """Return a streaming response that pushes server-status events."""
        q: queue.Queue = queue.Queue(maxsize=32)
        with self._lock:
            # Capture the initial snapshot before the queue can receive events,
            # all under the same lock as refresh/broadcast.
            snapshot = self._cache_snapshot(self._read_snapshot())
            with self._sse_lock:
                self._sse_clients.append(q)
            initial_payload = self._payload(snapshot)

        def generate():
            try:
                yield self._sse_message(initial_payload)

                while True:
                    try:
                        msg = q.get(timeout=30)
                        yield msg
                    except queue.Empty:
                        # Send a keepalive comment so the connection isn't dropped
                        yield ": keepalive\n\n"
            finally:
                with self._sse_lock, contextlib.suppress(ValueError):
                    self._sse_clients.remove(q)

        return Response(generate(), mimetype="text/event-stream")

    def _handle_login(self):
        """Handle login page and authentication."""
        ip_address = request.remote_addr

        # Check if locked out
        if self.login_tracker.is_locked_out(ip_address):
            remaining = self.login_tracker.get_lockout_time_remaining(ip_address)
            return render_template(
                "login.html",
                error=f"Too many failed attempts. Try again in {remaining} seconds.",
                locked_out=True,
            )

        if request.method == "POST":
            username = request.form.get("username")
            password = request.form.get("password")
            remember = request.form.get("remember") == "on"

            if (
                username == self._settings.webUsername
                and password == self._settings.webPassword
            ):
                user = User(username)
                login_user(
                    user,
                    remember=remember,
                    duration=timedelta(days=7 if remember else 0),
                )
                self.login_tracker.record_successful_login(ip_address)

                next_page = request.args.get("redirect", "/")
                return redirect(next_page)
            else:
                self.login_tracker.record_failed_attempt(ip_address)
                remaining = self.login_tracker.get_remaining_attempts(ip_address)

                logging.warning(
                    f"Failed login attempt from {ip_address} for user {username}"
                )

                error_msg = "Invalid credentials."
                warning_msg = None

                if remaining == 0:
                    error_msg = "Too many failed attempts. Account locked."
                elif remaining <= 2:
                    warning_msg = f"{remaining} attempts remaining before lockout"

                return render_template(
                    "login.html", error=error_msg, warning=warning_msg
                )

        return render_template("login.html")

    def _get_server_ip(self):
        """Return this host's address on the interface that routes off-host."""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                # No packets are sent; this only asks the routing table which
                # interface would carry traffic, unlike gethostbyname(), which
                # fails or returns loopback on hosts with no resolvable name.
                probe.connect(("8.8.8.8", 80))
                lan_ip = probe.getsockname()[0]
        except OSError as e:
            logging.warning(f"Error while getting server IP: {e}")
            return "unknown"
        return f"{lan_ip}:{self._settings.palworldServerPort}"

    def _json_state(self, **extra):
        """Build a JSON response dict from one consistent committed snapshot."""
        return jsonify(
            data=self._refresh_snapshot(),
            autoStopDelay=round(self._settings.autoStopDelay),
            **extra,
        )

    def _handle_index(self):
        """Handle the main page route."""
        snapshot = self._refresh_snapshot()
        current_server_info = dict(snapshot)
        if self._settings.showServerIPAddress:
            current_server_info["IPAddress"] = self._get_server_ip()
        else:
            current_server_info["IPAddress"] = "Unknown"

        return render_template(
            "index.html",
            controlServerThroughWeb=self._settings.controlServerThroughWeb,
            canSyncBans=(
                self._settings.controlServerThroughWeb
                and bool(getattr(self.palworld_controller, "can_sync_bans", False))
            ),
            showServerIPAddress=self._settings.showServerIPAddress,
            autoStopEnabled=self._settings.autoStop,
            data=current_server_info,
            autoStopDelay=round(self._settings.autoStopDelay),
            current_user=current_user,
        )

    def _handle_action(self):
        """Handle server action requests."""
        action = request.form.get("action")
        logging.info(
            f"Server action '{action}' by {current_user.username} from {request.remote_addr}"
        )
        if action == "startServer":
            self.palworld_controller.start_server()
        elif action == "stopServer":
            self.palworld_controller.stop_server()
        elif action == "syncBans":
            return self._handle_sync_bans()
        return self._json_state()

    def _handle_sync_bans(self):
        """Handle a request to converge the server's banlist with its bans."""
        report = self.palworld_controller.sync_bans()
        success = bool(getattr(report, "ok", False))
        return self._json_state(
            success=success,
            message=self._sync_message(report, success),
        )

    @staticmethod
    def _sync_message(report, success) -> str:
        """Present a ban sync report as one line of dashboard feedback."""
        if not success:
            reason = getattr(report, "reason", None)
            if not reason:
                reason = "the server's ban list could not be read"
            return f"Bans were not synchronized: {reason}."

        added = list(getattr(report, "added", []) or [])
        removed = list(getattr(report, "removed", []) or [])
        if not added and not removed:
            return "The banlist already matches the players the server bans."

        message = f"Updated the banlist: {len(added)} added, {len(removed)} removed."
        if not getattr(report, "reconciled", False):
            message += (
                " The server does not report its own ban list, so this change is "
                "not confirmed against it."
            )
        return message

    def _handle_player_action(self, log_verb, success_message, fail_message, action):
        steam_id = request.form.get("steam_id")
        if not steam_id or not re.fullmatch(r"[A-Za-z0-9_:-]{1,128}", steam_id):
            return jsonify(success=False, message="A valid Steam ID is required"), 400
        logging.info(
            f"{log_verb} player {steam_id} by {current_user.username} from {request.remote_addr}"
        )
        success = action(steam_id)
        return self._json_state(
            success=success,
            message=success_message if success else fail_message,
        )

    def _handle_kick(self):
        """Handle player kick request."""
        return self._handle_player_action(
            "Kicked",
            "Player kicked successfully",
            "Player kick failed",
            self.palworld_controller.kick_player,
        )

    def _handle_ban(self):
        """Handle player ban request."""
        return self._handle_player_action(
            "Banned",
            "Player banned successfully",
            "Player ban failed",
            self.palworld_controller.ban_player,
        )

    def _handle_unban(self):
        """Handle player unban request."""
        return self._handle_player_action(
            "Unbanned",
            "Player unbanned successfully",
            "Player unban failed",
            self.palworld_controller.unban_player,
        )

    def _handle_get_banned(self):
        """Handle request to get list of banned players."""
        snapshot = self._refresh_snapshot()
        return jsonify(success=True, banned_players=list(snapshot["banned_players"]))

    def run(self):
        """Start the web server.  Blocks the calling thread."""
        logging.info(
            f"Web server start - listening on 0.0.0.0:{self._settings.webServerPort}"
        )
        self.app.run(host="0.0.0.0", port=self._settings.webServerPort, debug=False)
