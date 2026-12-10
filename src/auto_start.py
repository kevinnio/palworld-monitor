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
import socket
import threading
import time
from typing import Optional

from src.events import EventBus, Event
from src.lifecycle.messages import LifecycleState
from src.palworld_control import PalWorldController

# Known Palworld client UDP handshake prefixes (tracked in
# test/fixtures/client_probe_packets.yaml).
PLAYER_CONNECTION_PREFIXES = (b"\x09\x08\x00",)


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
        self._subscribe()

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
        """Open socket before listen. Thread-safe."""
        palworld_server_port = self._settings.palserver.port
        max_retries = 5
        retry_delay = 2

        for attempt in range(max_retries):
            try:
                new_sock = self._new_udp_socket()
                new_sock.bind(("0.0.0.0", palworld_server_port))
                # Closing a UDP socket need not wake recvfrom on every OS.
                new_sock.settimeout(0.2)

                with self._lock:
                    if self.is_aborting:
                        new_sock.close()
                        return False
                    self.sock = new_sock
                    self.is_aborting = False
                return True
            except Exception as e:
                if attempt < max_retries - 1:
                    logging.error(
                        f"Palworld port {palworld_server_port} is still in use. Cannot bind to port: {e}"
                    )
                    time.sleep(retry_delay)
                    continue
                else:
                    logging.exception("Error opening PalWorld port socket")
                    return False
        return False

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

    def wait_for_player_connection(self):
        """Wait for a player connection packet. Returns True if detected, False otherwise."""
        while not self.is_aborting:
            with self._lock:
                sock = self.sock
            if sock is None:
                return False
            try:
                data, _addr = sock.recvfrom(1024)
                if self._is_player_connection_packet(data):
                    logging.info(
                        "A player is attempting to connect. Starting Palworld Server..."
                    )
                    return True
            except socket.timeout:
                continue
            except OSError as e:
                # Closing the socket from another thread (server started
                # manually) is the normal way this listener shuts down.
                if self.is_aborting:
                    logging.debug(f"Auto-start listener closed: {e}")
                    return False
                logging.exception("Error in wait_for_player_connection")
                return False
            except Exception:
                logging.exception("Error in wait_for_player_connection")
                return False
        return False

    def _is_player_connection_packet(self, data):
        """Check if the received data is a player connection packet."""
        return data.startswith(PLAYER_CONNECTION_PREFIXES)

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

            # Release the port before launch. A rejected start has no committed
            # lifecycle transition, so this same thread must arm the listener again.
            self.close_palworld_port_socket(abort=False)
            if self.controller.start_server():
                return

    def listen_palworld_access(self, data=None):
        """Start listening for PalWorld access."""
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
        """Stop the listen thread if it's running."""
        if self.listen_thread and self.listen_thread.is_alive():
            logging.debug("Stopping auto-start listen thread...")
            self.is_aborting = True
            self.close_palworld_port_socket()

            # Don't join if we're in the same thread to avoid deadlock
            if threading.current_thread() != self.listen_thread:
                self.listen_thread.join(timeout=5)
            else:
                logging.debug("Skipping thread join to avoid deadlock")

            self.listen_thread = None
            logging.debug("Auto-start listen thread stopped.")
