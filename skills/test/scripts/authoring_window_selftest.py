#!/usr/bin/env python3
"""Self-test for authoring_window.py against the real guard hook and integrity checker.
Run: python3 "<skill dir>/scripts/authoring_window_selftest.py"
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
WINDOW = HERE / "authoring_window.py"
INTEGRITY = HERE / "check_test_integrity.py"
HOOK = HERE.parents[2] / "hooks" / "test-readonly-guard.py"

failures: list[str] = []


def check(condition: bool, message: str) -> None:
    print(("ok    " if condition else "FAIL  ") + message)
    if not condition:
        failures.append(message)


def window(*args: str) -> tuple[int, dict]:
    result = subprocess.run([sys.executable, str(WINDOW), *args], capture_output=True, text=True)
    try:
        return result.returncode, json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return result.returncode, {"raw": result.stdout + result.stderr}


def hook_denies(project: Path, relative: str) -> bool:
    payload = {"tool_name": "Write", "tool_input": {"file_path": str(project / relative), "content": "x"}}
    result = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True)
    return '"deny"' in result.stdout


def integrity(project: Path, rid: str) -> int:
    return subprocess.run(
        [sys.executable, str(INTEGRITY), "--project-root", str(project), "--run-id", rid],
        capture_output=True, text=True,
    ).returncode


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp).resolve() / "app"
        (project / "tests").mkdir(parents=True)
        root = str(project)

        code, opened = window("open", "--project-root", root)
        check(code == 0 and opened.get("window") == "open", "open creates a run and opens the window")
        rid = opened.get("run_id", "")
        evidence_root = project / "tests" / "_evidence"
        check((evidence_root / ".fix-loop-active").read_text() == rid, "fix-loop lock holds the run id")
        check((evidence_root / ".authoring-open").exists(), "authoring window marker exists")
        check(not hook_denies(project, "tests/test_app.py"), "hook allows test writes while the window is open")

        (project / "tests" / "test_app.py").write_text(
            "def test_total():\n    assert 1 + 1 == 2\n    assert 2 * 2 == 4\n"
        )
        (project / "tests" / "conftest.py").write_text("import pytest\n")

        code, _ = window("open", "--project-root", root)
        check(code == 1, "a second open refuses while a run holds the locks")

        report_file = Path(tmp) / "report.md"
        report_file.write_text("# Test-Smith report\n2 tests authored.\n")
        code, _ = window("report", "--project-root", root, "--run-id", rid, "--file", str(report_file))
        check(code == 0, "report publishes the Test-Smith report")
        check((Path(opened["evidence_dir"]) / "test-smith" / "report.md").exists(), "report landed in the evidence bundle")

        code, closed = window("close", "--project-root", root, "--run-id", rid)
        check(code == 0 and closed.get("baseline_files") == 2, "close seals both test files into the baseline")
        check(not (evidence_root / ".authoring-open").exists(), "close shuts the window")
        check(hook_denies(project, "tests/test_app.py"), "hook denies test writes once the window is shut")
        check(not hook_denies(project, "app.py"), "hook still allows production edits")

        code, _ = window("close", "--project-root", root, "--run-id", rid)
        check(code == 1, "closing twice refuses (baseline already sealed)")

        check(integrity(project, rid) == 0, "integrity passes on untouched tests")
        (project / "tests" / "test_app.py").write_text("def test_total():\n    assert 1 + 1 == 2\n")
        check(integrity(project, rid) == 1, "integrity fails when an assertion is removed")

        code, _ = window("cleanup", "--project-root", root, "--run-id", "2026-01-01T0000-zzzzzz")
        check(code == 1, "cleanup refuses a run id that doesn't own the locks")
        code, cleaned = window("cleanup", "--project-root", root, "--run-id", rid)
        check(code == 0 and cleaned.get("removed") == [".fix-loop-active"], "cleanup removes this run's remaining lock")
        check(not hook_denies(project, "tests/test_app.py"), "hook allows test writes again after cleanup")

        os.symlink("/nonexistent", evidence_root / ".fix-loop-active")
        code, refused = window("open", "--project-root", root)
        check(code == 1, "open refuses a dangling symlink where a lock would go")
        os.unlink(evidence_root / ".fix-loop-active")

        code, early = window("open", "--project-root", root)
        code, closed = window("close", "--project-root", root, "--run-id", early.get("run_id", ""))
        check(code == 0 and closed.get("window") == "closed", "close works before report (the documented order)")
        code, _ = window("report", "--project-root", root, "--run-id", early.get("run_id", ""), "--file", str(report_file))
        check(code == 0, "report still publishes after close")
        window("cleanup", "--project-root", root, "--run-id", early.get("run_id", ""))

        code, second = window("open", "--project-root", root)
        os.symlink("/etc/hosts", project / "tests" / "linked_test.py")
        code, _ = window("close", "--project-root", root, "--run-id", second["run_id"])
        check(code == 1, "close refuses to seal a symlinked test file")
        window("cleanup", "--project-root", root, "--run-id", second["run_id"])
        os.unlink(project / "tests" / "linked_test.py")

        code, legacy = window("open", "--project-root", root)
        old_baseline = evidence_root / legacy["run_id"] / "test-smith" / "baseline" / "tests"
        old_baseline.mkdir(parents=True)
        (old_baseline / "test_app.py").write_text("def test_total():\n    assert 1 + 1 == 2\n    assert 2 + 2 == 4\n")
        code, _ = window("close", "--project-root", root, "--run-id", legacy["run_id"])
        check(code == 1, "close refuses a run whose baseline 0.2.0 sealed in test-smith/baseline")
        check(integrity(project, legacy["run_id"]) == 1, "integrity fails closed on a 0.2.0 baseline instead of passing")
        window("cleanup", "--project-root", root, "--run-id", legacy["run_id"])

    print(f"\n{'PASS' if not failures else 'FAIL'}: {len(failures)} failure(s)")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
