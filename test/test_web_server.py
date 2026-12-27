"""Tests for the committed-snapshot web layer."""

import json
import queue
from unittest.mock import MagicMock

from src.events import Event, EventBus
from src.web_server import WebServer


def make_snapshot(**overrides):
    snapshot = {
        "revision": 0,
        "state": "STOPPED",
        "playerData": "unknown",
        "playerCount": 0,
        "players": [],
        "banned_players": [],
        "banlistAvailable": True,
    }
    snapshot.update(overrides)
    return snapshot


def make_server(settings, snapshot=None):
    bus = EventBus()
    controller = MagicMock()
    controller.get_snapshot.return_value = snapshot or make_snapshot()
    server = WebServer(controller, settings=settings, bus=bus)
    server.app.config["WTF_CSRF_ENABLED"] = False
    return server, controller, bus


def served(snapshot):
    """The controller snapshot as the dashboard serves it: with web state merged."""
    return {**snapshot, "monitorUpdate": None}


class TestWebServerCommittedSnapshots:
    def test_committed_event_refreshes_and_broadcasts_the_same_snapshot(self, settings):
        server, controller, bus = make_server(settings)
        sse_queue = queue.Queue()
        server._sse_clients.append(sse_queue)

        updated = make_snapshot(
            revision=1,
            state="RUNNING",
            playerData="ok",
            playerCount=2,
            players=[
                {
                    "name": "P1",
                    "steam_id": "111",
                    "level": "10",
                    "currently_online": True,
                },
                {
                    "name": "P2",
                    "steam_id": "222",
                    "level": "20",
                    "currently_online": True,
                },
            ],
        )
        controller.get_snapshot.return_value = updated
        controller.get_snapshot.reset_mock()

        bus.publish(Event.SERVER_STATUS, {"state": "RUNNING", "generation": 3})

        assert controller.get_snapshot.call_count == 1
        assert server.snapshot == served(updated)
        payload = json.loads(sse_queue.get_nowait().removeprefix("data: ").strip())
        assert payload["data"] == served(updated)
        assert payload["data"]["state"] == "RUNNING"
        assert payload["data"]["playerData"] == "ok"
        assert payload["autoStop"]["stopDelay"] == round(settings.autoStop.stopDelay)

    def test_close_unsubscribes_idempotently(self, settings):
        server, _, bus = make_server(settings)
        assert bus.subscriber_count() > 0

        server.close()
        assert bus.subscriber_count() == 0

        server.close()
        assert bus.subscriber_count() == 0

    def test_stale_revision_is_not_broadcast(self, settings):
        current = make_snapshot(revision=3, state="RUNNING")
        server, controller, _ = make_server(settings, current)
        sse_queue = queue.Queue()
        server._sse_clients.append(sse_queue)

        controller.get_snapshot.return_value = make_snapshot(
            revision=2, state="STOPPED"
        )
        server._on_committed({})

        assert sse_queue.empty()
        assert server.snapshot["revision"] == 3
        assert server.snapshot["state"] == "RUNNING"

    def test_equal_revision_ban_refresh_is_applied(self, settings):
        server, controller, bus = make_server(settings, make_snapshot(revision=3))
        sse_queue = queue.Queue()
        server._sse_clients.append(sse_queue)
        controller.get_snapshot.return_value = make_snapshot(
            revision=3, banned_players=["999"]
        )

        bus.publish(Event.BAN_ADDED, {"steam_id": "999"})

        assert server.snapshot["banned_players"] == ["999"]
        payload = json.loads(sse_queue.get_nowait().removeprefix("data: ").strip())
        assert payload["data"]["banned_players"] == ["999"]

    def test_initial_stream_snapshot_precedes_queued_updates(self, settings):
        server, controller, bus = make_server(
            settings, make_snapshot(revision=1, state="STOPPED")
        )
        response = server._handle_stream()

        # An event at the current revision queues an update.
        bus.publish(Event.BAN_ADDED, {"steam_id": "111"})
        # A newer committed snapshot queues a later update.
        controller.get_snapshot.return_value = make_snapshot(
            revision=2, state="RUNNING"
        )
        bus.publish(Event.SERVER_STARTED, {"pid": 42})

        revisions = []
        for _ in range(3):
            payload = json.loads(next(response.response).removeprefix("data: ").strip())
            revisions.append(payload["data"]["revision"])
        response.response.close()

        assert revisions == [1, 1, 2]


class TestServingThread:
    """The listener runs on its own thread, so the app's close can run on ours."""

    def test_start_serves_and_close_releases_the_port(self, settings):
        import socket
        import urllib.request

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        settings.web.port = port
        server, _controller, _bus = make_server(settings)

        server.start()
        try:
            assert server.is_serving() is True
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/login", timeout=5
            ) as response:
                assert response.status == 200
        finally:
            server.close()

        assert server.is_serving() is False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2):
                raise AssertionError("the port is still accepting connections")
        except OSError:
            pass

    def test_close_before_start_is_harmless(self, settings):
        server, _controller, _bus = make_server(settings)

        server.close()

        assert server.is_serving() is False
