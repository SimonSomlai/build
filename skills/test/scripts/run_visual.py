"""
Visual regression gate.

Runs Playwright `toHaveScreenshot` tests under `tests/visual/`. Runner-created
missing baselines are archived as candidate actuals, removed from the source
tree, and returned as approval-required failures. Subsequent pixel drift is
archived with its baseline/actual/diff evidence.

Pre-check (anti-flake enforcement): scans visual spec files for the
fixture import. Specs without the fixture cannot be safely baselined.

Special behavior is owned by the controller: a generated baseline can enter
bound human review immediately; an ordinary archived diff may receive its
permitted production fix before human review; a no-artifact failure remains on
the ordinary failure/circuit path.

Outputs:
  {evidence_dir}/visual/report.json
  {evidence_dir}/visual/stdout.log
  {evidence_dir}/visual/stderr.log
  {evidence_dir}/visual/baselines_created.json
  {evidence_dir}/visual/diffs/                 (immutable attempt archives;
                                                actual is required for review,
                                                baseline/diff are nullable)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_tool import check as check_tool  # noqa: E402
from common import (  # noqa: E402
    Stopwatch,
    failure,
    gate_result,
    human_review_request,
    iso_now,
    read_json,
    run_subprocess,
    stamp_signatures,
    which,
    write_json,
    write_logs,
)


GATE_NAME = "visual"
VISUAL_DIR_NAME = "tests/visual"
BASELINE_SUBDIR = "__snapshots__"
PYTEST_TRANSIENT_IGNORE_ARGS = (
    "--ignore-glob=**/_evidence/**",
    "--ignore-glob=**/_diffs/**",
    "--ignore-glob=**/_snapshots_tmp/**",
)


# ---------------------------------------------------------------------------
# Anti-flake pre-check
# ---------------------------------------------------------------------------

_FIXTURE_IMPORT_RE_TS = re.compile(
    r"(from\s+['\"][^'\"]*playwright-visual-fixture['\"]|"
    r"\bplaywright-visual-fixture\b)",
    re.I,
)
_FIXTURE_IMPORT_RE_PY = re.compile(
    r"(from\s+\S*playwright_visual_fixture\b|"
    r"import\s+playwright_visual_fixture\b|"
    r"\bstabilize\s*\(\s*page\s*\))",
    re.I,
)


def _spec_files(visual_dir: Path) -> list[Path]:
    out: list[Path] = []
    for pat in ("*.spec.ts", "*.spec.js", "*.test.ts", "*.test.js"):
        out.extend(
            path for path in visual_dir.rglob(pat)
            if not ({"_diffs", "_snapshots_tmp", "_evidence"} & set(path.parts))
        )
    out.extend(
        path for path in visual_dir.rglob("test_*.py")
        if not ({"_diffs", "_snapshots_tmp", "_evidence"} & set(path.parts))
    )
    out.extend(
        path for path in visual_dir.rglob("*_test.py")
        if not ({"_diffs", "_snapshots_tmp", "_evidence"} & set(path.parts))
    )
    return out


def _anti_flake_pre_check(visual_dir: Path) -> list[dict]:
    """Return a list of {path, reason} for any spec missing the fixture."""
    bad: list[dict] = []
    for f in _spec_files(visual_dir):
        try:
            content = f.read_text(errors="ignore")
        except Exception:
            continue
        if f.suffix == ".py":
            if not _FIXTURE_IMPORT_RE_PY.search(content):
                bad.append({"path": str(f), "reason": "missing stabilize(page) call or playwright_visual_fixture import"})
        else:
            if not _FIXTURE_IMPORT_RE_TS.search(content):
                bad.append({"path": str(f), "reason": "missing import from playwright-visual-fixture (copied from the /test skill's templates/)"})
    return bad


# ---------------------------------------------------------------------------
# Runner detection
# ---------------------------------------------------------------------------

def _detect_runner(project_root: Path) -> str:
    if (project_root / "package.json").exists() and check_tool("playwright-js", project_root=project_root)["installed"]:
        return "js"
    if check_tool("playwright-python")["installed"]:
        return "py"
    return ""


# ---------------------------------------------------------------------------
# Baseline + diff handling
# ---------------------------------------------------------------------------

def _existing_baselines(visual_dir: Path) -> set[str]:
    snaps = visual_dir / BASELINE_SUBDIR
    if not snaps.exists():
        return set()
    return {p.relative_to(snaps).as_posix() for p in snaps.rglob("*.png")}


def _baseline_dir(visual_dir: Path) -> Path:
    return visual_dir / BASELINE_SUBDIR


def _reset_attempt_artifacts(gate_dir: Path) -> None:
    """Remove raw/current receipts while preserving immutable attempt diffs."""
    for name in ("playwright-output",):
        path = gate_dir / name
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        elif path.is_dir():
            shutil.rmtree(path)
    for name in (
        "visual.json",
        "baselines_created.json",
        "human-review.json",
        "report.json",
    ):
        (gate_dir / name).unlink(missing_ok=True)


def _fresh_python_diff_dir(visual_dir: Path, gate_dir: Path) -> Path:
    """Quarantine the fixture's prior ``_diffs`` before a Python attempt."""
    source = visual_dir / "_diffs"
    prior = gate_dir / "python-diffs.previous"
    if prior.is_symlink() or prior.is_file():
        prior.unlink(missing_ok=True)
    elif prior.is_dir():
        shutil.rmtree(prior)
    if source.exists():
        if source.is_symlink() or not source.is_dir():
            raise RuntimeError(f"visual diff path is not a directory: {source}")
        os.replace(source, prior)
    source.mkdir(parents=True, exist_ok=False)
    return source


