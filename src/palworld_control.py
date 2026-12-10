"""Public application facade for Palworld lifecycle control."""

import logging
from dataclasses import dataclass

from src.banlist_manager import BanlistManager
from src.events import EventBus
from src.lifecycle.messages import (
    ServerUpdateCheck,
    ServerUpdateCommand,
    StartCommand,
    StopCommand,
)
from src.lifecycle.runtime import LifecycleRuntime
from src.lifecycle.supervisor import Supervisor
from src.player_manager import PlayerManager
from src.server_update import ServerUpdateRequestResult


@dataclass(frozen=True)
class StartRequestResult:
    """What the dashboard learns from asking to start the server.

    ``reason`` is set only when the refusal has something the operator can be
    told — currently a build update writing the server's files. Any other
    refusal (already running, a cooldown) leaves it unset, so the dashboard
    shows the message for the update case alone.
    """

    ok: bool
    reason: str | None = None

    def __bool__(self) -> bool:
        return self.ok


class PalWorldController:
    def __init__(
        self,
        client,
        process_manager,
        player_manager: PlayerManager,
        banlist_manager: BanlistManager,
        bus: EventBus,
        settings,
        clock=None,
        *,
        telemetry_enabled=False,
    ):
        self._settings = settings
        self.client = client
        self.process_manager = process_manager
        self.player_manager = player_manager
        self.banlist_manager = banlist_manager
        self.bus = bus
        self._update_monitor = None
        self._supervisor = Supervisor(
            process_manager=process_manager,
            player_manager=player_manager,
            banlist_manager=banlist_manager,
            bus=bus,
            settings=settings,
            clock=clock,
            telemetry_enabled=telemetry_enabled,
        )
        self._runtime = LifecycleRuntime(
            supervisor=self._supervisor,
            client=client,
            process_manager=process_manager,
            settings=settings,
            telemetry_enabled=telemetry_enabled,
            player_manager=player_manager,
        )

    def start(self, inline_lifecycle=False):
        """Start the supervisor workers. Idempotent.

        With *inline_lifecycle* the caller runs the supervisor loop through
        :meth:`run_lifecycle_until`; otherwise it runs on its own thread.
        """
        self._runtime.start(inline_lifecycle=inline_lifecycle)

    def run_lifecycle_until(self, stop_event, poll_callback=None):
        """Run the lifecycle loop on the calling thread when started inline."""
        return self._runtime.run_lifecycle_until(stop_event, poll_callback)

    def set_monitor_update_check(self, callback, interval_seconds=None):
        """Run the release check at startup, then every *interval_seconds*."""
        self._runtime.set_monitor_update_check(callback, interval_seconds)

    def set_auto_start_manager(self, manager):
        """Fold the auto-start listener into the detection worker."""
        self._runtime.set_auto_start_manager(manager)

    def set_housekeeping(self, callback, interval_seconds):
        """Run periodic housekeeping on the lifecycle aux worker."""
        self._runtime.set_housekeeping(callback, interval_seconds)

    def close(self):
        """Stop the workers and release process resources. Idempotent."""
        if self._update_monitor is not None:
            self._update_monitor.stop()
        self._runtime.close()

    def start_server(self) -> StartRequestResult:
        logging.info("Palworld server start command received")
        command = StartCommand()
        self._runtime.submit_command(command)
        return StartRequestResult(ok=bool(command.result), reason=command.reason)

    def stop_server(self):
        logging.info("Palworld server stop command received")
        return self._runtime.submit_command(StopCommand())

    def set_server_update_monitor(self, monitor):
        """Wire the build-check poller: its results and its post-apply recheck."""
        self._update_monitor = monitor
        self._runtime.set_server_update_monitor(monitor)
        self._supervisor.set_update_applied_listener(monitor.request_check)

    def report_server_update_status(self, status):
        """Hand one finished build check to the lifecycle thread.

        The check runs on the lifecycle aux worker, but only the lifecycle
        thread writes supervisor state and publishes it, so the result is
        submitted like any other observation rather than applied here.
        """
        self._runtime.submit_observation(
            ServerUpdateCheck(
                installed_build=status.installed_build,
                latest_build=status.latest_build,
                check_failed=status.check_failed,
                verdict=status.verdict,
                download_bytes=status.download_bytes,
            )
        )

    def queue_server_update(self) -> ServerUpdateRequestResult:
        """Ask for the build update: now when stopped, queued otherwise."""
        logging.info("Palworld server update command received")
        command = ServerUpdateCommand()
        submitted = self._runtime.submit_command(command)
        if not submitted and not command.done.is_set():
            return ServerUpdateRequestResult(
                ok=False, reason="the controller is not running"
            )
        return ServerUpdateRequestResult(
            ok=command.ok, queued=command.queued, reason=command.reason
        )

    @property
    def generation(self) -> int:
        return self._supervisor.generation

    @property
    def state(self) -> str:
        return self._supervisor.state

    def get_snapshot(self) -> dict:
        return self._supervisor.get_snapshot()

    def get_banned_players(self):
        return self.banlist_manager.get_banned_players()

    def kick_player(self, steam_id):
        try:
            return self.client.kick_player({"steam_id": steam_id})
        except Exception as e:
            logging.error(f"Error kicking {steam_id}: {e}")
            return False

    def ban_player(self, steam_id):
        return self.banlist_manager.ban(steam_id)

    def unban_player(self, steam_id):
        return self.banlist_manager.unban(steam_id)

    @property
    def can_sync_bans(self) -> bool:
        """Whether the configured server client can report its ban list."""
        return self.banlist_manager.can_sync_bans

    def sync_bans(self):
        """Converge the server's banlist with the ban list the server reports."""
        return self.banlist_manager.sync_with_server()
