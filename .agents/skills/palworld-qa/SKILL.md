---
name: Palworld QA
description: Manually QA the Palworld Monitor app in a browser and keep its test catalog current. Use whenever the user says QA, test the app/dashboard, verify a feature or behavior, or asks for a happy-path/edge-case pass, especially after changes to lifecycle, web/SSE, process control, players/bans, settings, or auto-start/auto-stop. Prefer the integrated browser; fall back to Chrome only when no integrated browser is available.
---

# Palworld Monitor QA

Exercise a running app through its browser UI and keep the reusable scenario
catalog current. Unit, integration, and API checks can supplement UI QA but
cannot replace it.

## Safety

Read `references/environment.md` before starting anything.

- Never kill or disturb a real PalServer. Check processes and ports first. For
  dummy QA, stop and ask if a real server or another monitor is present; the
  explicit non-destructive live variant is the only exception.
- Use a temporary app directory, settings, and the dummy PalServer. Stop
  leftover verified dummy servers before testing so discovery cannot adopt one.
- Stop only the monitor instance you started. When finished, stop all verified
  dummy servers, including earlier leftovers and Windows launcher children.
- Identify dummy processes by their exact script or recorded wrapper path;
  never kill all Python processes or match `PalServer` broadly.
- Verify no dummy processes or QA-owned listeners remain before deleting temp
  data. Leave unrelated port owners alone and report cleanup failures.
- Do not run `uv run poe smoke` or any E2E suite unless the user explicitly
  asks. Those suites are destructive and are not part of this manual workflow.
- Do not disturb the user's existing browser tabs or commit QA results,
  screenshots, logs, credentials, or local verification state.

## 1. Pick the browser

Use the integrated browser first: the current environment's browser panel or
built-in open/snapshot/click/type tools. Only if none is available, use Chrome
through its automation extension and load that browser's skill first.

Create a new tab and close only tabs you created. Do not reuse an existing tab
unless the user asked. If no browser can be reached, stop and report that; do
not substitute API-only checks for UI QA.

## 2. Prepare the instance

Follow `references/environment.md` for safety checks, temp settings, feature
variants, startup, dialogs, and cleanup. Use a throwaway web password and log
in with the credentials from the temp settings. Live-server QA is restricted to
the explicitly non-destructive variant and scenarios listed there.

## 3. Refresh the catalog and choose scenarios

The living catalog is `references/qa-checklist.md`. From the project root, run:

```bash
uv run python .agents/skills/palworld-qa/scripts/qa_delta.py
```

It compares the current tree, including uncommitted work, with the last
verified commit and prints changed files, areas, and matching scenario IDs. If
there is no state, inspect the full catalog and establish a baseline.

Before testing, read the changed code and relevant docs, then update the
catalog: add new behavior, revise expected results, remove obsolete scenarios,
and preserve the area/scenario mapping in `scripts/qa_delta.py`. A behavior
change without the required catalog update is incomplete QA.

The default run includes:

- the baseline happy path and all scenarios reported for changed areas;
- at least two unrelated edge cases, plus anything the user requested;
- E16 cleanup, including after failures or interruptions.

For a very small change, a focused baseline, the matching area, one unrelated
edge case, and E16 are enough. For lifecycle, process, or web-state changes,
run the full happy path and full edge set.

## 4. Execute and observe

For each scenario, record its ID, actions, and observed result. Use the catalog
steps and expected results; do not invent a pass. Prefer the page's own controls
and follow `references/environment.md` for confirmation dialogs and CSRF-backed
fetch calls. Never leave a native modal open.

Verify committed state, not just a button response: RUNNING and STOPPED require
process observations, unavailable REST is not an authoritative empty roster,
and auto-stop requires a fresh empty sample. Check the browser console when
something looks wrong.

## 5. Report, clean up, and mark verified

Return a compact table:

| ID | Scenario | Result | Evidence |
|----|----------|--------|----------|

Include the temp/dummy/browser setup, failures with observed state or revision,
catalog changes, and uncovered risks such as LGSM/Linux, real PalServer, or
E2E. Report results in chat. Save evidence only in the OS temp directory or the
skill's ignored `results/` directory.

After the run:

1. Add only reusable new or refined scenarios to the catalog. Keep run outcomes,
   dates, commit IDs, and verification notes out of it.
2. Clean up per `references/environment.md`; do not hide a failure behind a
   passing happy path.
3. Mark the current commit verified in the ignored `references/qa-state.json`:

   ```bash
   uv run python .agents/skills/palworld-qa/scripts/qa_delta.py --mark-verified
   ```

The next run then highlights only newer changes.
