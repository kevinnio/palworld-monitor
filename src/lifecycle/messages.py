"""Shared lifecycle message and process model types.

This module contains data only: no application logic and no imports from the
rest of the application.
"""

import threading
from dataclasses import dataclass
from typing import Optional


class LifecycleState:
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"


@dataclass(frozen=True)
class ProcessIdentity:
    """A process we own, identified by PID and (when available) creation time."""

    pid: int
    create_time: Optional[float] = None

    def matches(self, other: Optional["ProcessIdentity"]) -> bool:
        if other is None or self.pid != other.pid:
            return False
        if self.create_time is not None and other.create_time is not None:
            return abs(self.create_time - other.create_time) < 0.01
        return True


@dataclass(frozen=True)
class ProcessSnapshot:
    """One I/O observation, with ``error`` when the scan is unknown."""

    tracked: Optional[ProcessIdentity]
    tracked_running: bool
    found: Optional[ProcessIdentity]
    error: Optional[str] = None


@dataclass(frozen=True)
class ProcessObservation:
    """A process scan tagged with the generation it started under."""

    generation: int
    snapshot: ProcessSnapshot


@dataclass(frozen=True)
class LaunchRequest:
    generation: int


@dataclass(frozen=True)
class LaunchResult:
    generation: int
    identity: Optional[ProcessIdentity]


@dataclass(frozen=True)
class PollRequest:
    generation: int
    identity: ProcessIdentity
    seq: int


@dataclass(frozen=True)
class RosterSample:
    generation: int
    identity: ProcessIdentity
    seq: int
    players: Optional[list]  # None means the REST API was unavailable.


@dataclass(frozen=True)
class TelemetryRequest:
    generation: int
    identity: ProcessIdentity
    seq: int
    needs_version: bool


@dataclass(frozen=True)
class TelemetrySample:
    request: TelemetryRequest
    version: Optional[str]
    uptime_seconds: Optional[int]
    server_name: Optional[str] = None


@dataclass(frozen=True)
class RosterPersistRequest:
    """Persist ``players``: the roster as it was committed.

    The in-memory roster is authoritative at commit time; the write is a
    deferred side effect, so a slow disk never holds up the state lock.
    """

    generation: int
    players: dict


@dataclass(frozen=True)
class ProcessScanRequest:
    """One process-identity scan: the discovery a start command needs."""

    generation: int


@dataclass(frozen=True)
class ProcessScanResult:
    """The scan a start command is waiting on, tagged with its generation."""

    generation: int
    snapshot: ProcessSnapshot


@dataclass(frozen=True)
class PidFileRequest:
    """Persist an adopted identity, or remove the file when ``identity`` is None."""

    identity: Optional[ProcessIdentity]


@dataclass(frozen=True)
class ServerUpdateRequest:
    """Run the PalServer build update: steamcmd against one install dir.

    Carries the generation it was armed under, the folder ``+force_install_dir``
    points at, the steamcmd binary, and whether this attempt verifies the files
    (a retry after a failure does, a first attempt does not).
    ``known_full_total`` is the newest build's full download size from the
    build check: the runner uses it only for an install folder that has no
    appmanifest, because an update transfers just the changed chunks.
    ``expected_build`` is the newest build the check knows, so the runner can
    confirm the target manifest actually reached it.
    """

    generation: int
    install_dir: str
    steamcmd_path: str
    validate: bool
    known_full_total: Optional[int] = None
    expected_build: Optional[int] = None


@dataclass(frozen=True)
class ServerUpdateCheck:
    """One finished build check, for the lifecycle thread to commit.

    The check runs on its own timer thread; its result travels here so only
    the lifecycle thread writes the status and publishes it, in the same order
    every other committed change is announced. The fields are the check's
    plain values, so this module stays free of application types.
    """

    installed_build: Optional[int] = None
    latest_build: Optional[int] = None
    check_failed: bool = False
    verdict: str = "unknown"
    download_bytes: Optional[int] = None


@dataclass(frozen=True)
class ServerUpdateProgress:
    """One progress record, from steamcmd's output or the staged download."""

    generation: int
    phase: str
    percent: Optional[float]
    bytes_done: Optional[int]
    bytes_total: Optional[int]
    elapsed_seconds: Optional[float] = None


@dataclass(frozen=True)
class ServerUpdateResult:
    """The outcome of an update run, tagged with the generation it started under."""

    generation: int
    ok: bool
    error: Optional[str]


@dataclass(frozen=True)
class SaveRequest:
    """Save the world once before a stop an update will follow.

    Pocketpair documents no final save on shutdown, so the save has to be
    issued while the server is still up — ahead of the stop request, not
    after the commit, when REST is already gone.
    """

    generation: int


@dataclass(frozen=True)
class StopRequest:
    generation: int
    identity: ProcessIdentity


@dataclass(frozen=True)
class StopResult:
    generation: int
    identity: Optional[ProcessIdentity]
    stopped: Optional[bool]  # True=gone, False=failed, None=pending shutdown


class Command:
    def __init__(self):
        self.done = threading.Event()
        self.result = False


class StartCommand(Command):
    """Operator request to start the server.

    The supervisor fills *reason* when a refusal has something the operator can
    act on — a build update is writing the server's files — so the dashboard
    can say why without deciding whether the start may proceed.
    """

    def __init__(self):
        super().__init__()
        self.reason = None


class StopCommand(Command):
    pass


class ServerUpdateCommand(Command):
    """Operator request: run the PalServer build update, now or on the next stop.

    The supervisor fills *ok* and *queued* (and *reason* on a refusal) so the
    web layer can report what happened without deciding anything itself.
    """

    def __init__(self):
        super().__init__()
        self.ok = False
        self.queued = False
        self.reason = None
