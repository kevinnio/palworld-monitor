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
from dataclasses import dataclass
import os
from pathlib import Path
import sys
import socket
import json
import queue
import re
from urllib.parse import urlencode, urlsplit
from flask import Flask, render_template, request, jsonify, redirect, url_for, Response
from flask_login import (
    LoginManager,
    login_user,
    logout_user,
    login_required,
    current_user,
)
from flask_wtf.csrf import CSRFProtect
from werkzeug.serving import make_server
from datetime import timedelta
from src.palworld_control import PalWorldController
from src.events import EventBus, Event
from src.auth import User, LoginAttemptTracker, RateLimiter
from src.version import get_monitor_version
from src.update_check import github_release_url
import logging
import threading

# How long `close()` waits for the request loop to notice the shutdown.
HTTP_SERVER_JOIN_TIMEOUT = 10

# Pushed to a stream's queue so its generator returns instead of waiting 30 s.
_SSE_SHUTDOWN = object()

# Routes the rate limiter leaves alone: static assets, and login, whose
# throttle LoginAttemptTracker owns.
_RATE_LIMIT_EXEMPT_ENDPOINTS = frozenset({"login", "static"})


BUG_REPORT_URL = "https://github.com/kevinnio/palworld-monitor/issues/new"


@dataclass(frozen=True)
class Palette:
    id: str
    label: str
    mascot: str  # path relative to static/


