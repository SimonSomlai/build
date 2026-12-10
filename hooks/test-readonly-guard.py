#!/usr/bin/env python3
"""
PreToolUse hook — read-only test guard.

Fires on Edit / Write / MultiEdit. DENIES a write to a test file while a /test
fix loop is active and the authoring window is closed. Everything else is
allowed: normal development, and the Test-Smith's authoring window.

Why this exists: during a /test run the code-fixer sub-agent edits production
code to make the authored tests pass. The research is blunt about what happens
if it can also edit the tests — agents game their own oracle 76-93% of the time.
This hook is the real-time wall (PreToolUse hooks fire inside sub-agents too).
The deterministic post-loop integrity diff-gate is the guarantee; this is the
belt to its suspenders.

The lock is two flag files at the project's evidence root:
  {project}/tests/_evidence/.fix-loop-active   present  -> a /test run is live
  {project}/tests/_evidence/.authoring-open    present  -> the Test-Smith window
Deny a test-file write ONLY when .fix-loop-active exists AND .authoring-open
does NOT. So: normal dev (no .fix-loop-active) = allowed; authoring window
(.authoring-open present) = allowed; fix loop (active, authoring closed) = denied.

Writes under tests/_evidence/ are never denied (that's the loop's own scratch).

Contract: fail OPEN. Any error -> exit 0, allow the call. A guard that crashes
must never wedge the editor.
"""

import json
import os
import sys


def find_tests_root(abs_path):
    """If abs_path is under a `tests/` dir, return (project_root, under_evidence).

    project_root is the parent of the first `tests` path segment. under_evidence
    is True when the path is inside tests/_evidence/ (never guarded). Returns
    (None, False) when the path is not under any tests/ dir.
    """
    parts = abs_path.split(os.sep)
    if "tests" not in parts:
        return None, False
    i = parts.index("tests")
    project_root = os.sep.join(parts[:i]) or os.sep
    under_evidence = len(parts) > i + 1 and parts[i + 1] == "_evidence"
    return project_root, under_evidence


def lock_active(project_root):
    """True when a fix loop is live and the authoring window is closed."""
    evidence_root = os.path.join(project_root, "tests", "_evidence")
    active = os.path.isfile(os.path.join(evidence_root, ".fix-loop-active"))
    authoring = os.path.isfile(os.path.join(evidence_root, ".authoring-open"))
    return active and not authoring


def deny(reason):
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }))
    sys.exit(0)


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        sys.exit(0)

    tool_input = data.get("tool_input") or {}
    cwd = data.get("cwd") or os.getcwd()

    raw_paths = []
    if tool_input.get("file_path"):
        raw_paths.append(tool_input["file_path"])
    for edit in tool_input.get("edits") or []:
        if isinstance(edit, dict) and edit.get("file_path"):
            raw_paths.append(edit["file_path"])
    # Codex's apply_patch: the patch document rides in tool_input.command
    cmd = tool_input.get("command")
    if isinstance(cmd, str) and "*** Begin Patch" in cmd:
        for line in cmd.splitlines():
            for marker in ("*** Update File: ", "*** Add File: ", "*** Delete File: "):
                if line.startswith(marker):
                    raw_paths.append(line[len(marker):].strip())

    for raw in raw_paths:
        abs_path = raw if os.path.isabs(raw) else os.path.join(cwd, raw)
        abs_path = os.path.normpath(abs_path)

        project_root, under_evidence = find_tests_root(abs_path)
        if project_root is None or under_evidence:
            continue
        if not lock_active(project_root):
            continue

        lock = os.path.join(project_root, "tests", "_evidence", ".fix-loop-active")
        try:
            with open(lock) as handle:
                rid = handle.read().strip()
        except OSError:
            rid = "<the run id inside that file>"
        window = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "skills", "test", "scripts", "authoring_window.py")
        deny(
            "[test-readonly guard] Blocked: a /test fix loop is active, so test "
            "files are read-only. The fixer edits PRODUCTION code only — it never "
            "edits, deletes, or weakens a test. If a test looks genuinely wrong, "
            "STOP and report it so the orchestrator can route it to a fresh "
            "Test-Smith. You may not fix tests. "
            f"The lock is {lock}. If no /test run is live (a dead run left it behind), "
            f"the person or orchestrator, never the fixer, removes it with: "
            f"python3 \"{window}\" cleanup --project-root \"{project_root}\" --run-id {rid}"
        )

    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(0)  # fail open: a payload that isn't the expected shape allows the call