def _remove_source_visual_transients(visual_dir: Path) -> None:
    """Remove only designated runner scratch dirs after evidence is archived."""
    for name in ("_diffs", "_snapshots_tmp"):
        path = visual_dir / name
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        elif path.is_dir():
            shutil.rmtree(path)


def _remove_unapproved_new_baselines(
    visual_dir: Path, baseline_names: list[str]
) -> list[str]:
    """Remove every baseline created by this invocation on every exit path.

    ``_archive_generated_baselines`` normally archives and removes these bytes,
    but diff collection can fail before that helper is entered.  The outer
    attempt cleanup must still prevent a failed run from blessing the newly
    generated PNG on the next Phase-A invocation.
    """
    problems: list[str] = []
    root = _baseline_dir(visual_dir).resolve()
    for name in baseline_names:
        candidate = _baseline_dir(visual_dir) / name
        try:
            candidate.parent.resolve().relative_to(root)
        except (OSError, ValueError):
            problems.append(f"generated baseline escapes snapshot root: {name}")
            continue
        try:
            if candidate.is_symlink() or candidate.is_file():
                candidate.unlink()
            elif candidate.exists():
                problems.append(f"generated baseline is not a file: {candidate}")
        except OSError as exc:
            problems.append(f"could not remove generated baseline {candidate}: {exc}")
    return problems


