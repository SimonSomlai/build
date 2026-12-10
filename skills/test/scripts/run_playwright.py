"""
Playwright gate: e2e tests for both stacks.

Supports three patterns:
  1. JS Playwright (`playwright.config.{ts,js}` + `npx playwright test`)
  2. pytest-playwright (`pytest tests/`)
  3. Raw-script Python (`python tests/test_X.py` for files that import playwright)

Server precondition:
  Phase 1 does not auto-start servers. The script reads BASE_URL from env,
  then tries `playwright.config.*`, then tries grepping test files. If the
  resolved URL is unreachable, the gate fails with `server-not-running`.

Outputs:
  {evidence_dir}/playwright/report.json
  {evidence_dir}/playwright/stdout.log
  {evidence_dir}/playwright/stderr.log
  {evidence_dir}/playwright/screenshots/  (copied from tests/screenshots)
  {evidence_dir}/playwright/traces/       (if playwright-native)
  {evidence_dir}/playwright/videos/       (if playwright-native)
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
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
from run_unit import _sealed_env  # noqa: E402


GATE_NAME = "playwright"
PYTEST_TRANSIENT_IGNORE_ARGS = (
    "--ignore-glob=**/_evidence/**",
    "--ignore-glob=**/_diffs/**",
    "--ignore-glob=**/_snapshots_tmp/**",
)

_PLAYWRIGHT_IMPORT_RE = re.compile(r"^\s*(from\s+playwright|import\s+playwright)", re.MULTILINE)
_PLAYWRIGHT_FIXTURE_RE = re.compile(
    r"def\s+test\w*\s*\([^)]*\b(page|browser|browser_context|context|"
    r"playwright|live_server)\b",
    re.MULTILINE,
)
_MAIN_GUARD_RE = re.compile(r"""if\s+__name__\s*==\s*['"]__main__['"]""")


def _is_runnable_script(path: Path) -> bool:
    """A file is runnable as `python file.py` only if it has a __main__ guard.
    A pytest-style module (def test_*, fixtures) without one does NOTHING when
    executed directly, so raw-script mode must NOT count it as a pass."""
    try:
        return bool(_MAIN_GUARD_RE.search(path.read_text(errors="ignore")))
    except Exception:
        return False
_BASE_URL_RE = re.compile(r"""BASE_URL\s*=\s*["'](?P<url>https?://[^"']+)["']""")
_CONFIG_BASE_URL_RE = re.compile(r"""baseURL\s*:\s*["'](?P<url>https?://[^"']+)["']""")


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

def has_playwright_config(project_root: Path) -> Path | None:
    for name in ("playwright.config.ts", "playwright.config.js", "playwright.config.mjs"):
        p = project_root / name
        if p.exists():
            return p
    return None


def imports_playwright(path: Path) -> bool:
    try:
        content = path.read_text(errors="ignore")
        return bool(
            _PLAYWRIGHT_IMPORT_RE.search(content)
            or _PLAYWRIGHT_FIXTURE_RE.search(content)
        )
    except Exception:
        return False


def discover_python_playwright_tests(project_root: Path) -> list[Path]:
    """Non-visual Python browser tests; ``run_visual`` owns visual specs."""
    found: list[Path] = []
    for d in [project_root / "tests", project_root / "test"]:
        if not d.exists():
            continue
        for pattern in ("test_*.py", "iterate_*.py", "snap_*.py", "*_test.py"):
            for path in d.rglob(pattern):
                # Never the evidence-bundle copies (the integrity baseline lives
                # under tests/_evidence/ and would be discovered + double-run).
                if {"_evidence", "_diffs", "_snapshots_tmp"} & set(path.parts):
                    continue
                try:
                    rel_parts = path.relative_to(project_root).parts
                except ValueError:
                    continue
                if len(rel_parts) >= 2 and rel_parts[:2] in {
                    ("tests", "visual"), ("test", "visual")
                }:
                    continue
                if imports_playwright(path):
                    found.append(path)
    # Deduplicate while preserving order
    seen: set[str] = set()
    out: list[Path] = []
    for p in found:
        s = str(p)
        if s not in seen:
            seen.add(s)
            out.append(p)
    return out


