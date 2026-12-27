# Copyright (c) 2024 Nomomo
# Copyright (c) 2026 Kevin Perez - Modified work

"""Authentication for the web admin interface."""

import logging
import math
import threading
import time
from collections import deque

from flask_login import UserMixin


class User(UserMixin):
    """Minimal user for Flask-Login."""

    def __init__(self, username):
        self.id = username
        self.username = username


class RateLimiter:
    """Sliding-window request counter per key, with no threads of its own.

    Expiry is lazy: a key's window is pruned when it is next read, and stale
    keys are swept when the table grows, so memory stays bounded without a
    timer thread (Flask-Limiter's memory storage started one per request).
    """

    # Sweep the whole table once it holds more keys than this.
    SWEEP_THRESHOLD = 1024

    def __init__(self, max_requests=100, window_seconds=60, enabled=True, clock=None):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.enabled = enabled
        self._clock = clock or time.monotonic
        self._hits = {}  # key -> deque of request timestamps, oldest first
        self._lock = threading.Lock()

    def allow(self, key) -> bool:
        """Count one request for *key* and say whether it may proceed."""
        if not self.enabled:
            return True
        now = self._clock()
        with self._lock:
            hits = self._live_hits(key, now)
            if hits is not None and len(hits) >= self.max_requests:
                return False
            if hits is None:
                hits = self._hits[key] = deque()
            hits.append(now)
            if len(self._hits) > self.SWEEP_THRESHOLD:
                self._sweep(now)
            return True

    def retry_after(self, key) -> int:
        """Whole seconds until *key*'s next request may pass; 0 when it may now."""
        now = self._clock()
        with self._lock:
            hits = self._live_hits(key, now)
            if hits is None or len(hits) < self.max_requests:
                return 0
            return max(0, math.ceil(hits[0] + self.window_seconds - now))

    def _live_hits(self, key, now):
        """Return *key*'s timestamps inside the window, dropping it once empty."""
        hits = self._hits.get(key)
        if hits is None:
            return None
        cutoff = now - self.window_seconds
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if not hits:
            del self._hits[key]
            return None
        return hits

    def _sweep(self, now):
        cutoff = now - self.window_seconds
        for key in [k for k, hits in self._hits.items() if hits[-1] <= cutoff]:
            del self._hits[key]


class LoginAttemptTracker:
    """Track failed login attempts per IP with lockout."""

    def __init__(self, max_attempts=5, lockout_duration=300):
        self.max_attempts = max_attempts
        self.lockout_duration = lockout_duration
        self._failures = {}  # ip -> (count, first_failure_time)
        self._lock = threading.RLock()

    def is_locked_out(self, ip):
        with self._lock:
            entry = self._failures.get(ip)
            if entry is None:
                return False
            count, first = entry
            if time.time() - first > self.lockout_duration:
                del self._failures[ip]
                return False
            return count >= self.max_attempts

    def record_failed_attempt(self, ip):
        with self._lock:
            now = time.time()
            entry = self._failures.get(ip)
            if entry is None or now - entry[1] > self.lockout_duration:
                self._failures[ip] = (1, now)
            else:
                self._failures[ip] = (entry[0] + 1, entry[1])

            count, _first = self._failures[ip]
            locked = count >= self.max_attempts
        if locked:
            logging.warning(
                f"IP {ip} locked out after {self.max_attempts} failed login attempts"
            )

    def record_successful_login(self, ip):
        with self._lock:
            self._failures.pop(ip, None)

    def get_remaining_attempts(self, ip):
        with self._lock:
            if self.is_locked_out(ip):
                return 0
            entry = self._failures.get(ip)
            if entry is None:
                return self.max_attempts
            return max(0, self.max_attempts - entry[0])

    def get_lockout_time_remaining(self, ip):
        with self._lock:
            entry = self._failures.get(ip)
            if entry is None:
                return None
            count, first = entry
            if count < self.max_attempts:
                return None
            remaining = self.lockout_duration - (time.time() - first)
            return int(remaining) if remaining > 0 else 0
