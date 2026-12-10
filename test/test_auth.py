"""
Tests for the auth module.
"""

from src.auth import LoginAttemptTracker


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