def has_pytest_playwright_config(project_root: Path) -> bool:
    """True when pytest-playwright is usable here: the plugin is installed, OR a
    conftest (project root or anywhere under tests/) mentions playwright, OR it's
    declared in requirements/pyproject. The installed-plugin check is the reliable
    one — a conftest in tests/ (not project root) used to be missed, which silently
    dropped the gate into raw-script mode and faked a green."""
    if importlib.util.find_spec("pytest_playwright") is not None:
        return True
    conftests = [project_root / "conftest.py"]
    for d in (project_root / "tests", project_root / "test"):
        if d.exists():
            conftests.extend(p for p in d.rglob("conftest.py") if "_evidence" not in p.parts)
    for cf in conftests:
        try:
            if cf.exists() and "playwright" in cf.read_text(errors="ignore"):
                return True
        except Exception:
            pass
    for f in [project_root / "requirements.txt", project_root / "pyproject.toml"]:
        if f.exists():
            try:
                if "pytest-playwright" in f.read_text():
                    return True
            except Exception:
                pass
    return False


# ---------------------------------------------------------------------------
# BaseURL resolution + reachability
# ---------------------------------------------------------------------------

def resolve_base_url(project_root: Path, test_files: list[Path]) -> str | None:
    # 1. Env var
    if "BASE_URL" in os.environ:
        # Present-empty is an explicit prohibition on reviving a config/test
        # literal that might name a live service.  This semantic is safe for
        # direct runner use too, not only under the Phase-2 controller.
        return os.environ.get("BASE_URL") or None
    # 2. playwright.config.*
    cfg = has_playwright_config(project_root)
    if cfg:
        try:
            m = _CONFIG_BASE_URL_RE.search(cfg.read_text(errors="ignore"))
            if m:
                return m.group("url")
        except Exception:
            pass
    # 3. Grep test files for BASE_URL constant
    for tf in test_files:
        try:
            m = _BASE_URL_RE.search(tf.read_text(errors="ignore"))
            if m:
                return m.group("url")
        except Exception:
            continue
    return None


def _loopback_url_problem(url: str) -> str | None:
    if not isinstance(url, str) or not url or "\\" in url:
        return "URL is empty or contains a backslash"
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        return f"URL authority is invalid: {exc}"
    if parsed.scheme not in {"http", "https"}:
        return "URL scheme must be http or https"
    if parsed.username is not None or parsed.password is not None:
        return "URL credentials are forbidden"
    if parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        return "URL host must be loopback"
    canonical_host = "[::1]" if parsed.hostname == "::1" else parsed.hostname
    allowed_authorities = {canonical_host}
    if port is not None:
        allowed_authorities.add(f"{canonical_host}:{port}")
    if parsed.netloc.lower() not in allowed_authorities:
        return "URL authority is not canonical"
    if port is not None and not (1 <= port <= 65535):
        return "URL port is invalid"
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def is_reachable(url: str, timeout: float = 3.0) -> tuple[bool, str]:
    problem = _loopback_url_problem(url)
    if problem:
        return False, problem
    try:
        req = urllib.request.Request(url, method="GET")
        opener = urllib.request.build_opener(_NoRedirect)
        with opener.open(req, timeout=timeout) as resp:
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        # Redirects are deliberately not followed; all HTTP responses still
        # prove the loopback process is listening without contacting Location.
        return True, f"HTTP {e.code}"
    except urllib.error.URLError as e:
        return False, f"URLError: {e.reason}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _playwright_env(base_url: str | None = None) -> dict[str, str]:
    env = _sealed_env()
    if base_url:
        problem = _loopback_url_problem(base_url)
        if problem:
            raise ValueError(f"unsafe Playwright BASE_URL: {problem}")
        env["BASE_URL"] = base_url
    return env


# ---------------------------------------------------------------------------
# Runners
# ---------------------------------------------------------------------------

def _js_e2e_targets(project_root: Path) -> list[str]:
    targets: list[str] = []
    for root_name in ("tests", "test"):
        test_root = project_root / root_name
        if not test_root.is_dir():
            continue
        for pattern in ("*.spec.ts", "*.spec.js", "*.test.ts", "*.test.js"):
            for path in test_root.rglob(pattern):
                rel = path.relative_to(project_root)
                if {"visual", "_evidence", "_diffs", "_snapshots_tmp"} & set(rel.parts):
                    continue
                targets.append(rel.as_posix())
    return sorted(set(targets))


