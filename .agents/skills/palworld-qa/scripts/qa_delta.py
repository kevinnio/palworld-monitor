#!/usr/bin/env python3
"""Show code changes and matching QA scenarios since the last verification.

Run from the project root. With --mark-verified, record the current HEAD and
working-tree status so the next run only reports newer changes.
"""

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_STATE = SKILL_DIR / "references" / "qa-state.json"

# This is the single change-area-to-scenario map. Keep paths and scenario IDs
# together so new catalog entries cannot be mapped in one place but not the other.
AREAS = (
    (
        "server-update",
        ("src/server_update.py",),
        "E52–E57",
    ),
    (
        "lifecycle/process",
        (
            "src/palworld_control.py",
            "src/lifecycle/",
            "src/events.py",
            "src/process_manager.py",
            "src/auto_start.py",
            "src/shutdown.py",
            "src/main.py",
        ),
        "H2–H4, H8–H10, E1–E7, E11–E15, E21–E23, E29, E34–E37, E49, E52–E57, E61, E63, E67",
    ),
    (
        "web-ui",
        ("src/web_server.py", "src/auth.py", "src/templates/", "src/static/"),
        "H1–H10, E7–E9, E13, E25–E29, E31–E33, E47, E48, E52–E55, E58–E60, E65, E66, E68",
    ),
    (
        "players-bans",
        ("src/player_manager.py", "src/banlist_manager.py", "src/api_clients.py"),
        "H5–H7, E5, E10, E17–E20, E24, E29, E34, E46, E47, E50, E57, E62, E64",
    ),
    (
        "settings-setup",
        (
            "src/settings.py",
            "src/cli.py",
            "src/setup_wizard.py",
            "src/main.py",
            "src/logging_setup.py",
            "src/shutdown.py",
        ),
        "H1–H3, H10, E3, E5, E6, E13, E22–E25, E29, E35, E38–E45, E51, E52, E55, E57, E67",
    ),
    (
        "telemetry-build",
        (
            "src/version.py",
            "src/update_check.py",
            "build_exe.py",
            "palworld-monitor.spec",
            ".github/workflows/release.yml",
        ),
        "E13, E29–E30, E58",
    ),
    (
        "bug-reporting",
        (".github/ISSUE_TEMPLATE/bug_report.yml",),
        "E31",
    ),
    (
        "tests",
        ("test/", ".github/workflows/ci.yml"),
        "Review the affected scenarios and automated coverage",
    ),
    (
        "docs",
        ("AGENTS.md", "CONTRIBUTING.md", "README.md", "docs/"),
        "Spot-check the affected instructions; no new browser scenario by default",
    ),
    (
        "qa-suite",
        (".agents/skills/palworld-qa/",),
        "Review the changed workflow, environment, or scenarios",
    ),
)


def git(root: Path, *args: str, strip: bool = True):
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip() if strip else result.stdout
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        print(f"error: git {' '.join(args)} failed: {exc}", file=sys.stderr)
        return None


def read_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def classify(files) -> dict:
    groups = {}
    for path in sorted(files):
        area = "other"
        for name, prefixes, _ in AREAS:
            if any(path == prefix or path.startswith(prefix) for prefix in prefixes):
                area = name
                break
        groups.setdefault(area, []).append(path)
    return groups


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=Path.cwd(), type=Path)
    parser.add_argument("--state", default=DEFAULT_STATE, type=Path)
    parser.add_argument("--since", help="Override the last verified commit")
    parser.add_argument("--mark-verified", action="store_true")
    args = parser.parse_args()

    root = args.root.resolve()
    state_path = args.state
    state = read_state(state_path)
    head = git(root, "rev-parse", "HEAD")
    since = args.since or state.get("last_verified_commit")
    files = set()

    if since:
        changed = git(root, "diff", "--name-only", f"{since}..HEAD")
        if changed:
            files.update(changed.splitlines())
            print(f"Committed changes since {since[:12]}:")
            for path in changed.splitlines():
                print(f"  {path}")
        else:
            print(f"No committed changes since {since[:12]}.")
    else:
        print(
            "No previous QA state; inspect the full catalog and establish a baseline."
        )

    status = git(root, "status", "--porcelain", strip=False)
    if status and status != state.get("last_status"):
        print("\nUncommitted/untracked changes:")
        for line in status.splitlines():
            print(f"  {line}")
            path = line[3:].strip()
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            files.add(path)
    elif status:
        print("\nWorking tree unchanged since the last QA verification.")

    if files:
        print("\nChanged areas and scenarios:")
        scenarios = {name: guide for name, _, guide in AREAS}
        for area, paths in classify(files).items():
            print(f"  {area}:")
            for path in paths:
                print(f"    {path}")
            print(f"    {scenarios.get(area, 'Inspect the full catalog')}")
        print("\nUpdate references/qa-checklist.md before testing changed behavior.")
        print("Always run E16 cleanup, including after failed or interrupted QA.")
    else:
        print("\nNo changed files detected since the last verified commit.")

    if args.mark_verified:
        if not head:
            print("error: cannot mark verified without a git HEAD", file=sys.stderr)
            return 1
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "last_verified_commit": head,
                    "last_status": status or "",
                    "verified_at": datetime.now(timezone.utc).isoformat(),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"\nMarked {head[:12]} verified in {state_path}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
