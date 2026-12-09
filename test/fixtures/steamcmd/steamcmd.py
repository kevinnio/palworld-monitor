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
``silent-update``     exit 0 without printing anything
"""

import sys
import time
from pathlib import Path


def main():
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
        print("Success! App '2394010' fully installed.")
        return 0

    if Path("gate-update").exists():
        print("Progress: 12.3% ( 100 MB / 1000 MB )")
        sys.stdout.flush()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if Path("release").exists():
                break
            time.sleep(0.05)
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
    print("Success! App '2394010' fully installed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