def run_npx_playwright(
    project_root: Path, gate_dir: Path, base_url: str | None = None
) -> dict:
    gate_dir.mkdir(parents=True, exist_ok=True)
    json_report = gate_dir / "results.json"
    json_report.unlink(missing_ok=True)
    targets = _js_e2e_targets(project_root)
    if not targets:
        return {
            "name": "playwright-js",
            "status": "skip",
            "summary": "no non-visual JS Playwright specs found; visual specs belong to visual gate",
        }
    npx = which("npx")
    if not npx:
        return {
            "name": "playwright-js",
            "status": "error",
            "summary": "JS Playwright specs were detected but npx is not on PATH",
            "failures": [failure(
                name="playwright-js::runner-missing",
                detail="JS Playwright specs were detected but npx is not on PATH",
                signature="playwright-js-runner-missing",
            )],
            "executed": 0,
            "passed": 0,
            "failed": 0,
            "skipped": 0,
        }
    output_dir = gate_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    # --screenshot/--video were removed from the playwright CLI (config-only options
    # since ~1.5x); --trace remains a valid CLI flag. Screenshot/video behaviour comes
    # from the project's playwright.config use{} block.
    args = [
        npx, "--no-install", "playwright", "test",
        "--reporter=json",
        f"--output={output_dir}",
        "--trace=retain-on-failure",
        *targets,
    ]
    env = {
        **_playwright_env(base_url),
        "PLAYWRIGHT_JSON_OUTPUT_NAME": str(json_report),
    }
    code, out, err = run_subprocess(args, cwd=project_root, timeout=900, env=env)
    failures: list[dict] = []
    tally = {"passed": 0, "skipped": 0, "failed": 0, "other": 0}
    summary = ""
    json_ok = False

    def walk(suite: dict) -> None:
        """Playwright NESTS suites: a file-level suite holds child suites, one per
        `test.describe`, and the specs live in those. Walking only the top level found
        nothing in any project that groups its tests — the gate reported `fail` with
        `0 failure(s)` and handed the fixer an empty list, which is worse than a red gate
        because it looks like a flake. Recurse."""
        if not isinstance(suite, dict):
            raise ValueError("Playwright suites contains a non-object entry")
        specs = suite.get("specs", []) or []
        children = suite.get("suites", []) or []
        if not isinstance(specs, list) or not isinstance(children, list):
            raise ValueError("Playwright suite has malformed specs/suites")
        for spec in specs:
            if not isinstance(spec, dict) or not isinstance(spec.get("tests", []) or [], list):
                raise ValueError("Playwright suite has a malformed spec")
            for t in spec.get("tests", []) or []:
                if not isinstance(t, dict) or not isinstance(t.get("results", []) or [], list):
                    raise ValueError("Playwright spec has a malformed test")
                for r in t.get("results", []) or []:
                    if not isinstance(r, dict):
                        raise ValueError("Playwright test has a malformed result")
                    st = r.get("status")
                    if st in ("passed", "skipped"):
                        tally[st] += 1
                        continue
                    if st in {"failed", "timedOut", "interrupted"}:
                        tally["failed"] += 1
                    else:
                        tally["other"] += 1
                    attachments = r.get("attachments") or []
                    arts = [a.get("path") for a in attachments if a.get("path")]
                    failures.append(
                        failure(
                            name=spec.get("title") or "playwright spec",
                            detail=(r.get("error") or {}).get("message") or "failed",
                            location=spec.get("file"),
                            artifact=arts[0] if arts else None,
                            signature="playwright-failure",
                        )
                    )
        for child in children:
            walk(child)

    try:
        if json_report.exists():
            data = read_json(json_report)
            if not isinstance(data, dict) or not isinstance(data.get("suites"), list):
                raise ValueError("Playwright JSON is missing its suites array")
            for suite in data.get("suites", []):
                walk(suite)
            json_ok = True
        # The counts go in the summary so a non-zero exit with an empty failure list is
        # legible as the parser problem it is, rather than reading as a mystery.
        executed = sum(tally.values())
        summary = (
            f"{tally['failed']} failed; {tally['passed']} passed, "
            f"{tally['skipped']} skipped, {tally['other']} unknown"
        )
    except Exception:
        json_ok = False
        tally = {"passed": 0, "skipped": 0, "failed": 0, "other": 0}
        failures = []
        summary = f"playwright exit={code} (json unparseable)"
    executed = sum(tally.values())
    report_records = executed
    if json_ok and code != 0 and not failures:
        tally["failed"] += 1
        executed += 1
        failures.append(
            failure(
                name="playwright-js::subprocess-exit",
                detail=f"Playwright exited {code} despite having no failed result record",
                signature="playwright-js-subprocess-exit",
            )
        )
    if not json_ok or executed <= 0 or tally["other"]:
        status = "error"
        failures.append(
            failure(
                name="playwright-js::structured-evidence",
                detail=(
                    "Playwright did not produce a fresh non-hollow coherent results.json"
                ),
                signature="playwright-js-structured-evidence",
            )
        )
    else:
        status = "pass" if code == 0 and not failures and not tally["failed"] else "fail"
    structured_receipt = (
        {
            "type": "playwright-json-report",
            "path": str(json_report.resolve()),
            "sha256": hashlib.sha256(json_report.read_bytes()).hexdigest(),
            "records": report_records,
        }
        if json_ok else None
    )
    stamp_signatures(failures, "playwright", hints={"runner": "playwright-test", "project_root": str(project_root)})
    return {
        "name": "playwright-js",
        "status": status,
        "summary": summary,
        "raw_returncode": code,
        "failures": failures,
        "raw_stdout": out,
        "raw_stderr": err,
        "executed": executed,
        "passed": tally["passed"],
        "failed": tally["failed"],
        "skipped": tally["skipped"],
        "structured_receipt": structured_receipt,
    }


