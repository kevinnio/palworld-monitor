"""The lifecycle fakes shared by the supervisor, runtime, facade and shutdown tests.

Each fake mirrors one production contract, so no suite answers the same question
its own way:

* ``FakeProcessManager`` mirrors ``src/process_manager.py``. A launch that yields
  no process returns ``None`` and leaves the tracked identity, the live PIDs and
  the last scan result exactly as they were: a failed launch spawns nothing, so
  it owns nothing. ``terminate_process`` keeps the production answer — ``True``
  once the tracked process is gone, ``False`` when it is still alive, ``None``
  while a shutdown is pending — and ``False`` for an identity it does not track.
* ``FakeClient`` mirrors the REST contract in ``src/api_clients.py``:
  ``get_player_names`` answers ``None`` when the API is unreachable, which a
  caller must never read as an empty roster.
* ``CONTROLLER_THREAD_NAMES`` is the set of threads ``LifecycleRuntime`` names.
  ``test_lifecycle_runtime.py`` asserts the threads it starts are exactly this
  set, so a thread renamed in ``src/lifecycle/runtime.py`` fails that test.

Blocking gates are opt-in: every gate knob defaults to ``None``, so a test that
sets none sees plain state changes with no thread coordination. A gate that is
set is consumed by one call and signals ``<name>_entered`` before it waits.
"""

import threading

from src.lifecycle.messages import ProcessSnapshot


class FakeClock:
    """A monotonic clock the test advances by hand."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeProcessManager:
    """A passive process backend: state the test sets, and gates it can block on."""

    def __init__(self):
        self.identity = None
        self.alive = set()
        self.found = None
        # What a launch reports; ``None`` means the launch found no process.
        self.launch_identity = None
        self.launch_block = None
        self.terminate_block = None
        self.terminate_entered = threading.Event()
        # ``True`` performs the stop; any other value is returned as the answer.
        self.terminate_result = True
        # False answers a confirmed stop without mutating state: the process is
        # gone on its own and the test observes that exit.
        self.terminate_mutates = True
        self.launch_calls = []
        self.terminate_calls = []
        self.closed = False
        self.observe_gate = None
        self.observe_entered = threading.Event()
        self.gated_snapshot = None

    @property
    def tracked_identity(self):
        return self.identity

    def set_known_identity(self, identity, *, persist=True):
        self.identity = identity

    def clear_identity(self, expected, *, persist=True):
        if self.identity is None or expected is None:
            return False
        if not self.identity.matches(expected):
            return False
        self.identity = None
        return True

    def persist_identity(self, identity):
        pass

    def identity_is_running(self, identity):
        return identity is not None and identity.pid in self.alive

    def find_process_identity(self, name):
        return self.found

    def observe(self):
        if self.observe_gate is not None:
            gate = self.observe_gate
            self.observe_gate = None
            self.observe_entered.set()
            gate.wait(5)
            return self.gated_snapshot
        return ProcessSnapshot(
            tracked=self.identity,
            tracked_running=self.identity_is_running(self.identity),
            found=self.found,
        )

    def launch_process(self, exe_path, exe_args):
        """Record the attempt; only a launch with a process tracks anything."""
        self.launch_calls.append((exe_path, exe_args))
        if self.launch_block is not None:
            self.launch_block.wait(5)
        if self.launch_identity is None:
            return None
        self.identity = self.launch_identity
        self.alive.add(self.identity.pid)
        self.found = self.identity
        return self.identity

    def terminate_process(self, expected):
        self.terminate_calls.append(expected)
        if self.terminate_block is not None:
            self.terminate_entered.set()
            self.terminate_block.wait(5)
        if self.terminate_result is not True:
            return self.terminate_result
        if self.terminate_mutates:
            if self.identity is None or not self.identity.matches(expected):
                return False
            self.alive.discard(self.identity.pid)
            self.clear_identity(self.identity)
            self.found = None
        return True

    def close(self):
        self.closed = True


class FakeClient:
    """A REST client whose roster is a list the test fills, and whose I/O can block."""

    def __init__(self):
        self.players = []
        self.available = True
        self.block = None
        self.entered = threading.Event()
        self.calls = 0
        # Mirrors the REST client's save call: what the update's pre-stop
        # save answers, and a record that it was asked at all.
        self.save_confirmed = True
        self.save_calls = 0

    def get_player_names(self, *, expect_unavailable=False):
        """Answer the roster, or ``None`` when the API did not.

        ``expect_unavailable`` mirrors the production client: a caller that
        knows the server cannot answer yet says so, so a failed call is never
        mistaken for a fault.
        """
        self.calls += 1
        self.entered.set()
        players = [list(player) for player in self.players]
        if self.block is not None:
            self.block.wait(5)
        if not self.available:
            return None
        return players

    def kick_player(self, player):
        return True

    def ban_player(self, player):
        return True

    def unban_player(self, player):
        return True

    def save_server(self):
        self.save_calls += 1
        return self.save_confirmed


# The threads LifecycleRuntime starts on every host; ``palworld-aux`` is one
# optional thread for all slow background work (telemetry, update checks) and
# is not part of this set.
CONTROLLER_THREAD_NAMES = {
    "palworld-lifecycle",
    "palworld-detection",
    "palworld-poll",
    "palworld-process",
}
