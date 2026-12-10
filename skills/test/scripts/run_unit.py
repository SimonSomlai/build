"""
Unit gate: pytest (configured or raw-script) + vitest/jest/node:test.

Distinguishes unit tests from Playwright tests by grepping for
`playwright` imports. Tests that import playwright are handed off to
the Playwright gate; everything else runs here.

Outputs:
  {evidence_dir}/unit/report.json
  {evidence_dir}/unit/stdout.log
  {evidence_dir}/unit/stderr.log
  {evidence_dir}/unit/coverage/   (optional, if available)

Exit codes:
  0 — pass (or skipped)
  1 — fail
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    Stopwatch,
    failure,
    gate_result,
    iso_now,
    read_json,
    run_subprocess,
    stamp_signatures,
    which,
    write_json,
    write_logs,
)


GATE_NAME = "unit"
PYTEST_TIMEOUT_S = 1200
SEALED_ENV_VARS = (
    "OPS_DB_URL",
    "OPS_DB_PATH",
    "BASE_URL",
    "AIOS_API_URL",
    "AIOS_RECEIVER_URL",
    "AIOS_API_TOKEN",
    "AIOS_OWNER_KEY",
    "AIOS_MEMBER_KEY",
    "AIOS_AGENT_KEY",
    "PYTEST_ADDOPTS",
    "PYTHONHOME",
    "PYTHONOPTIMIZE",
    "NODE_OPTIONS",
    "NODE_PATH",
)
ALLOWED_PYTEST_PLUGINS = (
    "anyio.pytest_plugin",
    "pytest_base_url.plugin",
    "pytest_metadata.plugin",
    "pytest_playwright.pytest_playwright",
    "pytest_jsonreport.plugin",
    "_phase2_pytest_reason_plugin",
)
PYTEST_TRANSIENT_IGNORE_ARGS = (
    "--ignore-glob=**/_evidence/**",
    "--ignore-glob=**/_diffs/**",
    "--ignore-glob=**/_snapshots_tmp/**",
)

_PLAYWRIGHT_IMPORT_RE = re.compile(r"^\s*(from\s+playwright|import\s+playwright)", re.MULTILINE)

# A pytest-playwright test needs no literal import: taking `page`/`browser` as a test
# argument is enough, the plugin injects it. Detecting only the import let such a file
# through into the unit gate, where running it parks a live asyncio loop on the main
# thread for the rest of the session. Every later test that legitimately calls
# sync_playwright() then dies with "Sync API inside the asyncio loop", far from the
# cause. Signature detection closes that.
_PLAYWRIGHT_FIXTURE_RE = re.compile(
    r"def\s+test\w*\s*\([^)]*\b(page|browser|browser_context|context|"
    r"playwright|live_server)\b",
    re.MULTILINE,
)


def imports_playwright(path: Path) -> bool:
    try:
        content = path.read_text(errors="ignore")
    except Exception:
        return False
    return bool(_PLAYWRIGHT_IMPORT_RE.search(content)
                or _PLAYWRIGHT_FIXTURE_RE.search(content))


def _sealed_env() -> dict:
    """The pytest subprocess env, with every write-through-to-production seam shut.

    THE SUITE MUST NEVER REACH THE LIVE HOST. A module that calls
    load_dotenv(override=False) and latches a target URL at IMPORT time picks up the
    real .env value whenever it is imported before conftest's session fixture blanks
    that variable, and the suite then writes to production. That is order-dependent,
    so it fires on some selections and not others, and it has already put test-shaped
    rows in a live database.

    Setting target/credential vars to "" rather than unsetting them is deliberate and
    load-bearing: load_dotenv(override=False) fills only vars that are ABSENT, so an
    empty-but-present value is what actually blocks it. The database and BASE_URL seams
    are also present-empty so inherited live values cannot select Postgres, a persistent
    SQLite file, or a live browser host before the test harness installs its throwaways.
    """
    env = dict(os.environ)
    dynamic_aios_seams = {
        name
        for name in env
        if name.startswith("AIOS_") and name.endswith(("_URL", "_TOKEN", "_KEY"))
    }
    for var in set(SEALED_ENV_VARS) | dynamic_aios_seams:
        env[var] = ""
    env["PYTHONSTARTUP"] = ""
    env["PYTHONINSPECT"] = ""
    env["PYTHONUSERBASE"] = ""
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONSAFEPATH"] = "1"
    controller_plugin_dir = env.get("PHASE2_PYTEST_PLUGIN_DIR", "")
    if controller_plugin_dir:
        plugin_dir = Path(controller_plugin_dir).resolve()
        plugin_path = plugin_dir / "_phase2_pytest_reason_plugin.py"
        expected_hash = env.get("PHASE2_PYTEST_PLUGIN_SHA256", "")
        entries = list(plugin_dir.iterdir()) if plugin_dir.is_dir() else []
        observed_hash = (
            hashlib.sha256(plugin_path.read_bytes()).hexdigest()
            if plugin_path.is_file() and not plugin_path.is_symlink()
            else ""
        )
        if entries != [plugin_path] or not expected_hash or observed_hash != expected_hash:
            raise RuntimeError("Phase-2 pytest plugin directory failed exact validation")
        env["PYTHONPATH"] = str(plugin_dir)
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        requested_plugins = {
            item.strip()
            for item in env.get("PYTEST_PLUGINS", "").split(",")
            if item.strip()
        }
        env["PYTEST_PLUGINS"] = ",".join(
            plugin for plugin in ALLOWED_PYTEST_PLUGINS if plugin in requested_plugins
        )
    else:
        # Preserve the generic gate's installed-entry-point discovery when it
        # is invoked outside the Phase-2 controller, while still discarding
        # owner-shell injection seams.
        env.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
        env.pop("PHASE2_PYTEST_PLUGIN_SHA256", None)
        env["PYTHONPATH"] = ""
        env["PYTEST_PLUGINS"] = ""
    return env


_MAIN_GUARD_RE = re.compile(r"""if\s+__name__\s*==\s*['"]__main__['"]""")