def browser_test_targets(project_root: Path,
                         pw_tests: list[Path] | None = None) -> list[str]:
    """The narrowest pytest paths that still collect every browser test.

    Passing no path re-runs the WHOLE tree, so this gate paid for the unit
    suite a second time (~760s measured on one app, 2026-08-18) and started
    timing out with no failing test named. Scoping to the browser directories
    cuts that without narrowing coverage.

    DIRECTORIES, never the discovered files: a browser test need not import
    playwright itself. `tests/e2e/test_csp_clean_e2e.py` takes the `browser`
    and `live_server` fixtures from its conftest and names playwright nowhere,
    so a file-level scope would silently drop it — the exact false-green this
    module already guards against elsewhere. Any playwright test living
    OUTSIDE those directories is added back by name, and a project with no
    browser directory at all runs the exact discovered browser files rather
    than falling back to the whole tree (which would re-admit visual specs).
    """
    dirs = [d for d in ("tests/e2e", "test/e2e")
            if (project_root / d).is_dir()]
    if not dirs:
        return sorted(
            path.relative_to(project_root).as_posix()
            for path in (pw_tests or [])
        )
    covered = [project_root / d for d in dirs]
    strays = sorted(
        path.relative_to(project_root).as_posix()
        for path in (pw_tests or [])
        if not any(parent in path.parents for parent in covered)
    )
    return dirs + strays


