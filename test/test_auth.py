"""
Tests for the auth module.
"""

from src.auth import User, LoginAttemptTracker, RateLimiter


class TestUser:
    """Test suite for User class."""

    def test_user_initialization(self):
        """Test User initialization."""
        user = User("testuser")
        assert user.id == "testuser"
        assert user.username == "testuser"

    def test_get_id(self):
        """Test get_id method."""
        user = User("testuser")
        assert user.get_id() == "testuser"

    def test_user_mixin_compatibility(self):
        """Test that User is compatible with Flask-Login UserMixin."""
        user = User("testuser")
        # UserMixin provides is_authenticated, is_active, is_anonymous
        # Test that these properties work correctly (not just exist)
        assert user.is_authenticated is True
        assert user.is_active is True
        assert user.is_anonymous is False


class TestLoginAttemptTracker:
    """Test suite for LoginAttemptTracker class."""

    def test_initialization(self):
        """Test LoginAttemptTracker initialization."""
        tracker = LoginAttemptTracker(max_attempts=5, lockout_duration=300)
        assert tracker.max_attempts == 5
        assert tracker.lockout_duration == 300
        assert tracker.get_remaining_attempts("192.168.1.1") == 5
        assert tracker.is_locked_out("192.168.1.1") is False

    def test_is_locked_out_false_initially(self):
        """Test that IP is not locked out initially."""
        tracker = LoginAttemptTracker()
        assert tracker.is_locked_out("192.168.1.1") is False

    def test_record_failed_attempt(self):
        """Test recording a failed login attempt."""
        tracker = LoginAttemptTracker(max_attempts=3)
        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.get_remaining_attempts("192.168.1.1") == 2
        assert tracker.is_locked_out("192.168.1.1") is False

    def test_multiple_failed_attempts(self):
        """Test recording multiple failed attempts."""
        tracker = LoginAttemptTracker(max_attempts=3)

        tracker.record_failed_attempt("192.168.1.1")
        tracker.record_failed_attempt("192.168.1.1")
        tracker.record_failed_attempt("192.168.1.1")

        assert tracker.get_remaining_attempts("192.168.1.1") == 0
        assert tracker.is_locked_out("192.168.1.1") is True

    def test_lockout_after_max_attempts(self):
        """Test that IP gets locked out after max attempts."""
        tracker = LoginAttemptTracker(max_attempts=3, lockout_duration=300)

        tracker.record_failed_attempt("192.168.1.1")
        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.is_locked_out("192.168.1.1") is False

        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.is_locked_out("192.168.1.1") is True

    def test_record_successful_login_clears_attempts(self):
        """Test that successful login clears failed attempts."""
        tracker = LoginAttemptTracker(max_attempts=3)

        tracker.record_failed_attempt("192.168.1.1")
        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.get_remaining_attempts("192.168.1.1") == 1

        tracker.record_successful_login("192.168.1.1")
        assert tracker.get_remaining_attempts("192.168.1.1") == 3
        assert tracker.is_locked_out("192.168.1.1") is False

    def test_record_successful_login_clears_lockout(self):
        """Test that successful login clears lockout."""
        tracker = LoginAttemptTracker(max_attempts=2, lockout_duration=300)

        tracker.record_failed_attempt("192.168.1.1")
        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.is_locked_out("192.168.1.1") is True

        tracker.record_successful_login("192.168.1.1")
        assert tracker.is_locked_out("192.168.1.1") is False

    def test_get_remaining_attempts(self):
        """Test getting remaining attempts."""
        tracker = LoginAttemptTracker(max_attempts=5)

        assert tracker.get_remaining_attempts("192.168.1.1") == 5

        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.get_remaining_attempts("192.168.1.1") == 4

        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.get_remaining_attempts("192.168.1.1") == 3

    def test_get_remaining_attempts_when_locked_out(self):
        """Test that remaining attempts is 0 when locked out."""
        tracker = LoginAttemptTracker(max_attempts=2)

        tracker.record_failed_attempt("192.168.1.1")
        tracker.record_failed_attempt("192.168.1.1")

        assert tracker.get_remaining_attempts("192.168.1.1") == 0

    def test_get_lockout_time_remaining(self):
        """Test getting lockout time remaining."""
        tracker = LoginAttemptTracker(max_attempts=2, lockout_duration=300)

        tracker.record_failed_attempt("192.168.1.1")
        tracker.record_failed_attempt("192.168.1.1")

        remaining = tracker.get_lockout_time_remaining("192.168.1.1")
        assert remaining is not None
        assert 0 < remaining <= 300

    def test_get_lockout_time_remaining_when_not_locked(self):
        """Test that lockout time remaining is None when not locked."""
        tracker = LoginAttemptTracker()
        assert tracker.get_lockout_time_remaining("192.168.1.1") is None

    def test_lockout_expires(self):
        """Test that lockout expires after duration."""
        tracker = LoginAttemptTracker(max_attempts=2, lockout_duration=1)

        tracker.record_failed_attempt("192.168.1.1")
        tracker.record_failed_attempt("192.168.1.1")
        assert tracker.is_locked_out("192.168.1.1") is True

        # Wait for lockout to expire
        import time

        time.sleep(1.1)

        assert tracker.is_locked_out("192.168.1.1") is False

    def test_old_attempts_are_cleaned_up(self):
        """Test that old attempts are cleaned up."""
        tracker = LoginAttemptTracker(max_attempts=5, lockout_duration=1)

        # Record an attempt
        tracker.record_failed_attempt("192.168.1.1")

        # Wait for it to expire
        import time

        time.sleep(1.1)

        # Record another attempt - should clean up the old one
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