def _is_runnable_script(path: Path) -> bool:
    """A file runs as `python file.py` only with a __main__ guard. A pytest-style
    module without one executes NOTHING when run directly, so raw-script mode must
    not count it as a pass (that's a silent false-green)."""
    try:
        return bool(_MAIN_GUARD_RE.search(path.read_text(errors="ignore")))
    except Exception:
        return False


def discover_python_unit_tests(project_root: Path) -> list[Path]:
    """tests/test_*.py and tests/*_test.py that do NOT import playwright."""
    tests_dirs = [project_root / "tests", project_root / "test"]
    found: list[Path] = []
    for d in tests_dirs:
        if not d.exists():
            continue
        for path in d.rglob("test_*.py"):
            if {"_evidence", "_diffs", "_snapshots_tmp"} & set(path.parts):
                continue
            if not imports_playwright(path):
                found.append(path)
        for path in d.rglob("*_test.py"):
            if {"_evidence", "_diffs", "_snapshots_tmp"} & set(path.parts):
                continue
            if not imports_playwright(path):
                found.append(path)
    return found


def has_pytest_config(project_root: Path) -> bool:
    if any(
        (project_root / name).exists()
        for name in ("pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml")
    ):
        return True
    if (project_root / "pyproject.toml").exists():
        try:
            content = (project_root / "pyproject.toml").read_text()
            if "[tool.pytest.ini_options]" in content:
                return True
        except Exception:
            pass
    if (project_root / "setup.cfg").exists():
        try:
            content = (project_root / "setup.cfg").read_text()
            if "[tool:pytest]" in content:
                return True
        except Exception:
            pass
    return False


def detect_js_runner(project_root: Path) -> str | None:
    pkg = project_root / "package.json"
    if not pkg.exists():
        return None
    try:
        import json as _json
        data = _json.loads(pkg.read_text())
    except Exception:
        return None
    deps = {}
    deps.update(data.get("devDependencies") or {})
    deps.update(data.get("dependencies") or {})
    if "vitest" in deps:
        return "vitest"
    if "jest" in deps:
        return "jest"
    # node:test, run through the package's own `test` script.
    #
    # WHY THIS BRANCH EXISTS: Next.js projects often run their suites with
    # `tsx --test tests/*.test.ts` (node's built-in runner), which puts NEITHER vitest nor
    # jest in the dependency list. Without this, the gate reported "no unit test
    # infrastructure detected" at a project with 337 passing tests, and the level
    # enforcer correctly rewrote that skip to a FAIL — a real suite invisible to the gate
    # that exists to run it. Detected off the script body rather than a dependency,
    # because node:test ships with node and has nothing to depend on.
    script = ((data.get("scripts") or {}).get("test") or "")
    if re.search(r"\b(node|tsx|ts-node)\b[^&|;]*--test\b", script):
        return "node-test"
    return None


