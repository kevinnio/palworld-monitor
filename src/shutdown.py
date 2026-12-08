"""Clean shutdown when the OS asks the process to stop.

Every worker the app starts is a daemon, and `main()` parks in the dashboard (or
in a plain wait when the dashboard is off). Without a stop-signal handler,
`SIGTERM` (`systemctl stop`) terminates the process immediately without letting
in-flight lifecycle work finish or flushing queued roster writes to disk.

The handler only records the signal and raises `SystemExit(0)` — doing no I/O,
logging, or locking inside the signal frame — so the parked `main()` (including
the HTTP server) unwinds first and runs the app's single close sequence in its
`finally` block. Stopping the monitor releases only the monitor's own resources;
a running PalServer is left alone.
"""

import logging
import signal

# POSIX delivers SIGTERM (`systemctl stop`) and SIGINT (Ctrl+C). Windows has no
# SIGTERM to deliver: there the console break is SIGBREAK, and Ctrl+C is SIGINT
# as well. Names are looked up per platform, so one call covers both hosts.
STOP_SIGNAL_NAMES = ("SIGTERM", "SIGINT", "SIGBREAK")


def install_signal_handlers(shutdown):
    """Unwind on the first stop signal, and return *shutdown* as a guarded callable.

    The signal handler itself only records the signal name and raises
    `SystemExit(0)` so callers unwind (closing the HTTP listener first) and run
    the returned callable from their `finally` block in normal execution
    context — never inside a signal frame, never twice. Any signal arriving once
    shutdown has begun is ignored and logged after cleanup.

    Signals the platform does not define are skipped, as is a signal the host
    will not let us take; the app then behaves as it did before this handler.
    """
    running = False
    received_signal = None
    ignored_signals = []

    def run_shutdown() -> bool:
        """Run *shutdown* at most once; report whether this call ran it."""
        nonlocal running
        if running:
            return False
        running = True
        if received_signal is not None:
            logging.info(f"{received_signal} received; stopping Palworld Monitor")
        try:
            shutdown()
        finally:
            while ignored_signals:
                ignored = ignored_signals.pop(0)
                logging.info(f"{ignored} ignored: Palworld Monitor is already stopping")
        return True

    def handle(signum, _frame):
        nonlocal received_signal
        name = signal.Signals(signum).name
        if running or received_signal is not None:
            ignored_signals.append(name)
            return
        received_signal = name
        raise SystemExit(0)

    for name in STOP_SIGNAL_NAMES:
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            signal.signal(signum, handle)
        except (OSError, ValueError, RuntimeError) as exc:
            # A hosted interpreter that owns its signals keeps them.
            logging.debug(f"Not handling {name}: {exc}")

    return run_shutdown
