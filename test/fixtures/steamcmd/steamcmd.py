"""steamcmd stand-in for the server-update tests.

Behaves like enough of steamcmd for the monitor: logs every invocation to an
``argv`` file, prints the app_info and download shapes the parser reads, and
exits 1 when a ``fail-update`` marker sits in the working directory. The
monitor invokes it as ``[sys.executable, script, ...]`` so it runs on every
CI OS; ``launcher`` on ``run_server_update`` supplies that prefix.

Markers read from the working directory:

``fail-update``       exit 1 after the first progress line
``fail-disk-update``  a ``0x202`` code on stdout, then exit 0 (an exit code
                      SteamCMD is not trusted for anyway)
``repeat-update``     the same ``Update state`` line three times, then the
                      success line — what a still download looks like
``gate-update``       print one progress line, then block until ``release``
                      appears (a stalled download that keeps reporting)
``stage-update``      stage files under the install's ``steamapps/downloading``
                      folder and print no progress lines at all — what a real
                      steamcmd looks like to the monitor
``stage-gate-update`` stage one chunk, block until ``release``, stage another,
                      then confirm — a stalled staged download
``over-report-update``
                      print a 100 % progress line, then fail: the monitor
                      must never publish that 100 %
``silent-update``     exit 0 without printing anything
``wrong-order-update``
                      print steamcmd's force_install_dir warning and then
                      ``already up to date.``, as when the dir came after login
``up-to-date-update``
                      print ``already up to date.`` without touching the
                      manifest — steamcmd had nothing to commit
``no-manifest-update``
                      print ``fully installed.`` without writing a manifest

A successful update writes the nested manifest steamcmd owns,
``<install>/steamapps/appmanifest_2394010.acf``, with the newest fixture build
(12004871), unless the marker says otherwise.
"""

import sys
import time
from pathlib import Path

APP_ID = "2394010"
LATEST_BUILD = "12004871"


def _install_dir():
    """The ``+force_install_dir`` argument, or None when it is absent."""
    try:
        return Path(sys.argv[sys.argv.index("+force_install_dir") + 1])
    except (ValueError, IndexError):
        return None


def _stage(folder, chunks):
    """Write *chunks* byte counts into the app's staging folder, one by one."""
    if folder is None:
        return
    staged = folder / "steamapps" / "downloading" / APP_ID
    staged.mkdir(parents=True, exist_ok=True)
    for size in chunks:
        (staged / f"chunk_{time.monotonic_ns()}.bin").write_bytes(b"x" * size)
        time.sleep(0.08)


def _write_manifest(folder, buildid=LATEST_BUILD):
    """Write the nested appmanifest steamcmd commits under the install."""
    if folder is None:
        return
    steamapps = folder / "steamapps"
    steamapps.mkdir(parents=True, exist_ok=True)
    (steamapps / f"appmanifest_{APP_ID}.acf").write_text(
        f'"AppState"\n{{\n\t"appid"\t\t"{APP_ID}"\n\t"buildid"\t\t"{buildid}"\n}}\n',
        encoding="utf-8",
    )


def _wait_for_release(timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if Path("release").exists():
            return
        time.sleep(0.05)


def main():  # noqa: PLR0911 - one branch per stand-in marker
    argv_path = Path("argv")
    with argv_path.open("a", encoding="utf-8") as log:
        log.write("\n".join(sys.argv[1:]) + "\n---\n")

    if "app_info_print" in sys.argv:
        # A transcript shape close to the real dump, plus a buildid.
        print("2394010")
        print("{")
        print('    "branches"')
        print("    {")
        print('        "public"')
        print("        {")
        print('            "buildid" "12004871"')
        print("        }")
        print("    }")
        print("}")
        return 0

    if Path("silent-update").exists():
        return 0

    if Path("wrong-order-update").exists():
        print("Please use force_install_dir before logon!")
        print("Success! App '2394010' already up to date.")
        return 0

    if Path("up-to-date-update").exists():
        print("Success! App '2394010' already up to date.")
        return 0

    if Path("no-manifest-update").exists():
        print("Success! App '2394010' fully installed.")
        return 0

    if Path("fail-disk-update").exists():
        print("Update state (0x202) writing manifest: Disk is write protected")
        sys.stdout.flush()
        return 0

    if Path("repeat-update").exists():
        line = (
            "Update state (0x61) downloading, progress: 69.48 (3554921851 / 5116137685)"
        )
        for _ in range(3):
            print(line)
            sys.stdout.flush()
        _write_manifest(_install_dir())
        print("Success! App '2394010' fully installed.")
        return 0

    if Path("over-report-update").exists():
        # A line that claims the commit arrived, before the run fails.
        print(
            "Update state (0x61) downloading, progress: 100.00 "
            "(5116137685 / 5116137685)"
        )
        sys.stdout.flush()
        print("ERROR! Failed to install app '2394010' (No subscription)")
        return 1

    if Path("stage-gate-update").exists():
        _stage(_install_dir(), [100_000])
        _wait_for_release()
        _stage(_install_dir(), [100_000])
        _write_manifest(_install_dir())
        print("Success! App '2394010' fully installed.")
        return 0

    if Path("stage-update").exists():
        # Three chunks, no console progress: the staged folder is the only
        # source the monitor has.
        _stage(_install_dir(), [100_000, 100_000, 100_000])
        _write_manifest(_install_dir())
        print("Success! App '2394010' fully installed.")
        return 0

    if Path("gate-update").exists():
        print("Progress: 12.3% ( 100 MB / 1000 MB )")
        sys.stdout.flush()
        _wait_for_release()
        _write_manifest(_install_dir())
        print("Success! App '2394010' fully installed.")
        return 0

    print("Verifying PalServer unpack files")
    print("Progress: 1.0% ( 10 MB / 1000 MB )")
    sys.stdout.flush()
    if Path("fail-update").exists():
        print("ERROR: download failed")
        return 1
    print("Progress: 50.0% ( 500 MB / 1000 MB )")
    sys.stdout.flush()
    _write_manifest(_install_dir())
    print("Success! App '2394010' fully installed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