def discover_js_unit_tests(project_root: Path) -> list[Path]:
    """Find conventional non-browser JS/TS unit specs.

    JavaScript production alone does not require a JS unit runner, but a real
    unit-test file must never disappear behind a passing Python branch merely
    because package.json forgot to declare Vitest/Jest/node:test.
    """
    suffixes = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
    ignored_parts = {
        ".git", "node_modules", "_evidence", "_diffs", "_snapshots_tmp",
        "e2e", "visual",
    }
    found: list[Path] = []
    for path in project_root.rglob("*"):
        if path.is_symlink() or not path.is_file() or path.suffix.lower() not in suffixes:
            continue
        try:
            rel = path.relative_to(project_root)
        except ValueError:
            continue
        if ignored_parts & set(rel.parts):
            continue
        name = path.name.lower()
        conventional = (
            any(marker in name for marker in (".test.", ".spec."))
            or "__tests__" in rel.parts
        )
        if not conventional:
            continue
        try:
            content = path.read_text(errors="ignore")
        except OSError:
            continue
        if "@playwright/test" in content or re.search(
            r"\bfrom\s+['\"]playwright['\"]", content
        ):
            continue
        found.append(path)
    return sorted(set(found))


# ---------------------------------------------------------------------------
# Python runners
# ---------------------------------------------------------------------------

def run_pytest(project_root: Path, gate_dir: Path) -> dict:
    pytest = which("pytest")
    if not pytest:
        return {"name": "pytest", "status": "skip", "summary": "pytest not on PATH"}
    json_report = gate_dir / "pytest.json"
    # Nested receipts are attempt-scoped. Pytest-json-report can catch a write
    # failure and still exit zero, so a prior JSON file must never survive to be
    # parsed as the current run.
    json_report.unlink(missing_ok=True)
    structured_required = bool(os.environ.get("PHASE2_PYTEST_PLUGIN_DIR"))
    # --json-report flag requires pytest-json-report plugin. We try it but
    # gracefully fall back if it's not installed.
    args = [
        pytest,
        "-q",
        "--tb=short",
        "--ignore=tests/_evidence",
        *PYTEST_TRANSIENT_IGNORE_ARGS,
    ]
    try:
        has_json_report = importlib.util.find_spec("pytest_jsonreport.plugin") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        has_json_report = False
    if has_json_report:
        args.extend(["--json-report", f"--json-report-file={json_report}"])
    # Exclude any tests that import playwright
    pw_paths = []
    for d in [project_root / "tests", project_root / "test"]:
        if d.exists():
            for path in d.rglob("*.py"):
                if imports_playwright(path):
                    pw_paths.append(str(path.relative_to(project_root)))
    for p in pw_paths:
        args.extend(["--ignore", p])
    code, out, err = run_subprocess(
        args,
        cwd=project_root,
        timeout=PYTEST_TIMEOUT_S,
        env=_sealed_env(),
    )
    failures: list[dict] = []
    summary = ""
    json_ok = False
    counts = {"passed": 0, "failed": 0, "skipped": 0, "errors": 0, "xpassed": 0, "unknown": 0}
    structured_receipt = None
    if json_report.exists():
        try:
            data = read_json(json_report)
            if not isinstance(data, dict) or not isinstance(data.get("tests"), list):
                raise ValueError("pytest JSON is missing its tests array")
            if not data["tests"]:
                raise ValueError("pytest JSON has no executed tests")
            for t in data["tests"]:
                if not isinstance(t, dict) or not t.get("nodeid"):
                    raise ValueError("pytest JSON contains an invalid test record")
                outcome = t.get("outcome")
                if outcome == "passed":
                    counts["passed"] += 1
                elif outcome in {"skipped", "xfailed"}:
                    counts["skipped"] += 1
                elif outcome == "failed":
                    counts["failed"] += 1
                elif outcome == "error":
                    counts["errors"] += 1
                elif outcome == "xpassed":
                    counts["xpassed"] += 1
                else:
                    counts["unknown"] += 1
                if outcome in ("failed", "error", "xpassed"):
                    failures.append(
                        failure(
                            name=t.get("nodeid") or "pytest",
                            detail=(t.get("call") or {}).get("longrepr") or t.get("outcome") or "failed",
                            location=t.get("nodeid"),
                            signature="pytest-failure",
                        )
                    )
            if counts["unknown"]:
                raise ValueError("pytest JSON contains an unknown outcome")
            reported = data.get("summary")
            if not isinstance(reported, dict):
                raise ValueError("pytest JSON has no summary object")
            expected_total = len(data["tests"])
            if isinstance(reported.get("total"), int) and reported["total"] != expected_total:
                raise ValueError("pytest JSON total does not match test records")
            for key, derived_key in (("passed", "passed"), ("failed", "failed"), ("error", "errors")):
                if isinstance(reported.get(key), int) and reported[key] != counts[derived_key]:
                    raise ValueError(f"pytest JSON {key} summary does not match test records")
            json_ok = True
            structured_receipt = {
                "type": "pytest-json-report",
                "path": str(json_report.resolve()),
                "sha256": hashlib.sha256(json_report.read_bytes()).hexdigest(),
                "records": expected_total,
            }
            summary = (
                f"{counts['passed']} passed, {counts['failed']} failed, "
                f"{counts['errors']} errors, {counts['skipped']} skipped, "
                f"{counts['xpassed']} xpassed"
            )
        except Exception as exc:
            json_ok = False
            failures = []
            counts = {"passed": 0, "failed": 0, "skipped": 0, "errors": 0, "xpassed": 0, "unknown": 0}
            summary = f"pytest exit={code} (json report unparseable)"
    else:
        # No json plugin available — parse the terminal summary line
        m = re.search(r"(?P<passed>\d+) passed", out or "")
        n_passed = int(m.group("passed")) if m else 0
        m2 = re.search(r"(?P<failed>\d+) failed", out or "")
        n_failed = int(m2.group("failed")) if m2 else 0
        summary = f"{n_passed} passed, {n_failed} failed (no JSON report — install pytest-json-report for structured output)"
        if code != 0 and n_failed == 0:
            failures.append(failure(name="pytest", detail=f"exit code {code}", signature="pytest-nonzero-exit"))
    evidence_error = (
        (structured_required and not has_json_report)
        or (has_json_report and not json_ok)
    )
    if evidence_error:
        detail = (
            "Phase-2 requires pytest-json-report but its plugin is unavailable"
            if structured_required and not has_json_report
            else "pytest did not produce a fresh parseable pytest.json"
        )
        failures.append(
            failure(
                name="pytest::structured-evidence",
                detail=detail,
                signature="pytest-structured-evidence",
            )
        )
        summary = detail
        status = "error"
    else:
        contradictory = bool(
            failures or counts["failed"] or counts["errors"] or counts["xpassed"]
        )
        if code == 0 and contradictory:
            failures.append(failure(
                name="pytest::exit-report-mismatch",
                detail="pytest exited zero but its structured report contains a failing/error/xpass outcome",
                signature="pytest-exit-report-mismatch",
            ))
        if code != 0 and not failures:
            failures.append(failure(
                name="pytest::subprocess-exit",
                detail=f"pytest exited {code} without a failing/error test record",
                signature="pytest-subprocess-exit",
            ))
        status = "pass" if code == 0 and not contradictory else "fail"
    stamp_signatures(failures, "unit", hints={"framework": "pytest", "project_root": str(project_root)})
    return {
        "name": "pytest",
        "status": status,
        "summary": summary,
        "raw_returncode": code,
        "failures": failures,
        "raw_stdout": out,
        "raw_stderr": err,
        "executed": sum(counts.values()),
        "passed": counts["passed"],
        "failed": counts["failed"] + counts["xpassed"],
        "errors": counts["errors"],
        "skipped": counts["skipped"],
        "structured_receipt": structured_receipt,
    }