DEFAULT_PALETTE = Palette("cattiva", "Cattiva", "mascots/cattiva.webp")
PALETTES = (
    DEFAULT_PALETTE,
    Palette("sekhmet", "Sekhmet", "mascots/sekhmet.webp"),
    Palette("solenne", "Solenne", "mascots/solenne.webp"),
    Palette("chillet", "Chillet", "mascots/chillet.webp"),
    Palette("dupin", "Dupin", "mascots/dupin.webp"),
    Palette("eidrolon", "Eidrolon", "mascots/eidrolon.webp"),
    Palette("zoe", "Zoe", "mascots/zoe.webp"),
    Palette("lamball", "Lamball", "mascots/lamball.webp"),
)
PALETTE_IDS = frozenset(p.id for p in PALETTES)
THEME_MODES = ("system", "dark", "light")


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
        static_folder=None,
    ):
        """Initialize the web server with a PalWorld controller instance.

        Args:
            palworld_controller: Instance of PalWorldController to handle server operations
            bus: Notification bus carrying committed lifecycle/roster state
            settings: The application settings instance this app runs with.
            static_folder: Optional override for Flask's static asset directory.
        """
        self._settings = settings
        self.palworld_controller = palworld_controller
        self.bus = bus

        if getattr(sys, "frozen", False):
            base = sys._MEIPASS
        else:
            base = os.path.dirname(__file__)
        resolved_static = (
            os.fspath(static_folder)
            if static_folder is not None
            else os.path.join(base, "static")
        )
        self.app = Flask(
            __name__,
            template_folder=os.path.join(base, "templates"),
            static_folder=resolved_static,
        )
        self._mascot_paths, self._mascot_palette_ids = self._resolve_mascot_paths()
        self.ip = "Unknown"

        self._lock = threading.RLock()
        # The release notice is web state, not lifecycle state: the check worker
        # hands it over here, and every snapshot the dashboard serves carries it.
        self._monitor_update = None
        self.snapshot = self._read_snapshot()
        self._subscribed = False

        # Configure session
        security = self._settings.security
        self.app.secret_key = security.sessionSecretKey
        self.app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(
            seconds=security.sessionTimeout
        )

        # Initialize CSRF protection
        self.csrf = CSRFProtect(self.app)

        # Initialize rate limiter. Login is exempt: LoginAttemptTracker owns
        # that throttle, and both counting the same request would lock out
        # at an unpredictable attempt count.
        self.rate_limiter = RateLimiter(
            max_requests=security.rateLimitRequests,
            window_seconds=security.rateLimitWindow,
            enabled=security.rateLimitEnabled,
        )

        @self.app.before_request
        def enforce_rate_limit():
            if request.endpoint in _RATE_LIMIT_EXEMPT_ENDPOINTS:
                return None
            if self.rate_limiter.allow(request.remote_addr):
                return None
            return (
                "Too many requests",
                429,
                {
                    "Retry-After": str(
                        self.rate_limiter.retry_after(request.remote_addr)
                    )
                },
            )

        # Initialize Flask-login
        self.login_manager = LoginManager()
        self.login_manager.init_app(self.app)
        self.login_manager.login_view = "login"
        self.login_manager.login_message = "Please log in to access this page."

        # Initialize login attempt tracker
        self.login_tracker = LoginAttemptTracker(
            max_attempts=security.maxLoginAttempts,
            lockout_duration=security.lockoutDuration,
        )

        # Register user loader
        @self.login_manager.user_loader
        def load_user(user_id):
            if user_id == self._settings.web.username:
                return User(user_id)
            return None

        # Register template filters and routes
        self.app.add_template_filter(format_duration, "duration")
        self.app.add_template_filter(github_release_url, "github_release_url")
        self._register_routes()

        self._sse_clients: list[queue.Queue] = []
        self._sse_lock = threading.RLock()
        self._closing = threading.Event()
        self._http_server = None
        self._http_thread = None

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
        self.bus.subscribe(Event.SERVER_UPDATE, self._on_committed)
        self._subscribed = True

    def close(self):
        """Stop serving, then unsubscribe; safe when the server never started."""
        self._closing.set()
        self._wake_sse_clients()
        self._stop_http_server()
        if not self._subscribed:
            return
        self.bus.unsubscribe(Event.SERVER_STARTED, self._on_committed)
        self.bus.unsubscribe(Event.SERVER_STOPPED, self._on_committed)
        self.bus.unsubscribe(Event.SERVER_STATUS, self._on_committed)
        self.bus.unsubscribe(Event.LIFECYCLE_CHANGED, self._on_committed)
        self.bus.unsubscribe(Event.BAN_ADDED, self._on_committed)
        self.bus.unsubscribe(Event.BAN_REMOVED, self._on_committed)
        self.bus.unsubscribe(Event.SERVER_UPDATE, self._on_committed)
        self._subscribed = False

    def _stop_http_server(self):
        """Shut the listener down and wait for its thread, if it is serving."""
        if self._http_server is None:
            return
        self._http_server.shutdown()
        if self._http_thread is not None:
            self._http_thread.join(timeout=HTTP_SERVER_JOIN_TIMEOUT)
            if self._http_thread.is_alive():
                logging.warning("The dashboard thread did not stop in time")
        self._http_server.server_close()
        self._http_server = None
        self._http_thread = None

    def _read_snapshot(self) -> dict:
        snapshot = dict(self.palworld_controller.get_snapshot())
        snapshot["revision"] = snapshot.get("revision", 0)
        snapshot["players"] = list(snapshot.get("players", []))
        banned_players = snapshot.get("banned_players")
        snapshot["banned_players"] = (
            list(banned_players) if banned_players is not None else None
        )
        snapshot["banlistAvailable"] = snapshot.get(
            "banlistAvailable", banned_players is not None
        )
        snapshot["monitorUpdate"] = self._monitor_update
        return snapshot

    def set_monitor_update(self, notice):
        """Take a release notice from the check worker and show it at once.

        The notice is web state: it is merged into the snapshot every reader
        gets, and the current snapshot is broadcast through the ordinary SSE
        path. An equal revision lands, the way a ban change does, so a page
        that is already open updates without waiting for a lifecycle change.
        """
        payload = None
        if notice is not None:
            download_url = github_release_url(getattr(notice, "download_url", None))
            download_label = getattr(notice, "download_label", None)
            download = None
            if (
                download_url
                and isinstance(download_label, str)
                and download_label.strip()
            ):
                download = {"url": download_url, "label": download_label.strip()}
            payload = {
                "current": notice.current,
                "latest": notice.latest,
                "url": notice.url,
                "notes": [
                    {"kind": block.kind, "text": block.text} for block in notice.notes
                ],
                "download": download,
            }
        with self._lock:
            self._monitor_update = payload
            accepted, snapshot = self._accept_snapshot(self._read_snapshot())
            if not accepted:
                # The cached snapshot is newer than the controller read; the
                # notice still belongs to it, or this handover would be lost.
                self.snapshot = {**self.snapshot, "monitorUpdate": payload}
                snapshot = self.snapshot
            self._broadcast_sse(self._payload(snapshot))

    def _accept_snapshot(self, snapshot: dict) -> tuple[bool, dict]:
        """Apply the dashboard's one rule for which snapshot it keeps.

        A read at or above the cached revision becomes the current snapshot —
        an equal revision is how a ban change lands, since the server reports
        no ban list of its own — and an older read leaves the newer snapshot
        already cached in place. Every path serves from here, so a page load,
        an action response and an SSE connection never answer with data older
        than the newest snapshot the dashboard has accepted.

        Callers hold ``self._lock``, the one lock for accepting and serving.

        Returns:
            (accepted, current): *accepted* is False only when the read was
            older, so a notification has nothing new to broadcast; *current*
            is the snapshot to serve, which is the accepted read or the
            newer one already cached.
        """
        accepted = snapshot["revision"] >= self.snapshot.get("revision", 0)
        if accepted:
            self.snapshot = snapshot
        return accepted, self.snapshot

    def _refresh_snapshot(self) -> dict:
        """Read the controller once and return the snapshot to serve."""
        with self._lock:
            return self._accept_snapshot(self._read_snapshot())[1]

    def _on_committed(self, data=None):
        # Serialize accept+broadcast so concurrent notifications and ban
        # request threads cannot emit snapshots out of revision order.
        with self._lock:
            accepted, snapshot = self._accept_snapshot(self._read_snapshot())
            if not accepted:
                return
            self._broadcast_sse(self._payload(snapshot))

    def _payload(self, snapshot: dict) -> dict:
        return {
            "data": dict(snapshot),
            "autoStop": {"stopDelay": round(self._settings.autoStop.stopDelay)},
        }

    def _resolve_mascot_paths(self) -> tuple[dict[str, str], dict[str, str]]:
        """Resolve each palette's mascot path and framing palette ID once at startup."""
        static_root = Path(self.app.static_folder) if self.app.static_folder else None
        if static_root is None or not static_root.is_dir():
            logging.warning(
                "Static folder unavailable (%s); using default mascot paths",
                self.app.static_folder,
            )
            return (
                {palette.id: DEFAULT_PALETTE.mascot for palette in PALETTES},
                {palette.id: DEFAULT_PALETTE.id for palette in PALETTES},
            )

        paths: dict[str, str] = {}
        palette_ids: dict[str, str] = {}
        for palette in PALETTES:
            if (static_root / palette.mascot).is_file():
                paths[palette.id] = palette.mascot
                palette_ids[palette.id] = palette.id
            else:
                if palette.id == DEFAULT_PALETTE.id:
                    logging.warning("Default mascot asset missing (%s)", palette.mascot)
                else:
                    logging.warning(
                        "Mascot asset missing for palette '%s' (%s); falling back to %s",
                        palette.id,
                        palette.mascot,
                        DEFAULT_PALETTE.mascot,
                    )
                paths[palette.id] = DEFAULT_PALETTE.mascot
                palette_ids[palette.id] = DEFAULT_PALETTE.id
        return paths, palette_ids

    def _register_routes(self):
        """Register Flask routes with the application."""

        @self.app.context_processor
        def monitor_context():
            version = get_monitor_version()
            params = {"template": "bug_report.yml"}
            if version:
                params["monitor-version"] = version
            theme_cookie = request.cookies.get("theme")
            theme_mode = theme_cookie if theme_cookie in THEME_MODES else "system"
            palette_cookie = request.cookies.get("palette")
            palette = (
                palette_cookie if palette_cookie in PALETTE_IDS else DEFAULT_PALETTE.id
            )
            return {
                "monitor_version": version,
                "bug_report_url": f"{BUG_REPORT_URL}?{urlencode(params)}",
                "theme_mode": theme_mode,
                "palette": palette,
                "palettes": PALETTES,
                "mascot_urls": {
                    pid: url_for("static", filename=rel)
                    for pid, rel in self._mascot_paths.items()
                },
                "mascot_palette_ids": self._mascot_palette_ids,
                "default_mascot_url": url_for(
                    "static", filename=DEFAULT_PALETTE.mascot
                ),
            }

        @self.app.route("/login", methods=["GET", "POST"])
        @self.csrf.exempt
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

    def _wake_sse_clients(self):
        """Mark closing and send every stream the shutdown sentinel."""
        with self._sse_lock:
            self._closing.set()
            for q in self._sse_clients:
                while True:
                    try:
                        q.put_nowait(_SSE_SHUTDOWN)
                        break
                    except queue.Full:
                        # The consumer only removes items, so this empties a slot.
                        with contextlib.suppress(queue.Empty):
                            q.get_nowait()

    def _handle_stream(self):
        """Return a streaming response that pushes server-status events."""
        if self._closing.is_set():
            return Response(mimetype="text/event-stream")

        q: queue.Queue = queue.Queue(maxsize=32)
        with self._lock:
            # Capture the initial snapshot before the queue can receive events,
            # all under the same lock as refresh/broadcast.
            snapshot = self._refresh_snapshot()
            with self._sse_lock:
                if self._closing.is_set():
                    return Response(mimetype="text/event-stream")
                self._sse_clients.append(q)
            initial_payload = self._payload(snapshot)

        def generate():
            try:
                yield self._sse_message(initial_payload)

                while True:
                    try:
                        msg = q.get(timeout=30)
                    except queue.Empty:
                        # Send a keepalive comment so the connection isn't dropped
                        yield ": keepalive\n\n"
                        continue
                    if msg is _SSE_SHUTDOWN:
                        return
                    yield msg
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
                username == self._settings.web.username
                and password == self._settings.web.password
            ):
                user = User(username)
                login_user(
                    user,
                    remember=remember,
                    duration=timedelta(days=7 if remember else 0),
                )
                self.login_tracker.record_successful_login(ip_address)

                next_page = request.args.get("redirect", "/")
                try:
                    parsed = urlsplit(next_page)
                except ValueError:
                    parsed = None
                if (
                    parsed is None
                    or parsed.scheme
                    or parsed.netloc
                    or not next_page.startswith("/")
                    or next_page.startswith("//")
                    or "\\" in next_page
                ):
                    next_page = "/"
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
        return f"{lan_ip}:{self._settings.palserver.port}"

    def _json_state(self, **extra):
        """Build a JSON response dict from one consistent committed snapshot."""
        return jsonify(
            data=self._refresh_snapshot(),
            autoStop={"stopDelay": round(self._settings.autoStop.stopDelay)},
            **extra,
        )

    def _handle_index(self):
        """Handle the main page route."""
        snapshot = self._refresh_snapshot()
        current_server_info = dict(snapshot)
        if self._settings.web.showServerIP:
            current_server_info["IPAddress"] = self._get_server_ip()
        else:
            current_server_info["IPAddress"] = "Unknown"

        web = self._settings.web
        return render_template(
            "index.html",
            web=web,
            autoStop=self._settings.autoStop,
            serverUpdate=self._settings.serverUpdate,
            updateCheck=self._settings.updateCheck,
            # Reconciliation is not control: turning the start/stop buttons off
            # must not take away a dashboard's only path to a converged banlist.
            canSyncBans=bool(self.palworld_controller.can_sync_bans),
            data=current_server_info,
            current_user=current_user,
        )

    def _handle_action(self):
        """Handle server action requests."""
        action = request.form.get("action")
        logging.info(
            f"Server action '{action}' by {current_user.username} from {request.remote_addr}"
        )
        if (
            action in {"startServer", "stopServer"}
            and not self._settings.web.controlServer
        ):
            return self._json_state(
                success=False, message="Server controls are disabled."
            )
        if action == "startServer":
            return self._handle_start()
        elif action == "stopServer":
            self.palworld_controller.stop_server()
        elif action == "syncBans":
            return self._handle_sync_bans()
        elif action == "updateServer":
            return self._handle_update_server()
        return self._json_state()

    def _handle_start(self):
        """Start the server, showing a refusal whose reason the operator can use.

        The controller asks the supervisor, which owns the decision. A refusal
        that carries a reason — a build update is writing the server's files —
        is reported on the same feedback line every other action uses; an
        accepted start, or one refused for any other reason, answers exactly as
        it did before, with no message.
        """
        result = self.palworld_controller.start_server()
        reason = getattr(result, "reason", None)
        if not reason:
            return self._json_state()
        return self._json_state(
            success=False,
            message=f"The server cannot start while {reason}.",
        )

    def _handle_update_server(self):
        """Handle a request to run (or queue) the PalServer build update."""
        result = self.palworld_controller.queue_server_update()
        success = bool(result.ok)
        return self._json_state(
            success=success,
            message=self._update_message(result, success),
        )

    @staticmethod
    def _update_message(result, success) -> str:
        """Present an update request as one line of dashboard feedback."""
        if not success:
            reason = getattr(result, "reason", None)
            if not reason:
                reason = "the update could not be started"
            return f"The server update was not started: {reason}."
        if result.queued:
            return (
                "Update queued: it runs when the server next stops, without "
                "starting it again."
            )
        return "Update started."

    def _handle_sync_bans(self):
        """Apply the server's reported bans through its REST API."""
        report = self.palworld_controller.sync_bans()
        success = bool(report.ok)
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
            return "PalServer already has the reported bans."

        message = f"Updated PalServer bans: {len(added)} added, {len(removed)} removed."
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
        banned_players = snapshot["banned_players"]
        if banned_players is None:
            return jsonify(
                success=False,
                banned_players=None,
                message="The PalServer ban list is unavailable.",
            )
        return jsonify(success=True, banned_players=list(banned_players))

    def start(self, on_exit=None):
        """Serve the dashboard on a worker thread, and return once it is listening.

        The app's lifetime is a wait for a stop, and the close sequence has to run
        on the thread that owns it, so the request loop lives on its own thread.
        Flask's own `app.run()` would park the caller inside the server instead,
        leaving no thread to unwind when a stop signal sets the event.

        Args:
            on_exit: Called once the request loop returns, on its thread, so a
                caller can be woken instead of polling `is_serving()`.
        """
        port = self._settings.web.port
        logging.info(f"Web server start - listening on 0.0.0.0:{port}")
        http_server = make_server("0.0.0.0", port, self.app, threaded=True)
        self._http_server = http_server

        def serve():
            try:
                http_server.serve_forever()
            finally:
                if on_exit is not None:
                    on_exit()

        self._http_thread = threading.Thread(
            target=serve,
            name="dashboard",
            daemon=True,
        )
        self._http_thread.start()

    def is_serving(self) -> bool:
        """Whether the request loop is still running."""
        return self._http_thread is not None and self._http_thread.is_alive()
