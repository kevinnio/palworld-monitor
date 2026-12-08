"""Clean shutdown when the OS asks the process to stop.

Every worker the app starts is a daemon, and `main()` parks in the dashboard (or
in a plain wait when the dashboard is off), so without a handler a
`systemctl stop` ends the process where it stands: the PalServer this run started
keeps running, the auto-start listener keeps the game port, and a roster write in
progress is left torn.

The handler runs the app's own close sequence, on the main thread — where that
sequence already belongs — and then raises `SystemExit`, so the parked `main()`
unwinds through the `finally` it has always used. There is one close path, not a
second one, and nothing here owns a thread.
"""

import logging
import signal

# POSIX delivers SIGTERM (`systemctl stop`) and SIGINT (Ctrl+C). Windows has no
# SIGTERM to deliver: there the console break is SIGBREAK, and Ctrl+C is SIGINT
# as well. Names are looked up per platform, so one call covers both hosts.
STOP_SIGNAL_NAMES = ("SIGTERM", "SIGINT", "SIGBREAK")


def install_signal_handlers(shutdown):
    """Run *shutdown* on the first stop signal, and return it as a guarded callable.

    The returned callable is what `main()` should use for its own exit too, so
    the close sequence has exactly one runner: a signal, or `main()` returning,
    never both. A second signal arriving while the sequence runs is ignored.

    Signals the platform does not define are skipped, as is a signal the host
    will not let us take; the app then behaves as it did before this handler.
    """
    running = False

    def run_shutdown() -> bool:
        """Run *shutdown* at most once; report whether this call ran it."""
        nonlocal running
        if running:
            return False
        running = True
        shutdown()
        return True

    def handle(signum, _frame):
        name = signal.Signals(signum).name
        if running:
            logging.info(f"{name} ignored: Palworld Monitor is already stopping")
            return
        logging.info(f"{name} received; stopping Palworld Monitor")
        run_shutdown()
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