def run_raw_python_unit_tests(test_files: list[Path], project_root: Path) -> dict:
    """Fallback: run each tests/test_*.py file as `python tests/test_X.py`. A
    pytest-style file (no __main__ guard) executes nothing when run directly, so it
    must NOT be counted as a pass — that silent false-green is what this guards
    against. Any such file makes the gate report ERROR (pytest not detected)."""
    python = sys.executable
    failures: list[dict] = []
    passed = 0
    non_runnable: list[str] = []
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    for tf in test_files:
        rel = tf.relative_to(project_root)
        if not _is_runnable_script(tf):
            non_runnable.append(str(rel))
            continue
        code, out, err = run_subprocess([python, str(rel)], cwd=project_root, timeout=180,
                                    env=_sealed_env())
        out_chunks.append(f"# {rel}\n{out}")
        err_chunks.append(f"# {rel}\n{err}")
        if code == 0:
            passed += 1
        else:
            failures.append(
                failure(
                    name=str(rel),
                    detail=f"exit code {code}",
                    location=str(rel),
                    artifact=str(rel),
                    signature="raw-script-failure",
                )
            )
    if non_runnable:
        failures.append(
            failure(
                name="raw-script-misconfig",
                detail=("pytest-style test file(s) with no __main__ entrypoint can't run in raw-script "
                        "mode and were NOT executed: " + ", ".join(non_runnable) + ". pytest was not "
                        "detected — install pytest and add a project-root pytest.ini (or a "
                        "[tool.pytest.ini_options] block in pyproject.toml). Refusing to report green "
                        "without running them."),
                signature="raw-script-not-runnable",
            )
        )
    runnable_total = len(test_files) - len(non_runnable)
    status = "error" if non_runnable else ("pass" if not failures else "fail")
    summary = f"raw-script: {passed}/{runnable_total} runnable passed"
    if non_runnable:
        summary += f"; {len(non_runnable)} non-runnable pytest file(s) — gate ERROR (pytest not detected)"
    stamp_signatures(failures, "unit", hints={"framework": "raw-script", "project_root": str(project_root)})
    return {
        "name": "raw-script-python",
        "status": status,
        "summary": summary,
        "failures": failures,
        "raw_stdout": "\n\n".join(out_chunks),
        "raw_stderr": "\n\n".join(err_chunks),
    }


