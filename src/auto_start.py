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

"""Auto-start manager: listens for Palworld client packets and launches the server."""

import contextlib
import logging
import selectors
import socket
import threading
from typing import Optional

from src.events import EventBus, Event
from src.lifecycle.messages import LifecycleState
from src.palworld_control import PalWorldController

# Known Palworld client UDP handshake prefixes (tracked in
# test/fixtures/client_probe_packets.yaml).
PLAYER_CONNECTION_PREFIXES = (b"\x09\x08\x00",)
# How long the embedded listener waits before retrying a port it cannot bind.
BIND_RETRY_SECONDS = 2.0


class AutoStartManager:
    def __init__(
        self,
        palworld_controller: Optional[PalWorldController],
        bus: EventBus,
        settings,
    ):
        self._settings = settings
        self.controller: Optional[PalWorldController] = palworld_controller
        self.bus = bus
        self.sock = None
        self.is_aborting = False
        self.listen_thread = None
        self._lock = threading.Lock()
        self._subscribed = False
        # The newest SERVER_UPDATE revision answered; an older one is stale.
        self._last_update_revision = None
        # When attached to a LifecycleRuntime the detection worker owns the
        # socket wait: this manager only keeps the armed state and wakes it.
        self._wake_embedded = None
        self._armed = False
        self._bind_due_at = None
        # The standalone fallback's wake pair, so its selector never polls.
        self._wake_sender = None
        self._subscribe()

    def attach_runtime(self, wake):
        """Run inside the lifecycle detection worker: no listener thread.

        *wake* is called whenever the armed state changes, so the detection
        worker re-evaluates its selector registration immediately instead of
        waiting for its next observation.
        """
        self._wake_embedded = wake
        with self._lock:
            self._armed = False
            self._bind_due_at = None
        if self.sock is not None:
            # A standalone listener may still be running; the detection worker
            # takes the socket over from here.
            self.stop_listen_thread()

    def _wake(self):
        wake = self._wake_embedded
        if wake is not None:
            wake()

    def _subscribe(self):
        if self._subscribed:
            return
        self.bus.subscribe(Event.SERVER_STARTED, self.stop_listen_thread)
        self.bus.subscribe(Event.SERVER_STOPPED, self.listen_palworld_access)
        self.bus.subscribe(Event.LIFECYCLE_CHANGED, self._on_lifecycle_changed)
        self.bus.subscribe(Event.SERVER_UPDATE, self._on_server_update)
        self._subscribed = True

    def _on_lifecycle_changed(self, data):
        if data.get("state") == LifecycleState.STARTING:
            # Release the game port before the server process starts.
            self.stop_listen_thread()

    def _on_server_update(self, data):
        # The update queue holds the game port for its whole life: a
        # connecting player must not start the server mid-download. Once the
        # queue is spent and the server is down, listening arms again, and
        # auto-start brings the server back on the next connection.
        #
        # Events carry the committed revision. An older one arriving after a
        # newer one is stale, and acting on it would re-arm the port while a
        # download is still running; it is ignored.
        revision = data.get("revision")
        if revision is not None:
            if (
                self._last_update_revision is not None
                and revision < self._last_update_revision
            ):
                return
            self._last_update_revision = revision
        if data.get("queued") or data.get("running"):
            self.stop_listen_thread()
        elif (
            self.controller is not None
            and self.controller.state == LifecycleState.STOPPED
        ):
            self.listen_palworld_access()

    def close(self):
        """Stop listening and unsubscribe from committed lifecycle events."""
        self.stop_listen_thread()
        if self._subscribed:
            self.bus.unsubscribe(Event.SERVER_STARTED, self.stop_listen_thread)
            self.bus.unsubscribe(Event.SERVER_STOPPED, self.listen_palworld_access)
            self.bus.unsubscribe(Event.LIFECYCLE_CHANGED, self._on_lifecycle_changed)
            self.bus.unsubscribe(Event.SERVER_UPDATE, self._on_server_update)
            self._subscribed = False

    @staticmethod
    def _new_udp_socket():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with contextlib.suppress(OSError, AttributeError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        return sock

    def open_palworld_port_socket(self):
        """Try to bind the game port once. Thread-safe.

        A failure is returned immediately; the embedded detection worker
        retries on its own deadline, and the standalone listener stops.
        """
        palworld_server_port = self._settings.palserver.port
        try:
            new_sock = self._new_udp_socket()
            new_sock.bind(("0.0.0.0", palworld_server_port))
            new_sock.setblocking(False)
        except Exception as e:
            logging.error(
                f"Palworld port {palworld_server_port} is still in use. "
                f"Cannot bind to port: {e}"
            )
            return False

        with self._lock:
            if self.is_aborting:
                new_sock.close()
                return False
            self.sock = new_sock
            self.is_aborting = False
        return True

    def close_palworld_port_socket(self, *, abort=True):
        """Close socket. Thread-safe."""
        with self._lock:
            if abort:
                self.is_aborting = True
            sock = self.sock
            self.sock = None

        if sock is None:
            return True
        logging.debug("No longer listening on PalWorld Server port")
        try:
            sock.close()
        except Exception:
            logging.exception("Error closing PalWorld port socket")
            return False
        return True

    @staticmethod
    def _has_real_fd(sock):
        """True only when *sock* exposes a real non-negative integer fd.

        Rejects stand-in sockets such as ``MagicMock``, where ``int(mock)``
        evaluates to ``1`` and would silently register stdout on Linux epoll.
        """
        try:
            fd = sock.fileno()
        except (AttributeError, OSError, TypeError, ValueError):
            return False
        return isinstance(fd, int) and not isinstance(fd, bool) and fd >= 0

    def _open_selector(self, sock):
        """Return ``(selector, wake_read, wake_write)`` for *sock*, or None."""
        if not self._has_real_fd(sock):
            return None
        selector = selectors.DefaultSelector()
        wake_read = wake_write = None
        try:
            wake_read, wake_write = socket.socketpair()
            wake_read.setblocking(False)
            wake_write.setblocking(False)
            self._wake_sender = wake_write
            selector.register(wake_read, selectors.EVENT_READ, "wake")
            selector.register(sock, selectors.EVENT_READ, "udp")
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            self._wake_sender = None
            selector.close()
            for wake in (wake_read, wake_write):
                if wake is not None:
                    wake.close()
            return None
        return selector, wake_read, wake_write

    def wait_for_player_connection(self):
        """Wait for a player connection packet. Returns True if detected, False otherwise."""
        while not self.is_aborting:
            with self._lock:
                sock = self.sock
            if sock is None:
                return False

            setup = self._open_selector(sock)
            if setup is None:
                # A stand-in socket (tests), or one closed meanwhile.
                return self._read_player_packet(sock, retry_on_timeout=True)
            selector, wake_read, wake_write = setup
            try:
                if self.is_aborting:
                    return False
                for key, _mask in selector.select():
                    if key.data == "wake":
                        self._drain_wake(key.fileobj)
                        return False
                    try:
                        data, _addr = sock.recvfrom(1024)
                    except (BlockingIOError, socket.timeout):
                        continue
                    except OSError as e:
                        if self.is_aborting:
                            logging.debug(f"Auto-start listener closed: {e}")
                        else:
                            logging.exception("Error in wait_for_player_connection")
                        return False
                    if self._is_player_connection_packet(data):
                        logging.info(
                            "A player is attempting to connect. "
                            "Starting Palworld Server..."
                        )
                        return True
            except (OSError, TypeError, ValueError):
                # A stand-in socket (tests) the platform select cannot poll.
                return self._read_player_packet(sock, retry_on_timeout=True)
            finally:
                self._wake_sender = None
                selector.close()
                for wake in (wake_read, wake_write):
                    if wake is not None:
                        wake.close()
        return False

    def _read_player_packet(self, sock, retry_on_timeout=False):
        """Read from a socket the selector cannot register."""
        while True:
            try:
                data, _addr = sock.recvfrom(1024)
            except (BlockingIOError, socket.timeout):
                if retry_on_timeout:
                    continue
                return False
            except OSError as e:
                if self.is_aborting:
                    logging.debug(f"Auto-start listener closed: {e}")
                else:
                    logging.exception("Error in wait_for_player_connection")
                return False
            except Exception:
                logging.exception("Error in wait_for_player_connection")
                return False
            if self._is_player_connection_packet(data):
                logging.info(
                    "A player is attempting to connect. Starting Palworld Server..."
                )
                return True
            return False

    def _is_player_connection_packet(self, data):
        """Check if the received data is a player connection packet."""
        return data.startswith(PLAYER_CONNECTION_PREFIXES)

    # ------------------------------------------------------------------
    # State used by the lifecycle detection worker (embedded mode)
    # ------------------------------------------------------------------

    def is_armed(self):
        return self._armed and not self.is_aborting

    def bind_due(self, now):
        """Whether an armed listener is waiting to retry the game port."""
        with self._lock:
            return (
                self._armed
                and self.sock is None
                and self._bind_due_at is not None
                and now >= self._bind_due_at
            )

    def bind_due_at(self):
        with self._lock:
            if not self._armed or self.sock is not None:
                return None
            return self._bind_due_at

    def note_bind_failure(self, now):
        with self._lock:
            if self._armed and self.sock is None:
                self._bind_due_at = now + BIND_RETRY_SECONDS

    def handle_readable_socket(self):
        """Handle one readable game-port datagram (detection worker)."""
        with self._lock:
            sock = self.sock
        if sock is None:
            return False
        try:
            data, _addr = sock.recvfrom(1024)
        except (BlockingIOError, socket.timeout):
            return False
        except OSError as e:
            if self.is_aborting:
                logging.debug(f"Auto-start listener closed: {e}")
                return False
            logging.exception("Error in the auto-start listener")
            return False
        if not self._is_player_connection_packet(data):
            return False

        logging.info("A player is attempting to connect. Starting Palworld Server...")
        # Release the port before launch and stay disarmed unless the start is
        # rejected; a committed start stops the listener through its event.
        with self._lock:
            self._armed = False
            self._bind_due_at = None
        self.close_palworld_port_socket(abort=False)
        if self.controller is None or self.controller.start_server():
            return True
        self.listen_palworld_access()
        return False

    # ------------------------------------------------------------------
    # The standalone listener (no lifecycle runtime attached)
    # ------------------------------------------------------------------

    @staticmethod
    def _drain_wake(sock):
        while True:
            try:
                if not sock.recv(4096):
                    return
            except (BlockingIOError, OSError):
                return

    def listen_palworld_access_core(self):
        """Listen while stopped, re-arming when a start request is rejected."""
        while (
            self.controller is not None
            and self.controller.state == LifecycleState.STOPPED
            and not self.is_aborting
        ):
            if not self.open_palworld_port_socket():
                return

            if not self.wait_for_player_connection():
                self.close_palworld_port_socket()
                return

            # Release the port before launch. A rejected start has no
            # committed lifecycle transition, so arm the listener again.
            self.close_palworld_port_socket(abort=False)
            if self.controller.start_server():
                return

    def listen_palworld_access(self, data=None):
        """Start listening for PalWorld access."""
        if self._wake_embedded is not None:
            # The detection worker owns the wait: only mark the listener armed.
            with self._lock:
                self.is_aborting = False
                self._armed = True
                self._bind_due_at = 0.0
            self._wake()
            return

        # Stop any existing listen thread
        self.stop_listen_thread()

        # Stopping the previous listener marks it as aborting. Clear the flag
        # for a new committed STOPPED cycle; the core loop preserves it when
        # merely releasing the port for a launch attempt.
        with self._lock:
            self.is_aborting = False

        # Start new listen thread
        self.listen_thread = threading.Thread(target=self.listen_palworld_access_core)
        self.listen_thread.daemon = (
            True  # Make thread daemon so it exits when main process exits
        )
        self.listen_thread.start()

    def stop_listen_thread(self, data=None):
        """Stop listening, whether the runtime owns the wait or a thread does."""
        if self._wake_embedded is not None:
            with self._lock:
                self.is_aborting = True
                self._armed = False
                self._bind_due_at = None
                sock = self.sock
                self.sock = None
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.close()
            self._wake()
            return

        if self.listen_thread and self.listen_thread.is_alive():
            logging.debug("Stopping auto-start listen thread...")
            self.is_aborting = True
            sender = self._wake_sender
            if sender is not None:
                with contextlib.suppress(OSError):
                    sender.send(b"\0")

            # Don't join if we're in the same thread to avoid deadlock
            if threading.current_thread() != self.listen_thread:
                self.listen_thread.join(timeout=5)
            else:
                logging.debug("Skipping thread join to avoid deadlock")

            logging.debug("Auto-start listen thread stopped.")
        self.close_palworld_port_socket()
        self.listen_thread = None
