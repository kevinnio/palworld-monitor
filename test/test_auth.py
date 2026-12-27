"""
Tests for the auth module.
"""

import threading

from src.auth import LoginAttemptTracker, RateLimiter


class TestLoginAttemptTracker:
    """Test suite for LoginAttemptTracker class."""

    def test_initialization(self):
        """Test LoginAttemptTracker initialization."""
        tracker = LoginAttemptTracker(max_attempts=5, lockout_duration=300)
        assert tracker.max_attempts == 5
        assert tracker.lockout_duration == 300
        assert tracker.get_remaining_attempts("192.168.1.1") == 5
        assert tracker.is_locked_out("192.168.1.1") is False

    def test_failed_attempt_progression_to_lockout(self):
        """Failed attempts decrement remaining allowance and lock out at max_attempts."""
        tracker = LoginAttemptTracker(max_attempts=3, lockout_duration=300)

        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.get_remaining_attempts("192.168.1.1") == 2
        assert tracker.is_locked_out("192.168.1.1") is False

        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.get_remaining_attempts("192.168.1.1") == 1
        assert tracker.is_locked_out("192.168.1.1") is False

        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.get_remaining_attempts("192.168.1.1") == 0
        assert tracker.is_locked_out("192.168.1.1") is True

    def test_concurrent_failures_are_not_lost(self):
        tracker = LoginAttemptTracker(max_attempts=100, lockout_duration=300)
        barrier = threading.Barrier(20)

        def fail_five_times():
            barrier.wait()
            for _ in range(5):
                tracker.record_failed_attempt("192.168.1.1")

        threads = [threading.Thread(target=fail_five_times) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            assert not thread.is_alive()

        assert tracker._failures["192.168.1.1"][0] == 100
        assert tracker.is_locked_out("192.168.1.1") is True

    def test_record_successful_login_clears_attempts_and_lockout(self):
        """Successful login clears both partial failures and an active lockout."""
        tracker = LoginAttemptTracker(max_attempts=2, lockout_duration=300)

        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.get_remaining_attempts("192.168.1.1") == 1
        tracker.record_successful_login("192.168.1.1")
        assert tracker.get_remaining_attempts("192.168.1.1") == 2
        assert tracker.is_locked_out("192.168.1.1") is False

        tracker.record_failed_attempt("192.168.1.1")
        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.is_locked_out("192.168.1.1") is True
        tracker.record_successful_login("192.168.1.1")
        assert tracker.is_locked_out("192.168.1.1") is False
        assert tracker.get_remaining_attempts("192.168.1.1") == 2

    def test_get_lockout_time_remaining(self):
        """Lockout time remaining is None until locked, then bounded by lockout_duration."""
        tracker = LoginAttemptTracker(max_attempts=2, lockout_duration=300)
        assert tracker.get_lockout_time_remaining("192.168.1.1") is None

        tracker.record_failed_attempt("192.168.1.1")
        tracker.record_failed_attempt("192.168.1.1")

        remaining = tracker.get_lockout_time_remaining("192.168.1.1")
        assert remaining is not None
        assert 0 < remaining <= 300

    def test_lockout_expires(self, monkeypatch):
        """Test that lockout expires after duration."""
        now = [1000.0]
        monkeypatch.setattr("src.auth.time.time", lambda: now[0])
        tracker = LoginAttemptTracker(max_attempts=2, lockout_duration=60)

        tracker.record_failed_attempt("192.168.1.1")
        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.is_locked_out("192.168.1.1") is True

        now[0] += 61.0
        assert tracker.is_locked_out("192.168.1.1") is False

    def test_old_attempts_are_cleaned_up(self, monkeypatch):
        """Test that old attempts are cleaned up."""
        now = [1000.0]
        monkeypatch.setattr("src.auth.time.time", lambda: now[0])
        tracker = LoginAttemptTracker(max_attempts=5, lockout_duration=60)

        tracker.record_failed_attempt("192.168.1.1")
        now[0] += 61.0
        tracker.record_failed_attempt("192.168.1.1")

        # Only the new attempt counts, not the expired one.
        assert tracker.get_remaining_attempts("192.168.1.1") == 4


class TestRateLimiter:
    """Sliding-window limiter with a fake clock and no threads."""

    @staticmethod
    def make_limiter(max_requests=2, window_seconds=60, enabled=True):
        now = [0.0]
        limiter = RateLimiter(
            max_requests=max_requests,
            window_seconds=window_seconds,
            enabled=enabled,
            clock=lambda: now[0],
        )
        return limiter, now

    def test_allows_up_to_the_limit_then_refuses(self):
        limiter, _now = self.make_limiter(max_requests=2)

        assert limiter.allow("1.2.3.4") is True
        assert limiter.allow("1.2.3.4") is True
        assert limiter.allow("1.2.3.4") is False

    def test_keys_are_counted_separately(self):
        limiter, _now = self.make_limiter(max_requests=1)

        assert limiter.allow("1.2.3.4") is True
        assert limiter.allow("1.2.3.4") is False
        assert limiter.allow("5.6.7.8") is True

    def test_window_slides(self):
        limiter, now = self.make_limiter(max_requests=1, window_seconds=10)

        assert limiter.allow("1.2.3.4") is True
        assert limiter.allow("1.2.3.4") is False

        now[0] = 10.0
        assert limiter.allow("1.2.3.4") is True

    def test_refused_request_does_not_extend_the_window(self):
        limiter, now = self.make_limiter(max_requests=1, window_seconds=10)

        assert limiter.allow("1.2.3.4") is True
        now[0] = 5.0
        assert limiter.allow("1.2.3.4") is False

        now[0] = 10.0
        assert limiter.allow("1.2.3.4") is True

    def test_disabled_always_allows(self):
        limiter, _now = self.make_limiter(max_requests=1, enabled=False)

        assert [limiter.allow("1.2.3.4") for _ in range(5)] == [True] * 5

    def test_retry_after_reports_the_wait(self):
        limiter, now = self.make_limiter(max_requests=1, window_seconds=10)

        assert limiter.retry_after("1.2.3.4") == 0
        assert limiter.allow("1.2.3.4") is True
        assert limiter.retry_after("1.2.3.4") == 10

        now[0] = 4.0
        assert limiter.retry_after("1.2.3.4") == 6

        now[0] = 10.0
        assert limiter.retry_after("1.2.3.4") == 0

    def test_expired_keys_are_dropped(self):
        limiter, now = self.make_limiter(max_requests=5, window_seconds=10)

        limiter.allow("1.2.3.4")
        assert "1.2.3.4" in limiter._hits

        now[0] = 10.0
        assert limiter.retry_after("1.2.3.4") == 0
        assert limiter._hits == {}

    def test_growing_table_is_swept_of_stale_keys(self):
        limiter, now = self.make_limiter(max_requests=5, window_seconds=10)
        limiter.SWEEP_THRESHOLD = 2

        limiter.allow("old-1")
        limiter.allow("old-2")
        now[0] = 10.0
        limiter.allow("new-3")

        assert set(limiter._hits) == {"new-3"}