# ---------------------------------------------------------------------------
# JS runners
# ---------------------------------------------------------------------------

def _jest_style_counts(data: object, runner: str) -> dict[str, int]:
    if not isinstance(data, dict) or not isinstance(data.get("testResults"), list):
        raise ValueError(f"{runner} JSON is missing testResults")
    declared_names = {
        "executed": "numTotalTests",
        "passed": "numPassedTests",
        "failed": "numFailedTests",
        "pending": "numPendingTests",
        "todo": "numTodoTests",
    }
    declared: dict[str, int] = {}
    for key, source in declared_names.items():
        value = data.get(source, 0 if key in {"pending", "todo"} else None)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"{runner} JSON has invalid {source}")
        declared[key] = value
    if declared["executed"] <= 0:
        raise ValueError(f"{runner} JSON has no executed tests")
    if (
        declared["passed"]
        + declared["failed"]
        + declared["pending"]
        + declared["todo"]
        != declared["executed"]
    ):
        raise ValueError(f"{runner} JSON summary counters are incoherent")

    observed = {"passed": 0, "failed": 0, "pending": 0, "todo": 0}
    assertion_total = 0
    for file_result in data["testResults"]:
        assertions = (
            file_result.get("assertionResults")
            if isinstance(file_result, dict) else None
        )
        if not isinstance(assertions, list):
            raise ValueError(f"{runner} JSON contains a malformed file result")
        for assertion in assertions:
            if not isinstance(assertion, dict):
                raise ValueError(f"{runner} JSON contains a malformed assertion")
            status = assertion.get("status")
            if status == "passed":
                observed["passed"] += 1
            elif status == "failed":
                observed["failed"] += 1
            elif status in {"pending", "skipped", "disabled"}:
                observed["pending"] += 1
            elif status == "todo":
                observed["todo"] += 1
            else:
                raise ValueError(f"{runner} JSON has unknown assertion status: {status!r}")
            assertion_total += 1
    if assertion_total != declared["executed"]:
        raise ValueError(f"{runner} JSON assertion count does not match summary")
    if observed != {key: declared[key] for key in observed}:
        raise ValueError(f"{runner} JSON assertion outcomes do not match summary")
    return {
        "executed": declared["executed"],
        "passed": declared["passed"],
        "failed": declared["failed"],
        "errors": 0,
        "skipped": declared["pending"] + declared["todo"],
    }