def _archive_attempt_artifacts(
    visual_dir: Path,
    gate_dir: Path,
    artifact_dir: Path,
    attempt_n: int,
    new_baselines: list[str],
    existing_baselines: set[str] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Create one immutable archive and always scrub source-side artifacts."""
    diffs: list[dict] = []
    generated_diffs: list[dict] = []
    archive_error: Exception | None = None
    try:
        diffs = _collect_diffs(
            artifact_dir,
            gate_dir,
            attempt_n,
            existing_baselines=existing_baselines,
        )
        generated_diffs = _archive_generated_baselines(
            visual_dir, gate_dir, attempt_n, new_baselines
        )
        diffs.extend(generated_diffs)
    except Exception as exc:
        archive_error = exc
    finally:
        cleanup_problems = _remove_unapproved_new_baselines(
            visual_dir, new_baselines
        )
        _remove_source_visual_transients(visual_dir)
        if cleanup_problems:
            detail = "; ".join(cleanup_problems)
            archive_error = RuntimeError(
                f"{archive_error}; {detail}" if archive_error else detail
            )
    if archive_error is not None:
        raise archive_error
    return diffs, generated_diffs


def _collect_diffs(
    artifact_dir: Path,
    gate_dir: Path,
    attempt_n: int = 1,
    *,
    existing_baselines: set[str] | None = None,
) -> list[dict]:
    """Collect fresh expected/actual pairs and optional pixel diffs.

    JS Playwright normally emits all three files below its output directory.
    The Python ``visual_snapshot`` fixture emits them under ``tests/visual/_diffs``
    and deliberately omits ``*-diff.png`` for a size mismatch, so actual files
    are the authoritative enumeration key.
    """
    diffs_root = gate_dir / "diffs"
    diffs_root.mkdir(parents=True, exist_ok=True)
    diffs_out = diffs_root / f"attempt-{attempt_n}"
    # Attempt evidence is write-once. If an interrupted invocation already
    # claimed this number, silently replacing its bytes would break both the
    # human-review display and the final promotion hash authority.
    diffs_out.mkdir(exist_ok=False)
    results: list[dict] = []
    if not artifact_dir.exists():
        return results
    grouped: dict[tuple[str, str], list[Path]] = {}
    for kind in ("actual", "expected", "diff"):
        suffix = f"-{kind}.png"
        for path in artifact_dir.rglob(f"*{suffix}"):
            key = (path.name.removesuffix(suffix), kind)
            grouped.setdefault(key, []).append(path)
    ambiguous = {
        f"{base_name}-{kind}": paths
        for (base_name, kind), paths in grouped.items()
        if len(paths) > 1
    }
    if ambiguous:
        names = ", ".join(sorted(ambiguous))
        raise RuntimeError(
            "visual artifact basenames are ambiguous across projects/suites: " + names
        )
    base_names = {
        base_name for (base_name, kind) in grouped if kind in {"actual", "diff"}
    }
    for base_name in sorted(base_names):
        default_name = f"{base_name}.png"
        existing_matches = sorted(
            name for name in (existing_baselines or set())
            if Path(name).name == default_name
        )
        if len(existing_matches) > 1:
            raise RuntimeError(
                "visual baseline basename is ambiguous in __snapshots__: "
                + ", ".join(existing_matches)
            )
        baseline_name = existing_matches[0] if existing_matches else default_name
        actuals = grouped.get((base_name, "actual"), [])
        expecteds = grouped.get((base_name, "expected"), [])
        pixel_diffs = grouped.get((base_name, "diff"), [])
        actual = actuals[0] if actuals else None
        expected = expecteds[0] if expecteds else None
        pixel_diff = pixel_diffs[0] if pixel_diffs else None
        target_actual = diffs_out / f"{base_name}-actual.png"
        if actual and actual.exists():
            shutil.copyfile(actual, target_actual)
        target_expected = diffs_out / f"{base_name}-expected.png"
        if expected and expected.exists():
            shutil.copyfile(expected, target_expected)
        target_diff = diffs_out / f"{base_name}-diff.png"
        if pixel_diff and pixel_diff.exists():
            shutil.copyfile(pixel_diff, target_diff)
        actual_saved = target_actual if target_actual.is_file() else None
        expected_saved = target_expected if target_expected.is_file() else None
        diff_saved = target_diff if target_diff.is_file() else None
        results.append({
            "baseline_name": baseline_name,
            "baseline_path": str(expected_saved) if expected_saved else None,
            "baseline_sha256": (
                hashlib.sha256(expected_saved.read_bytes()).hexdigest()
                if expected_saved else None
            ),
            "actual_path": str(actual_saved) if actual_saved else None,
            "actual_sha256": (
                hashlib.sha256(actual_saved.read_bytes()).hexdigest()
                if actual_saved else None
            ),
            "diff_path": str(diff_saved) if diff_saved else None,
            "diff_sha256": (
                hashlib.sha256(diff_saved.read_bytes()).hexdigest()
                if diff_saved else None
            ),
        })
    return results


def _archive_generated_baselines(
    visual_dir: Path,
    gate_dir: Path,
    attempt_n: int,
    new_baselines: list[str],
) -> list[dict]:
    """Archive and remove runner-created baselines pending human approval."""
    archive = gate_dir / "diffs" / f"attempt-{attempt_n}"
    receipts: list[dict] = []
    baseline_root = _baseline_dir(visual_dir).resolve()
    sources = [_baseline_dir(visual_dir) / relative for relative in new_baselines]
    try:
        for index, (relative, source) in enumerate(zip(new_baselines, sources)):
            try:
                source.parent.resolve().relative_to(baseline_root)
            except ValueError as exc:
                raise RuntimeError(
                    f"generated baseline escapes snapshot root: {relative}"
                ) from exc
            if source.is_symlink() or not source.is_file():
                raise RuntimeError(f"generated baseline is missing: {relative}")
            target = archive / f"generated-{index:04d}-{source.stem}-actual.png"
            if target.exists():
                raise FileExistsError(f"generated-baseline archive already exists: {target}")
            shutil.copyfile(source, target)
            receipts.append({
                "baseline_name": relative,
                "baseline_path": None,
                "baseline_sha256": None,
                "actual_path": str(target),
                "actual_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                "diff_path": None,
                "diff_sha256": None,
            })
    finally:
        # A generated baseline is never allowed to survive this invocation as
        # an implicitly blessed input to the next Phase-A run. Success and
        # failure both leave approval to the archived actual only.
        for source in sources:
            if source.is_symlink() or source.is_file():
                source.unlink(missing_ok=True)
    return receipts


def _structured_visual_report(
    json_path: Path,
    runner: str,
) -> tuple[dict | None, dict[str, int], dict | None, str | None]:
    """Validate and summarize the exact fresh nested visual-runner receipt."""
    empty = {"passed": 0, "skipped": 0, "failed": 0, "errors": 0}
    if not json_path.is_file():
        return None, empty, None, "visual runner did not produce a fresh structured JSON report"
    try:
        data = read_json(json_path)
    except Exception as exc:
        return None, empty, None, f"visual structured JSON is unreadable: {exc}"
    if not isinstance(data, dict):
        return None, empty, None, "visual structured JSON root is not an object"

    counts = dict(empty)
    if runner == "py":
        tests = data.get("tests")
        if not isinstance(tests, list) or not tests:
            return None, empty, None, "visual pytest JSON has no collected test records"
        for test in tests:
            if not isinstance(test, dict) or not test.get("nodeid"):
                return None, empty, None, "visual pytest JSON has an invalid test record"
            outcome = test.get("outcome")
            if outcome == "passed":
                counts["passed"] += 1
            elif outcome in {"skipped", "xfailed"}:
                counts["skipped"] += 1
            elif outcome == "failed":
                counts["failed"] += 1
            elif outcome in {"error", "xpassed"}:
                counts["errors"] += 1
            else:
                return None, empty, None, f"visual pytest JSON has unknown outcome: {outcome!r}"
        receipt_type = "pytest-json-report"
    else:
        suites = data.get("suites")
        if not isinstance(suites, list):
            return None, empty, None, "visual Playwright JSON is missing its suites array"

        def visit(items: list[dict]) -> None:
            for suite in items:
                if not isinstance(suite, dict):
                    raise ValueError("visual Playwright JSON has a non-object suite")
                specs = suite.get("specs", []) or []
                children = suite.get("suites", []) or []
                if not isinstance(specs, list) or not isinstance(children, list):
                    raise ValueError("visual Playwright JSON has malformed suite arrays")
                for spec in specs:
                    tests = spec.get("tests", []) if isinstance(spec, dict) else None
                    if not isinstance(tests, list):
                        raise ValueError("visual Playwright JSON has a malformed spec")
                    for test in tests:
                        results = test.get("results", []) if isinstance(test, dict) else None
                        if not isinstance(results, list):
                            raise ValueError("visual Playwright JSON has a malformed test")
                        for result in results:
                            if not isinstance(result, dict):
                                raise ValueError("visual Playwright JSON has a malformed result")
                            status = result.get("status")
                            if status == "passed":
                                counts["passed"] += 1
                            elif status == "skipped":
                                counts["skipped"] += 1
                            elif status in {"failed", "timedOut", "interrupted"}:
                                counts["failed"] += 1
                            else:
                                counts["errors"] += 1
                visit(children)

        try:
            visit(suites)
        except ValueError as exc:
            return None, empty, None, str(exc)
        receipt_type = "playwright-json-report"

    records = sum(counts.values())
    if records <= 0:
        return None, empty, None, f"visual {runner} JSON has no collected test records"
    receipt = {
        "type": receipt_type,
        "path": str(json_path.resolve()),
        "sha256": hashlib.sha256(json_path.read_bytes()).hexdigest(),
        "records": records,
    }
    return data, counts, receipt, None


def _structured_visual_report_error(json_path: Path, runner: str) -> str | None:
    """Compatibility wrapper used by focused tooling regressions."""
    return _structured_visual_report(json_path, runner)[3]


# ---------------------------------------------------------------------------
# Failure extraction
# ---------------------------------------------------------------------------

_SCREENSHOT_FAIL_RE = re.compile(
    r"(?P<spec>[^\s:]+\.(?:spec|test)\.(?:ts|js))[: ]?(?P<title>.+?)\s+toHaveScreenshot|"
    r"Screenshot comparison failed|"
    r"(?P<spec2>tests/visual/[^\s:]+\.py)::(?P<title2>[\w\[\]_-]+).*toHaveScreenshot|"
    r"to_have_screenshot\(.+?\)\s+failed",
    re.I,
)


def _failures_from_playwright_json(json_path: Path, diffs: list[dict]) -> list[dict]:
    """Best-effort extraction of toHaveScreenshot failures from
    Playwright's --reporter=json output."""
    failures: list[dict] = []
    if not json_path.exists():
        return failures
    try:
        data = read_json(json_path)
    except Exception:
        return failures

    diff_by_name = {d["baseline_name"]: d for d in diffs}

    def visit(suites):
        for suite in suites or []:
            for spec in suite.get("specs", []):
                for t in spec.get("tests", []):
                    for r in t.get("results", []):
                        status = r.get("status")
                        if status in ("passed", "skipped"):
                            continue
                        err = (r.get("error") or {}).get("message") or ""
                        title = spec.get("title") or t.get("title") or "screenshot"
                        spec_file = spec.get("file") or ""
                        if "toHaveScreenshot" not in err and "Screenshot comparison failed" not in err:
                            continue
                        # Heuristic baseline name from title
                        baseline_guess = title.lower().replace(" ", "-") + ".png"
                        diff_match = None
                        for k, v in diff_by_name.items():
                            if baseline_guess in k or k.startswith(baseline_guess.removesuffix(".png")):
                                diff_match = v
                                break
                        rec = {
                            "name": f"{spec_file}::{title}",
                            "detail": err.splitlines()[0] if err else "Screenshot comparison failed",
                            "location": f"{spec_file}:1",
                            "baseline_name": baseline_guess,
                            "rule_code": "toHaveScreenshot",
                        }
                        if diff_match:
                            rec["artifact"] = diff_match["diff_path"]
                            rec["baseline_path"] = diff_match.get("baseline_path")
                            rec["actual_path"] = diff_match.get("actual_path")
                            rec["diff_path"] = diff_match["diff_path"]
                        failures.append(rec)
            visit(suite.get("suites"))

    visit(data.get("suites") or [])

    # pytest-json-report has a flat ``tests`` shape rather than Playwright's
    # suite tree. Preserve every failed visual node, and attach the matching
    # fresh fixture artifacts when its message names a snapshot.
    for test in data.get("tests") or []:
        if test.get("outcome") not in {"failed", "error"}:
            continue
        phase = test.get("call") or test.get("setup") or test.get("teardown") or {}
        detail = phase.get("longrepr") or phase.get("crash") or "visual pytest failure"
        rendered = detail if isinstance(detail, str) else json.dumps(detail, sort_keys=True)
        named = re.search(r"visual (?:diff|size change) for ([^:\s]+)", rendered, re.I)
        diff_match = diff_by_name.get(f"{named.group(1)}.png") if named else None
        if diff_match is None and len(diffs) == 1:
            diff_match = diffs[0]
        rec = {
            "name": test.get("nodeid") or "visual pytest test",
            "detail": rendered.splitlines()[-1] if rendered else "visual pytest failure",
            "location": test.get("nodeid"),
            "baseline_name": (
                diff_match.get("baseline_name") if diff_match else None
            ),
            "rule_code": "visual-snapshot" if diff_match else "pytest-visual-failure",
        }
        if diff_match:
            rec["artifact"] = diff_match.get("diff_path") or diff_match.get("actual_path")
            rec["baseline_path"] = diff_match.get("baseline_path")
            rec["actual_path"] = diff_match.get("actual_path")
            rec["diff_path"] = diff_match.get("diff_path")
        failures.append(rec)

    # If JSON didn't surface anything but diffs exist, manufacture failures from diffs
    if not failures and diffs:
        for d in diffs:
            failures.append({
                "name": d["baseline_name"],
                "detail": "Screenshot comparison failed (diff captured)",
                "location": d.get("baseline_path") or "",
                "baseline_name": d["baseline_name"],
                "rule_code": "toHaveScreenshot",
                "artifact": d.get("diff_path") or d.get("actual_path"),
                "baseline_path": d.get("baseline_path"),
                "actual_path": d.get("actual_path"),
                "diff_path": d["diff_path"],
            })
    return failures


# ---------------------------------------------------------------------------
# Human-review check
# ---------------------------------------------------------------------------

def _prior_signatures_for_visual(evidence: Path) -> list[str]:
    """Read aggregated report.json (if any) and return signatures seen so far
    in the visual gate's attempts."""
    agg_path = evidence / "report.json"
    if not agg_path.exists():
        return []
    try:
        agg = read_json(agg_path)
        return list(agg.get("gates", {}).get(GATE_NAME, {}).get("signatures_seen") or [])
    except Exception:
        return []


def _request_human_review(
    *,
    project_root: Path,
    evidence: Path,
    failures: list[dict],
    diffs: list[dict],
    run_id: str,
    attempt_n: int,
) -> Path:
    review_diffs = [
        {
            "baseline_name": diff.get("baseline_name"),
            "baseline": diff.get("baseline_path"),
            "baseline_sha256": diff.get("baseline_sha256"),
            "actual": diff.get("actual_path"),
            "actual_sha256": diff.get("actual_sha256"),
            "diff": diff.get("diff_path"),
            "diff_sha256": diff.get("diff_sha256"),
        }
        for diff in diffs
    ]
    plan = read_json(evidence / "plan.json")
    base_args = [
        sys.executable,
        "-I",
        str(Path(__file__).resolve().parent / "loop_controller.py"),
        "--project-root",
        str(project_root),
        "--gate",
        "visual",
        "--run-id",
        run_id,
    ]
    if plan.get("baseline"):
        base_args.extend(["--base", str(plan["baseline"])])
    base_args.append("--no-tag")
    accept_cmd = shlex.join([*base_args, "--accept-baseline"])
    reject_cmd = shlex.join([*base_args, "--fix-anyway"])
    req = human_review_request(
        gate=GATE_NAME,
        run_id=run_id,
        project_root=project_root,
        evidence_dir=evidence,
        attempt_n=attempt_n,
        failures=failures,
        diffs=review_diffs,
        accept_command=accept_cmd,
        reject_command=reject_cmd,
    )
    path = evidence / GATE_NAME / "human-review.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, req)
    return path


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
    _reset_attempt_artifacts(gate_dir)

    plan_path = evidence / "plan.json"
    if not plan_path.exists():
        write_json(gate_dir / "report.json",
                   gate_result(GATE_NAME, "error",
                               start_time=iso_now(), end_time=iso_now(),
                               duration_s=0.0, summary="plan.json missing"))
        return 1
    plan = read_json(plan_path)
    agg = {}
    attempts_so_far = 0
    try:
        agg = read_json(evidence / "report.json")
        attempts_so_far = len(
            agg.get("gates", {}).get(GATE_NAME, {}).get("attempts") or []
        )
    except Exception:
        pass
    attempt_n = attempts_so_far + 1
    cc = plan.get("change_class") or "unknown"
    if cc in ("docs-only", "backend-only", "no-diff"):
        write_json(gate_dir / "report.json",
                   gate_result(GATE_NAME, "skip",
                               start_time=iso_now(), end_time=iso_now(),
                               duration_s=0.0,
                               summary=f"skipped: change_class={cc}",
                               skip_reason=f"change_class={cc}"))
        write_logs(gate_dir, "", "")
        return 0

    visual_dir = project_root / VISUAL_DIR_NAME
    if not visual_dir.exists():
        write_json(gate_dir / "report.json",
                   gate_result(GATE_NAME, "skip",
                               start_time=iso_now(), end_time=iso_now(),
                               duration_s=0.0,
                               summary=f"skipped: {VISUAL_DIR_NAME}/ missing",
                               skip_reason=f"create {VISUAL_DIR_NAME}/ with a toHaveScreenshot spec to enable visual regression"))
        write_logs(gate_dir, "", "")
        return 0

    # Anti-flake pre-check
    bad = _anti_flake_pre_check(visual_dir)
    if bad:
        failures = []
        for b in bad:
            record = failure(
                name=f"anti-flake-violation::{b['path']}",
                detail=b["reason"],
                location=b["path"],
            )
            record["rule_code"] = "missing-fixture"
            failures.append(record)
        stamp_signatures(failures, "visual", hints={"project_root": str(project_root)})
        result = gate_result(GATE_NAME, "fail",
                             start_time=iso_now(), end_time=iso_now(),
                             duration_s=0.0,
                             summary=(
                                 f"refused to baseline: {len(bad)} spec(s) missing the anti-flake "
                                 f"fixture. See the /test skill's references/anti-flake.md."
                             ),
                             failures=failures,
                             tools=[{"name": "anti-flake-pre-check", "status": "fail",
                                     "summary": f"{len(bad)} spec(s) need the fixture"}])
        write_json(gate_dir / "report.json", result)
        write_logs(gate_dir, "", "")
        return 1

    runner = _detect_runner(project_root)
    if not runner:
        write_json(gate_dir / "report.json",
                   gate_result(GATE_NAME, "skip",
                               start_time=iso_now(), end_time=iso_now(),
                               duration_s=0.0,
                               summary="no Playwright detected",
                               skip_reason="install @playwright/test (JS) or playwright (Python)"))
        write_logs(gate_dir, "", "")
        return 0

    existing = _existing_baselines(visual_dir)

    playwright_output = gate_dir / "playwright-output"
    playwright_output.mkdir(parents=True, exist_ok=True)
    json_report = gate_dir / "visual.json"
    python_diff_dir = None
    if runner == "py":
        try:
            python_diff_dir = _fresh_python_diff_dir(visual_dir, gate_dir)
        except Exception as exc:
            write_json(
                gate_dir / "report.json",
                gate_result(
                    GATE_NAME,
                    "error",
                    start_time=iso_now(),
                    end_time=iso_now(),
                    duration_s=0.0,
                    summary=f"could not reset Python visual diffs: {exc}",
                ),
            )
            return 1

    with Stopwatch() as sw:
        if runner == "js":
            npx = which("npx")
            cmd = [npx, "--no-install", "playwright", "test", str(visual_dir),
                   "--update-snapshots=missing",
                   "--reporter=json",
                   f"--output={playwright_output}"]
            env = {**os.environ, "PLAYWRIGHT_JSON_OUTPUT_NAME": str(json_report)}
        else:
            cmd = [which("pytest") or sys.executable + " -m pytest", str(visual_dir),
                   "-q", "--tb=short",
                   "--update-snapshots-missing",
                   "--json-report",
                   f"--json-report-file={json_report}",
                   *PYTEST_TRANSIENT_IGNORE_ARGS]
            # fallback to plain `python` if pytest isn't on PATH
            if not which("pytest"):
                cmd = [sys.executable, "-m", "pytest", str(visual_dir), "-q", "--tb=short",
                       "--update-snapshots-missing", "--json-report",
                       f"--json-report-file={json_report}",
                       *PYTEST_TRANSIENT_IGNORE_ARGS]
            env = {**os.environ}
        code, out, err = run_subprocess(cmd, cwd=project_root, timeout=1200, env=env)

    # Detect auto-created baselines
    now_existing = _existing_baselines(visual_dir)
    new_baselines = sorted(now_existing - existing)
    if new_baselines:
        write_json(gate_dir / "baselines_created.json", {"baselines": new_baselines})

    artifact_dir = python_diff_dir if runner == "py" else playwright_output
    try:
        diffs, generated_diffs = _archive_attempt_artifacts(
            visual_dir,
            gate_dir,
            artifact_dir,
            attempt_n,
            new_baselines,
            existing,
        )
    except Exception as exc:
        write_logs(gate_dir, out or "", err or "")
        result = gate_result(
            GATE_NAME,
            "error",
            start_time=sw.start_iso,
            end_time=sw.end_iso,
            duration_s=sw.duration_s,
            summary=f"could not create immutable visual attempt archive: {exc}",
            failures=[
                failure(
                    name="visual::attempt-archive",
                    detail=str(exc),
                    signature="visual-attempt-archive",
                )
            ],
            tools=[{
                "name": runner + "-playwright",
                "status": "error",
                "summary": "visual attempt archive was not write-once",
            }],
            extra={"runner": runner, "attempt_n": attempt_n},
        )
        write_json(gate_dir / "report.json", result)
        return 1
    _structured_data, outcome_counts, structured_receipt, structured_error = (
        _structured_visual_report(json_report, runner)
    )
    if (
        structured_error is None
        and code == 0
        and outcome_counts["passed"] <= 0
    ):
        structured_error = "visual runner exited zero without a passed visual test"
    if structured_error:
        write_logs(gate_dir, out or "", err or "")
        result = gate_result(
            GATE_NAME,
            "error",
            start_time=sw.start_iso,
            end_time=sw.end_iso,
            duration_s=sw.duration_s,
            summary=structured_error,
            failures=[
                failure(
                    name="visual::structured-evidence",
                    detail=structured_error,
                    signature="visual-structured-evidence",
                )
            ],
            tools=[{
                "name": runner + "-playwright",
                "status": "error",
                "summary": structured_error,
            }],
            extra={
                "runner": runner,
                "attempt_n": attempt_n,
                "diffs_captured": len(diffs),
                "diffs": diffs,
                "executed_nodes": sum(outcome_counts.values()),
                **outcome_counts,
                "nested_receipts": (
                    [structured_receipt] if structured_receipt else []
                ),
            },
        )
        write_json(gate_dir / "report.json", result)
        return 1
    failures = _failures_from_playwright_json(json_report, diffs)
    if code == 0 and (outcome_counts["failed"] or outcome_counts["errors"]) and not failures:
        failures.append(
            failure(
                name="visual::exit-report-mismatch",
                detail="visual runner exited zero but its structured report contains a failing/error outcome",
                signature="visual-exit-report-mismatch",
            )
        )
    for generated in generated_diffs:
        failures.append(
            failure(
                name=f"generated-baseline::{generated['baseline_name']}",
                detail="new visual baseline requires explicit human approval",
                artifact=generated["actual_path"],
                location=generated["baseline_name"],
            )
        )
        failures[-1]["rule_code"] = "generated-visual-baseline"
        failures[-1].update(generated)
    if code != 0 and not failures:
        failures.append(
            failure(
                name="visual::subprocess",
                detail=f"visual runner exited {code} without a failed test record",
                signature="visual-subprocess-exit",
            )
        )
    stamp_signatures(failures, "visual", hints={"project_root": str(project_root)})

    write_logs(gate_dir, out or "", err or "")

    # Pass / fail / human-review
    if code == 0 and not failures:
        status = "pass"
        summary = "all screenshots matched"
        result = gate_result(
            GATE_NAME, status,
            start_time=sw.start_iso, end_time=sw.end_iso, duration_s=sw.duration_s,
            summary=summary,
            artifacts=[str(gate_dir / "stdout.log"), str(gate_dir / "stderr.log")],
            failures=[],
            tools=[{"name": runner + "-playwright", "status": "pass", "summary": summary}],
            extra={
                "runner": runner,
                "attempt_n": attempt_n,
                "baselines_created": new_baselines,
                "diffs_captured": len(diffs),
                "executed_nodes": sum(outcome_counts.values()),
                **outcome_counts,
                "nested_receipts": [structured_receipt],
            },
        )
        write_json(gate_dir / "report.json", result)
        return 0

    # Failed — decide between regular fix-request (handled by controller) vs.
    # human-review on repeat failure
    prior_sigs = set(_prior_signatures_for_visual(evidence))
    current_sigs = {f.get("signature") for f in failures}
    repeat = current_sigs & prior_sigs
    human_review_required = False
    human_review_path = None

    # Human review is only meaningful when there are immutable screenshot
    # bytes to inspect and approve. A repeated DOM/layout assertion can carry
    # the same signature without producing a PNG; keep that as an ordinary
    # fixer failure instead of generating an empty, unresolvable review.
    if diffs and (new_baselines or repeat):
        run_id = (agg.get("run_id") if isinstance(agg, dict) else None) or evidence.name
        human_review_path = _request_human_review(
            project_root=project_root,
            evidence=evidence,
            failures=failures,
            diffs=diffs,
            run_id=run_id,
            attempt_n=attempt_n,
        )
        # Canonical gate reports deliberately have only pass/fail/skip/error.
        # Human review is a controller transition requested by explicit
        # metadata on this ordinary failed gate result.
        status = "fail"
        human_review_required = True
        summary = (
            (
                f"{len(new_baselines)} generated baseline(s) require human review"
                if new_baselines
                else f"visual diff persists after attempt {attempt_n - 1}'s fix — human review required"
            )
            + f". See {human_review_path.name}."
        )
    else:
        status = "fail"
        summary = (
            f"{len(failures)} screenshot mismatch(es)"
            + (f"; {len(new_baselines)} generated baseline(s) detected" if new_baselines else "")
        )

    result = gate_result(
        GATE_NAME, status,
        start_time=sw.start_iso, end_time=sw.end_iso, duration_s=sw.duration_s,
        summary=summary,
        artifacts=[str(gate_dir / "stdout.log"), str(gate_dir / "stderr.log")],
        failures=failures,
        tools=[{"name": runner + "-playwright", "status": "fail", "summary": summary}],
        extra={
            "runner": runner,
            "attempt_n": attempt_n,
            "baselines_created": new_baselines,
            "diffs_captured": len(diffs),
            "diffs": diffs,
            "executed_nodes": sum(outcome_counts.values()),
            **outcome_counts,
            "nested_receipts": [structured_receipt],
            "fix_mode": "fix-once-then-confirm",
            "human_review_required": human_review_required,
            "human_review_path": str(human_review_path) if human_review_path else None,
            "human_review_sha256": (
                hashlib.sha256(human_review_path.read_bytes()).hexdigest()
                if human_review_path else None
            ),
        },
    )
    write_json(gate_dir / "report.json", result)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