def run_pytest_playwright(project_root: Path, gate_dir: Path,
                          pw_tests: list[Path] | None = None,
                          base_url: str | None = None) -> dict:
    gate_dir.mkdir(parents=True, exist_ok=True)
    json_report = gate_dir / "pytest.json"
    json_report.unlink(missing_ok=True)
    targets = browser_test_targets(project_root, pw_tests)
    pytest = which("pytest")
    if not pytest:
        return {
            "name": "pytest-playwright",
            "status": "error",
            "summary": "Python Playwright tests were detected but pytest is not on PATH",
            "failures": [failure(
                name="pytest-playwright::runner-missing",
                detail="Python Playwright tests were detected but pytest is not on PATH",
                signature="pytest-playwright-runner-missing",
            )],
            "executed": 0,
            "passed": 0,
            "failed": 0,
            "skipped": 0,
        }
    args = [
        pytest, "-q", "--tb=short", "--ignore=tests/_evidence",
        *PYTEST_TRANSIENT_IGNORE_ARGS,
        "--json-report", f"--json-report-file={json_report}",
        "--tracing=retain-on-failure",
        "--screenshot=only-on-failure",
        "--video=retain-on-failure",
        *targets,
    ]
    # 1800s, raised from 900s on 2026-08-18 when this runner still re-ran the whole
    # tree. The scoping above removes that duplication at its cause, so the cap is
    # now headroom rather than the thing holding a too-slow gate together. A cap this
    # gate cannot meet reads as a test failure with no failing test, which is the
    # most expensive kind of red to chase.
    code, out, err = run_subprocess(
        args, cwd=project_root, timeout=1800, env=_playwright_env(base_url)
    )
    failures: list[dict] = []
    summary = ""
    json_ok = False
    counts = {"passed": 0, "failed": 0, "skipped": 0, "other": 0}
    if json_report.exists():
        try:
            data = read_json(json_report)
            if not isinstance(data, dict) or not isinstance(data.get("tests"), list):
                raise ValueError("pytest JSON is missing its tests array")
            if not data["tests"]:
                raise ValueError("pytest JSON has no executed browser tests")
            for t in data.get("tests", []):
                if not isinstance(t, dict) or not t.get("nodeid"):
                    raise ValueError("pytest JSON contains an invalid test record")
                outcome = t.get("outcome")
                if outcome == "passed":
                    counts["passed"] += 1
                elif outcome in {"skipped", "xfailed"}:
                    counts["skipped"] += 1
                elif outcome in ("failed", "error", "xpassed"):
                    counts["failed"] += 1
                    failures.append(
                        failure(
                            name=t.get("nodeid") or "pytest test",
                            detail=(t.get("call") or {}).get("longrepr") or "failed",
                            location=t.get("nodeid"),
                            signature="pytest-playwright-failure",
                        )
                    )
                else:
                    counts["other"] += 1
            reported = data.get("summary")
            if not isinstance(reported, dict):
                raise ValueError("pytest JSON has no summary object")
            expected_total = len(data["tests"])
            if isinstance(reported.get("total"), int) and reported["total"] != expected_total:
                raise ValueError("pytest JSON total does not match browser test records")
            if isinstance(reported.get("passed"), int) and reported["passed"] != counts["passed"]:
                raise ValueError("pytest JSON passed count does not match browser records")
            if isinstance(reported.get("failed"), int) and reported["failed"] > counts["failed"]:
                raise ValueError("pytest JSON failed count exceeds browser failure records")
            json_ok = True
            summary = (
                f"{counts['passed']} passed, {counts['failed']} failed, "
                f"{counts['skipped']} skipped, {counts['other']} unknown"
            )
        except Exception:
            json_ok = False
            counts = {"passed": 0, "failed": 0, "skipped": 0, "other": 0}
            failures = []
            summary = f"pytest exit={code} (json unparseable)"
    else:
        summary = f"pytest exit={code} (no JSON — install pytest-json-report for structured output)"
    executed = sum(counts.values())
    report_records = executed
    if json_ok and code != 0 and not failures:
        counts["failed"] += 1
        executed += 1
        failures.append(
            failure(
                name="pytest-playwright::subprocess-exit",
                detail=f"pytest-playwright exited {code} despite having no failed test record",
                signature="pytest-playwright-subprocess-exit",
            )
        )
    if not json_ok or executed <= 0 or counts["other"]:
        failures.append(
            failure(
                name="pytest-playwright::structured-evidence",
                detail="pytest-playwright did not produce a fresh non-hollow coherent pytest.json",
                signature="pytest-playwright-structured-evidence",
            )
        )
        summary = "pytest-playwright did not produce a fresh parseable pytest.json"
        status = "error"
    else:
        status = "pass" if code == 0 and not failures and not counts["failed"] else "fail"
    structured_receipt = (
        {
            "type": "pytest-json-report",
            "path": str(json_report.resolve()),
            "sha256": hashlib.sha256(json_report.read_bytes()).hexdigest(),
            "records": report_records,
        }
        if json_ok else None
    )
    stamp_signatures(failures, "playwright", hints={"runner": "pytest-playwright", "project_root": str(project_root)})
    return {
        "name": "pytest-playwright",
        "status": status,
        "summary": summary,
        "raw_returncode": code,
        "failures": failures,
        "raw_stdout": out,
        "raw_stderr": err,
        "executed": executed,
        "passed": counts["passed"],
        "failed": counts["failed"],
        "skipped": counts["skipped"],
        "structured_receipt": structured_receipt,
    }


