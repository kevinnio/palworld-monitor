"""
Tests for the EventBus.
"""

from src.events import EventBus


class TestEventBus:
    """Test suite for EventBus."""

    def test_subscribe_and_publish(self):
        bus = EventBus()
        received = []
        bus.subscribe("TEST_EVENT", lambda data: received.append(data))
        bus.publish("TEST_EVENT", {"key": "value"})
        assert received == [{"key": "value"}]

    def test_multiple_subscribers(self):
        bus = EventBus()
        results = []
        bus.subscribe("MULTI_EVENT", lambda data: results.append(("a", data)))
        bus.subscribe("MULTI_EVENT", lambda data: results.append(("b", data)))
        bus.publish("MULTI_EVENT", {"data": 1})
        assert len(results) == 2
        assert ("a", {"data": 1}) in results
        assert ("b", {"data": 1}) in results

    def test_no_subscribers(self):
        bus = EventBus()

        # Publishing with no listener is a no-op, not an error or a subscriber.
        bus.publish("NONEXISTENT_EVENT", {})

        assert bus.subscriber_count() == 0

    def test_unsubscribe_stops_delivery(self):
        bus = EventBus()
        received = []

        def callback(data):
            received.append(data)

        bus.subscribe("REMOVE_TEST", callback)
        bus.publish("REMOVE_TEST", {"step": 1})
        assert received == [{"step": 1}]

        bus.unsubscribe("REMOVE_TEST", callback)
        bus.publish("REMOVE_TEST", {"step": 2})
        assert received == [{"step": 1}]
        assert bus.subscriber_count("REMOVE_TEST") == 0

    def test_unsubscribe_unknown_callback_is_a_noop(self):
        bus = EventBus()
        bus.unsubscribe("UNKNOWN", lambda data: None)
        assert bus.subscriber_count() == 0

    def test_subscriber_count(self):
        bus = EventBus()
        bus.subscribe("A", lambda data: None)
        bus.subscribe("A", lambda data: None)
        bus.subscribe("B", lambda data: None)
        assert bus.subscriber_count("A") == 2
        assert bus.subscriber_count() == 3

    def test_subscriber_error_does_not_break_others(self):
        bus = EventBus()
        results = []
        bus.subscribe(
            "ERROR_TEST", lambda data: (_ for _ in ()).throw(ValueError("boom"))
        )
        bus.subscribe("ERROR_TEST", lambda data: results.append(data))
        bus.publish("ERROR_TEST", {"data": 1})
        assert results == [{"data": 1}]
