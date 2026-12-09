"""Clean shutdown when the OS asks the process to stop.

Every worker the app starts is a daemon, and `run_app()` parks for the app's
lifetime: the dashboard serves on a worker thread while the main thread waits on
an event. A stop signal therefore cannot end the app by raising from the signal
frame. On Windows the console runs the handler on its own thread, so a raised
`SystemExit` ends that thread and leaves the process running; and a `SystemExit`
raised between installing the handler and entering the parked wait is a close
sequence that never runs. Instead the handler records which signal arrived and
calls `request_stop`, which only sets the event the park is waiting on. The park
returns and the app's single close sequence runs in normal execution context,
from the `finally` that has always released the app.

The handler does no I/O, logging or locking of its own: setting an event is all
it does, so it is safe in a signal frame and on the thread a Windows console
delivers a break on. A signal that arrives while the close sequence runs is
recorded and logged once the sequence returns.
"""

import logging
import signal

# POSIX delivers SIGTERM (`systemctl stop`) and SIGINT (Ctrl+C). Windows has no
# SIGTERM to deliver: there the console break is SIGBREAK, and Ctrl+C is SIGINT
# as well. Names are looked up per platform, so one call covers both hosts.
STOP_SIGNAL_NAMES = ("SIGTERM", "SIGINT", "SIGBREAK")

# The handlers stay installed for the life of the process, so a signal repeated
# after the close sequence has run is not recorded at all and one repeated
# before it is recorded at most this many times: `ignored_signals` cannot grow
# through interpreter teardown or a user holding Ctrl+C down.
MAX_RECORDED_IGNORED_SIGNALS = 16


def install_signal_handlers(request_stop, shutdown):
    """Ask the app to stop on the first stop signal, and return its guarded close.

    Args:
        request_stop: Called from the signal frame. It must be cheap and must not
            raise: waking the parked loop (setting an event) is all it may do.
        shutdown: The app's close sequence, run by the returned callable.

    Returns:
        A callable that runs *shutdown* at most once, logging the signal that
        asked for the stop and any signal that arrived while it ran. Signals the
        platform does not define are skipped, as is a signal the host will not
        let us take; the app then behaves as it did before this handler.
    """
    running = False
    finished = False
    received_signal = None
    ignored_signals = []

    def run_shutdown() -> bool:
        """Run *shutdown* at most once; report whether this call ran it."""
        nonlocal running, finished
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
            finished = True
        return True

    def handle(signum, _frame):
        nonlocal received_signal
        name = signal.Signals(signum).name
        if finished:
            # The one close sequence is over; nothing is left to record.
            return
        if running or received_signal is not None:
            if len(ignored_signals) < MAX_RECORDED_IGNORED_SIGNALS:
                ignored_signals.append(name)
            return
        received_signal = name
        request_stop()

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