def run_raw_python_playwright(
    test_files: list[Path], project_root: Path, base_url: str | None = None
) -> dict:
    """Run each playwright-importing test file as `python tests/X.py`. A pytest-
    style file (no __main__ guard) does nothing when executed directly, so it must
    NOT be counted as a pass — that silent false-green is exactly what this guards
    against. If any such file is present, the gate reports ERROR (pytest-playwright
    wasn't detected) rather than a fake green."""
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
        code, out, err = run_subprocess(
            [python, str(rel)],
            cwd=project_root,
            timeout=600,
            env=_playwright_env(base_url),
        )
        out_chunks.append(f"# {rel}\n{out}")
        err_chunks.append(f"# {rel}\n{err}")
        if code == 0:
            passed += 1
        else:
            failures.append(
                failure(
                    name=str(rel),
                    detail=f"exit code {code} — see playwright/stdout.log",
                    location=str(rel),
                    signature="raw-playwright-failure",
                )
            )

    if non_runnable:
        failures.append(
            failure(
                name="raw-script-misconfig",
                detail=("pytest-style e2e file(s) with no __main__ entrypoint can't run in raw-script "
                        "mode and were NOT executed: " + ", ".join(non_runnable) + ". pytest-playwright "
                        "was not detected — install it and declare it (requirements.txt/pyproject) or add "
                        "a conftest that imports playwright. Refusing to report green without running them."),
                signature="raw-script-not-runnable",
            )
        )

    runnable_total = len(test_files) - len(non_runnable)
    status = "error" if non_runnable else ("pass" if not failures else "fail")
    summary = f"raw-script: {passed}/{runnable_total} runnable passed"
    if non_runnable:
        summary += f"; {len(non_runnable)} non-runnable pytest file(s) — gate ERROR (pytest-playwright not detected)"
    stamp_signatures(failures, "playwright", hints={"runner": "raw-script", "project_root": str(project_root)})
    return {
        "name": "raw-script-playwright",
        "status": status,
        "summary": summary,
        "failures": failures,
        "raw_stdout": "\n\n".join(out_chunks),
        "raw_stderr": "\n\n".join(err_chunks),
        "executed": runnable_total,
        "passed": passed,
        "failed": len(failures),
        "skipped": 0,
    }