def run_vitest(project_root: Path, gate_dir: Path) -> dict:
    npx = which("npx")
    if not npx:
        return {"name": "vitest", "status": "skip", "summary": "npx not on PATH"}
    output_file = gate_dir / "vitest.json"
    output_file.unlink(missing_ok=True)
    args = [npx, "--no-install", "vitest", "run", "--reporter=json", f"--outputFile={output_file}"]
    code, out, err = run_subprocess(args, cwd=project_root, timeout=600, env=_sealed_env())
    failures: list[dict] = []
    summary = ""
    json_ok = False
    counts = {"executed": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    structured_receipt = None
    if output_file.exists():
        try:
            data = read_json(output_file)
            counts = _jest_style_counts(data, "Vitest")
            json_ok = True
            for f in data.get("testResults", []) or data.get("files", []) or []:
                for assertion in (f.get("assertionResults") or []):
                    if assertion.get("status") == "failed":
                        failures.append(
                            failure(
                                name=assertion.get("fullName") or assertion.get("title") or "vitest test",
                                detail="\n".join(assertion.get("failureMessages") or []) or "failed",
                                location=f.get("name"),
                                signature="vitest-failure",
                            )
                        )
            structured_receipt = {
                "type": "vitest-json-report",
                "path": str(output_file.resolve()),
                "sha256": hashlib.sha256(output_file.read_bytes()).hexdigest(),
                "records": counts["executed"],
            }
            summary = (
                f"{counts['passed']} passed, {counts['failed']} failed, "
                f"{counts['skipped']} skipped"
            )
        except Exception:
            summary = f"vitest exit={code} (json unparseable)"
    else:
        summary = f"vitest exit={code} (no JSON output)"
    if not json_ok:
        status = "error"
        failures.append(failure(
            name="vitest::structured-evidence",
            detail="Vitest did not produce a fresh non-hollow JSON report",
            signature="vitest-structured-evidence",
        ))
    else:
        status = "pass" if code == 0 and not failures else "fail"
        if code != 0 and not failures:
            failures.append(failure(
                name="vitest::subprocess-exit",
                detail=f"Vitest exited {code} without a failed assertion record",
                signature="vitest-subprocess-exit",
            ))
            status = "fail"
    stamp_signatures(failures, "unit", hints={"framework": "vitest", "project_root": str(project_root)})
    return {
        "name": "vitest",
        "status": status,
        "summary": summary,
        "raw_returncode": code,
        "failures": failures,
        "raw_stdout": out,
        "raw_stderr": err,
        **counts,
        "structured_receipt": structured_receipt,
    }


def run_jest(project_root: Path, gate_dir: Path) -> dict:
    npx = which("npx")
    if not npx:
        return {"name": "jest", "status": "skip", "summary": "npx not on PATH"}
    output_file = gate_dir / "jest.json"
    output_file.unlink(missing_ok=True)
    args = [npx, "--no-install", "jest", "--json", f"--outputFile={output_file}"]
    code, out, err = run_subprocess(args, cwd=project_root, timeout=600, env=_sealed_env())
    failures: list[dict] = []
    summary = ""
    json_ok = False
    counts = {"executed": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    structured_receipt = None
    if output_file.exists():
        try:
            data = read_json(output_file)
            counts = _jest_style_counts(data, "Jest")
            json_ok = True
            for r in data.get("testResults", []):
                for assertion in r.get("assertionResults", []):
                    if assertion.get("status") == "failed":
                        failures.append(
                            failure(
                                name=assertion.get("fullName") or assertion.get("title") or "jest test",
                                detail="\n".join(assertion.get("failureMessages") or []) or "failed",
                                location=r.get("name"),
                                signature="jest-failure",
                            )
                        )
            structured_receipt = {
                "type": "jest-json-report",
                "path": str(output_file.resolve()),
                "sha256": hashlib.sha256(output_file.read_bytes()).hexdigest(),
                "records": counts["executed"],
            }
            summary = (
                f"{counts['passed']} passed, {counts['failed']} failed, "
                f"{counts['skipped']} skipped"
            )
        except Exception:
            summary = f"jest exit={code} (json unparseable)"
    else:
        summary = f"jest exit={code} (no JSON output)"
    if not json_ok:
        status = "error"
        failures.append(failure(
            name="jest::structured-evidence",
            detail="Jest did not produce a fresh non-hollow JSON report",
            signature="jest-structured-evidence",
        ))
    else:
        status = "pass" if code == 0 and not failures else "fail"
        if code != 0 and not failures:
            failures.append(failure(
                name="jest::subprocess-exit",
                detail=f"Jest exited {code} without a failed assertion record",
                signature="jest-subprocess-exit",
            ))
            status = "fail"
    stamp_signatures(failures, "unit", hints={"framework": "jest", "project_root": str(project_root)})
    return {
        "name": "jest",
        "status": status,
        "summary": summary,
        "raw_returncode": code,
        "failures": failures,
        "raw_stdout": out,
        "raw_stderr": err,
        **counts,
        "structured_receipt": structured_receipt,
    }


def run_node_test(project_root: Path, gate_dir: Path) -> dict:
    """node:test via the package's own `npm test`.

    node's runner speaks TAP, not JSON, so the failures are read off the TAP stream:
    `not ok <n> - <name>` lines for the individual failures and the trailing
    `# pass N` / `# fail N` plan for the counts. Reading the counts from the plan rather
    than by tallying `ok` lines matters — node emits a line per subtest AND per file, so
    tallying double-counts.
    """
    npm = which("npm")
    if not npm:
        return {"name": "node-test", "status": "skip", "summary": "npm not on PATH"}
    code, out, err = run_subprocess(
        [npm, "test", "--silent"], cwd=project_root, timeout=600, env=_sealed_env()
    )
    stream = f"{out}\n{err}"

    failures: list[dict] = []
    for line in stream.splitlines():
        m = re.match(r"^\s*not ok\s+\d+\s*-?\s*(.*)$", line)
        if m:
            name = m.group(1).strip() or "node:test failure"
            # A parent suite restates its child's failure, so keep the first mention of a
            # name and let the child carry it. Otherwise one broken assertion is reported
            # once per nesting level and the circuit breaker trips on a single bug.
            if any(f.get("name") == name for f in failures):
                continue
            failures.append(
                failure(
                    name=name,
                    detail="failed",
                    location=str(project_root),
                    signature="node-test-failure",
                )
            )

    tests = re.search(r"^#\s*tests\s+(\d+)", stream, re.M)
    passed = re.search(r"^#\s*pass\s+(\d+)", stream, re.M)
    failed = re.search(r"^#\s*fail\s+(\d+)", stream, re.M)
    skipped = re.search(r"^#\s*skipped\s+(\d+)", stream, re.M)
    todo = re.search(r"^#\s*todo\s+(\d+)", stream, re.M)
    plan_ok = bool(
        tests and int(tests.group(1)) > 0 and passed and failed
    )
    if plan_ok:
        total = int(tests.group(1))
        np_, nf = int(passed.group(1)) if passed else 0, int(failed.group(1)) if failed else 0
        ns = int(skipped.group(1)) if skipped else 0
        nt = int(todo.group(1)) if todo else 0
        if np_ + nf + ns + nt != total:
            plan_ok = False
        summary = f"{np_} passed, {nf} failed, {ns} skipped, {nt} todo"
    else:
        # No TAP plan means the runner never got going (a syntax error in a test file, a
        # missing binary). That is not a green with zero tests — say so, and let the
        # controller's hollow-pass rule see an empty receipt.
        summary = f"node:test exit={code} (no TAP plan in output)"

    if not plan_ok:
        status = "error"
        failures.append(failure(
            name="node-test::tap-evidence",
            detail="node:test did not produce a positive TAP test plan",
            signature="node-test-tap-evidence",
        ))
    else:
        status = "pass" if code == 0 and not failures else "fail"
        if code != 0 and not failures:
            failures.append(failure(
                name="node-test::subprocess-exit",
                detail=f"node:test exited {code} without a failed TAP record",
                signature="node-test-subprocess-exit",
            ))
            status = "fail"
    stamp_signatures(failures, "unit", hints={"framework": "node-test", "project_root": str(project_root)})
    return {
        "name": "node-test",
        "status": status,
        "summary": summary,
        "raw_returncode": code,
        "failures": failures,
        "raw_stdout": out,
        "raw_stderr": err,
        "executed": total if plan_ok else 0,
        "passed": np_ if plan_ok else 0,
        "failed": nf if plan_ok else 0,
        "errors": 0,
        "skipped": ns + nt if plan_ok else 0,
    }


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

def _parse_counts(s: str) -> tuple[int, int, int, int]:
    """(collected, passed, failed, errors) parsed from a tool's summary string.
    The summary formats are produced by the run_* helpers in this module."""
    rp = re.search(r"(\d+)/(\d+)\s+runnable passed", s)
    if rp:
        p, total = int(rp.group(1)), int(rp.group(2))
        return total, p, total - p, 0
    p = re.search(r"(\d+)\s+passed", s)
    f = re.search(r"(\d+)\s+failed", s)
    e = re.search(r"(\d+)\s+error", s)
    passed = int(p.group(1)) if p else 0
    failed = int(f.group(1)) if f else 0
    errors = int(e.group(1)) if e else 0
    return passed + failed + errors, passed, failed, errors


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project-root", default=".")
    ap.add_argument("--evidence-dir", required=True)
    args = ap.parse_args()

    project_root = Path(args.project_root).resolve()
    evidence = Path(args.evidence_dir).resolve()
    gate_dir = evidence / GATE_NAME
    gate_dir.mkdir(parents=True, exist_ok=True)

    plan_path = evidence / "plan.json"
    if not plan_path.exists():
        result = gate_result(
            GATE_NAME, "error",
            start_time=iso_now(), end_time=iso_now(), duration_s=0.0,
            summary="plan.json missing — classify_diff.py did not run",
        )
        write_json(gate_dir / "report.json", result)
        return 1
    plan = read_json(plan_path)

    applicability = plan["gate_applicability"][GATE_NAME]
    if not applicability["run"]:
        with Stopwatch() as sw:
            pass
        result = gate_result(
            GATE_NAME, "skip",
            start_time=sw.start_iso, end_time=sw.end_iso, duration_s=sw.duration_s,
            summary=f"skipped: {applicability['skip_reason']}",
            skip_reason=applicability["skip_reason"],
        )
        write_json(gate_dir / "report.json", result)
        write_logs(gate_dir, "", "")
        return 0

    tools: list[dict] = []
    failures_agg: list[dict] = []
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    with Stopwatch() as sw:
        # Python branch
        if plan["stack"]["has_python"]:
            unit_files = discover_python_unit_tests(project_root)
            if has_pytest_config(project_root) and unit_files:
                rec = run_pytest(project_root, gate_dir)
                tools.append({k: v for k, v in rec.items() if k not in ("raw_stdout", "raw_stderr", "failures")})
                stdout_chunks.append(f"# pytest\n{rec.get('raw_stdout', '')}")
                stderr_chunks.append(f"# pytest\n{rec.get('raw_stderr', '')}")
                failures_agg.extend(rec.get("failures", []))
            elif unit_files:
                rec = run_raw_python_unit_tests(unit_files, project_root)
                tools.append({k: v for k, v in rec.items() if k not in ("raw_stdout", "raw_stderr", "failures")})
                stdout_chunks.append(f"# raw-script python unit\n{rec.get('raw_stdout', '')}")
                stderr_chunks.append(f"# raw-script python unit\n{rec.get('raw_stderr', '')}")
                failures_agg.extend(rec.get("failures", []))
            else:
                tools.append({"name": "python-unit", "status": "skip", "summary": "no non-playwright Python tests found"})

        # JS branch
        if plan["stack"]["has_js"] or plan["stack"]["has_ts"]:
            js_unit_files = discover_js_unit_tests(project_root)
            runner = detect_js_runner(project_root)
            if runner == "vitest":
                rec = run_vitest(project_root, gate_dir)
            elif runner == "jest":
                rec = run_jest(project_root, gate_dir)
            elif runner == "node-test":
                rec = run_node_test(project_root, gate_dir)
            else:
                rec = None
            if rec:
                if rec.get("status") == "skip" and runner:
                    detail = (
                        f"{runner} is configured for the detected JS unit stack "
                        "but its executable is unavailable"
                    )
                    rec = {
                        **rec,
                        "status": "error",
                        "summary": detail,
                        "failures": [failure(
                            name=f"{runner}::runner-missing",
                            detail=detail,
                            signature=f"{runner}-runner-missing",
                        )],
                    }
                tools.append({k: v for k, v in rec.items() if k not in ("raw_stdout", "raw_stderr", "failures")})
                stdout_chunks.append(f"# {rec['name']}\n{rec.get('raw_stdout', '')}")
                stderr_chunks.append(f"# {rec['name']}\n{rec.get('raw_stderr', '')}")
                failures_agg.extend(rec.get("failures", []))
            elif js_unit_files:
                detail = (
                    "JS unit test files were detected but package.json exposes no "
                    "supported Vitest/Jest/node:test runner: "
                    + ", ".join(
                        path.relative_to(project_root).as_posix()
                        for path in js_unit_files
                    )
                )
                tools.append({
                    "name": "js-unit",
                    "status": "error",
                    "summary": detail,
                })
                failures_agg.append(failure(
                    name="js-unit::runner-missing",
                    detail=detail,
                    signature="js-unit-runner-missing",
                ))
            else:
                tools.append({
                    "name": "js-unit",
                    "status": "skip",
                    "summary": "no JS unit suite and no vitest/jest/node:test runner in package.json",
                })

    errored = [t for t in tools if t.get("status") == "error"]
    ran = [t for t in tools if t.get("status") in ("pass", "fail")]
    if errored:
        # Misconfiguration (e.g. pytest not detected -> raw-script can't run the
        # tests) is surfaced as error, NEVER a silent pass/skip.
        status = "error"
        summary = "; ".join(f"{t['name']}: {t.get('summary', '')}" for t in errored)
        skip_reason = None
    elif not ran:
        status = "skip"
        summary = "no unit test runners available — install pytest/vitest/jest"
        skip_reason = "no unit test infrastructure detected"
    else:
        any_fail = any(t.get("status") == "fail" for t in ran)
        status = "fail" if any_fail else "pass"
        summary = "; ".join(f"{t['name']}: {t.get('summary', '')}" for t in ran)
        skip_reason = None

    write_logs(gate_dir, "\n\n".join(stdout_chunks), "\n\n".join(stderr_chunks))

    # Structured receipt so the controller can verify this pass isn't hollow
    # (collected > 0 and passed == collected) instead of trusting the exit code.
    collected = passed = failed = errors = skipped = 0
    for t in ran:
        if isinstance(t.get("executed"), int):
            c = t["executed"]
            p = int(t.get("passed") or 0)
            f = int(t.get("failed") or 0)
            e = int(t.get("errors") or 0)
            s = int(t.get("skipped") or 0)
        else:
            c, p, f, e = _parse_counts(t.get("summary", ""))
            s = 0
        collected += c
        passed += p
        failed += f
        errors += e
        skipped += s

    nested_receipts = [
        tool["structured_receipt"]
        for tool in tools
        if isinstance(tool.get("structured_receipt"), dict)
    ]
    result = gate_result(
        GATE_NAME, status,
        start_time=sw.start_iso, end_time=sw.end_iso, duration_s=sw.duration_s,
        summary=summary,
        artifacts=[str(gate_dir / "stdout.log"), str(gate_dir / "stderr.log")],
        failures=failures_agg,
        skip_reason=skip_reason,
        tools=tools,
        extra={
            "collected": collected,
            "passed": passed,
            "failed": failed,
            "errors": errors,
            "skipped": skipped,
            "nested_receipts": nested_receipts,
        },
    )
    write_json(gate_dir / "report.json", result)

    return 0 if status in ("pass", "skip") else 1


if __name__ == "__main__":
    raise SystemExit(main())