def copy_screenshots(project_root: Path, gate_dir: Path) -> list[str]:
    src = project_root / "tests" / "screenshots"
    dst = gate_dir / "screenshots"
    if not src.exists():
        return []
    dst.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for path in src.rglob("*"):
        if path.is_file():
            rel = path.relative_to(src)
            target = dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(path, target)
                copied.append(str(target))
            except Exception:
                continue
    return copied


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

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

    pw_tests = discover_python_playwright_tests(project_root)
    js_config = has_playwright_config(project_root)
    js_targets = _js_e2e_targets(project_root)

    if not pw_tests and not js_targets:
        with Stopwatch() as sw:
            pass
        result = gate_result(
            GATE_NAME, "skip",
            start_time=sw.start_iso, end_time=sw.end_iso, duration_s=sw.duration_s,
            summary="no Playwright tests found",
            skip_reason="no JS Playwright targets and no Python Playwright tests",
        )
        write_json(gate_dir / "report.json", result)
        write_logs(gate_dir, "", "")
        return 0

    base_url = resolve_base_url(project_root, pw_tests)

    tools: list[dict] = []
    failures_agg: list[dict] = []
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    with Stopwatch() as sw:
        # Server precondition check
        if base_url:
            ok, detail = is_reachable(base_url)
            if not ok:
                msg = (
                    f"Server at {base_url} is not reachable ({detail}). "
                    f"Start the project server and re-run /test."
                )
                tools.append({"name": "server-check", "status": "fail", "summary": msg})
                failures_agg.append(
                    failure(
                        name="server-precondition",
                        detail=msg,
                        signature="server-not-running",
                    )
                )
                stamp_signatures(failures_agg, "playwright", hints={"runner": "server-check", "project_root": str(project_root)})
                result = gate_result(
                    GATE_NAME, "fail",
                    start_time=sw.start_iso, end_time=sw.end_iso, duration_s=sw.duration_s,
                    summary=msg,
                    failures=failures_agg,
                    tools=tools,
                    extra={"base_url": base_url},
                )
                write_logs(gate_dir, "", msg)
                write_json(gate_dir / "report.json", result)
                return 1
            else:
                tools.append({"name": "server-check", "status": "pass", "summary": f"{base_url} reachable ({detail})"})
        else:
            tools.append({"name": "server-check", "status": "skip", "summary": "no BASE_URL detected — proceeding without precondition check"})

        # JS Playwright
        if js_targets:
            rec = run_npx_playwright(project_root, gate_dir, base_url)
            tools.append({k: v for k, v in rec.items() if k not in ("raw_stdout", "raw_stderr", "failures")})
            stdout_chunks.append(f"# playwright-js\n{rec.get('raw_stdout', '')}")
            stderr_chunks.append(f"# playwright-js\n{rec.get('raw_stderr', '')}")
            failures_agg.extend(rec.get("failures", []))

        # Python Playwright (prefer pytest-playwright over raw-script)
        if pw_tests:
            if has_pytest_playwright_config(project_root):
                rec = run_pytest_playwright(project_root, gate_dir, pw_tests, base_url)
            else:
                rec = run_raw_python_playwright(pw_tests, project_root, base_url)
            tools.append({k: v for k, v in rec.items() if k not in ("raw_stdout", "raw_stderr", "failures")})
            stdout_chunks.append(f"# {rec['name']}\n{rec.get('raw_stdout', '')}")
            stderr_chunks.append(f"# {rec['name']}\n{rec.get('raw_stderr', '')}")
            failures_agg.extend(rec.get("failures", []))

    # Copy any screenshots written by raw-script tests
    copied = copy_screenshots(project_root, gate_dir)

    write_logs(gate_dir, "\n\n".join(stdout_chunks), "\n\n".join(stderr_chunks))

    errored = [t for t in tools if t.get("status") == "error" and t.get("name") not in ("server-check",)]
    ran = [t for t in tools if t.get("status") in ("pass", "fail")]
    runners = [t for t in ran if t.get("name") not in ("server-check",)]
    if errored:
        # A misconfiguration (e.g. pytest-playwright not detected -> raw-script
        # can't run the tests) is surfaced as error, NEVER a silent pass/skip.
        status = "error"
        summary = "; ".join(f"{t['name']}: {t.get('summary', '')}" for t in errored)
        skip_reason = None
    elif not runners:
        status = "skip"
        summary = "no Playwright runner available"
        skip_reason = "no Playwright tests detected"
    else:
        any_fail = any(t.get("status") == "fail" for t in runners)
        status = "fail" if any_fail else "pass"
        summary = "; ".join(f"{t['name']}: {t.get('summary', '')}" for t in runners)
        skip_reason = None

    artifacts = [str(gate_dir / "stdout.log"), str(gate_dir / "stderr.log")]
    if copied:
        artifacts.append(str(gate_dir / "screenshots"))

    executed_nodes = sum(
        int(tool.get("executed") or 0)
        for tool in runners
    )
    if status == "pass" and executed_nodes <= 0:
        status = "error"
        summary = "Playwright runners reported pass without an executed browser node"

    nested_receipts = [
        tool["structured_receipt"]
        for tool in runners
        if isinstance(tool.get("structured_receipt"), dict)
    ]
    result = gate_result(
        GATE_NAME, status,
        start_time=sw.start_iso, end_time=sw.end_iso, duration_s=sw.duration_s,
        summary=summary,
        artifacts=artifacts,
        failures=failures_agg,
        skip_reason=skip_reason,
        tools=tools,
        extra={
            "base_url": base_url,
            "screenshots_copied": len(copied),
            "executed_nodes": executed_nodes,
            "runner_receipts": [
                {
                    key: tool.get(key)
                    for key in ("name", "status", "executed", "passed", "failed", "skipped")
                }
                for tool in runners
            ],
            "nested_receipts": nested_receipts,
        },
    )
    write_json(gate_dir / "report.json", result)

    return 0 if status in ("pass", "skip") else 1


if __name__ == "__main__":
    raise SystemExit(main())
