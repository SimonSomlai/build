"""
Mutation gate: Stryker.js (JS/TS) + mutmut (Python).

Mutation testing answers the question "would my test catch this bug?" by
flipping operators / inverting conditionals / replacing literals in source
and re-running the unit suite. Survivors mean the unit tests don't actually
test the changed code, even when coverage looks fine.

Mutation runs scoped to changed files only, after unit passes: when the level
contract enforces it, or when the level plans it and the project installed its
own engine (mutmut in its .venv, Stryker in node_modules).

Outputs:
  {evidence_dir}/mutation/report.json
  {evidence_dir}/mutation/stdout.log
  {evidence_dir}/mutation/stderr.log
  {evidence_dir}/mutation/stryker.json              (JS/TS, when run)
  {evidence_dir}/mutation/stryker-incremental.json  (JS/TS, when run)
  {evidence_dir}/mutation/mutmut-cicd-stats.json    (Python, when run)
"""

from __future__ import annotations

import argparse
import configparser
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_tool import check as check_tool  # noqa: E402
from common import (  # noqa: E402
    Stopwatch,
    failure,
    gate_result,
    iso_now,
    read_json,
    run_subprocess,
    stamp_signatures,
    strip_js_comments,
    which,
    write_json,
    write_logs,
)
from run_unit import discover_python_unit_tests  # noqa: E402
from level import required_stages as level_required_stages  # noqa: E402


GATE_NAME = "mutation"

# Thresholds. Failure when score < BREAK.
DEFAULT_BREAK = 60
DEFAULT_LOW = 60
DEFAULT_HIGH = 80


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _rel_to_project(files: list[str], project_root: Path, repo_root: Path) -> list[str]:
    if project_root == repo_root:
        return files
    prefix = project_root.relative_to(repo_root).as_posix().rstrip("/") + "/"
    return [path[len(prefix):] if path.startswith(prefix) else path for path in files]


def _current_project_files(plan: dict, project_root: Path, repo_root: Path) -> list[str]:
    baseline = plan.get("baseline")
    if not baseline or baseline == "full-scan":
        candidates = list(plan.get("files") or [])
    else:
        rel = project_root.relative_to(repo_root).as_posix()
        scope = [] if rel == "." else ["--", rel]
        commands = [
            ["git", "diff", "--name-only", "-z", baseline, "HEAD", *scope],
            ["git", "diff", "--name-only", "-z", *scope],
            ["git", "diff", "--cached", "--name-only", "-z", *scope],
            ["git", "ls-files", "--others", "--exclude-standard", "-z", *scope],
        ]
        candidates = []
        for command in commands:
            code, out, err = run_subprocess(command, cwd=repo_root, timeout=30)
            if code != 0:
                raise RuntimeError(f"mutation scope command failed: {command!r}: {err}")
            candidates.extend(path for path in out.split("\0") if path)
    anchored = _rel_to_project(list(dict.fromkeys(candidates)), project_root, repo_root)
    return [path for path in anchored if (project_root / path).is_file()]


def _changed_py(files: list[str]) -> list[str]:
    return [
        path for path in files
        if path.endswith(".py")
        and not ({"test", "tests", "__tests__"} & set(Path(path).parts))
        and not Path(path).name.startswith("test_")
        and not Path(path).name.endswith("_test.py")
    ]


def _changed_js(files: list[str]) -> list[str]:
    return [
        path for path in files
        if path.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"))
        and not ({"test", "tests", "__tests__"} & set(Path(path).parts))
        and ".test." not in Path(path).name
        and ".spec." not in Path(path).name
    ]


def _project_engines(project_root: Path) -> dict[str, Path]:
    """Mutation engines the project under test installed itself.

    Only these switch on a mutation stage the level discloses but doesn't
    enforce. A global mutmut or Stryker never does: that would turn every
    machine with one installed into a 25-minute blocking run.
    """
    engines: dict[str, Path] = {}
    mutmut = project_root / ".venv" / "bin" / "mutmut"
    if mutmut.is_file():
        engines["python"] = mutmut
    stryker = project_root / "node_modules" / ".bin" / "stryker"
    if stryker.exists():
        engines["javascript"] = stryker
    return engines


def _unit_passed_or_skipped(evidence: Path) -> tuple[bool, str]:
    """Read the unit gate's report.json (or aggregated report). Mutation only
    runs if unit passed or skipped — failures upstream mean mutation is moot."""
    unit_report = evidence / "unit" / "report.json"
    if not unit_report.exists():
        return True, "no unit report yet — assuming OK (controller schedules unit before mutation)"
    try:
        rec = read_json(unit_report)
        status = rec.get("status", "error")
    except Exception:
        return False, "unit report unreadable"
    if status in ("pass", "skip"):
        return True, status
    return False, status


def _contract_threshold(evidence: Path) -> tuple[int, str, bool, int | None]:
    contract_path = evidence / "level-contract.json"
    if contract_path.is_symlink() or not contract_path.is_file():
        raise ValueError("level contract is missing or not a regular file")
    bound_root = os.environ.get("PHASE2_CLASSIFICATION_EVIDENCE_DIR")
    if bound_root and contract_path.resolve().parent != Path(bound_root).resolve():
        raise ValueError("level contract is outside the bound evidence directory")
    raw = contract_path.read_bytes()
    expected_hash = os.environ.get("PHASE2_LEVEL_CONTRACT_SHA256")
    observed_hash = hashlib.sha256(raw).hexdigest()
    if expected_hash and expected_hash != observed_hash:
        raise ValueError("level contract bytes changed after controller validation")
    contract = json.loads(raw)
    level = contract.get("level") if isinstance(contract, dict) else None
    if level not in {"quick", "medium", "heavy", "extreme"}:
        raise ValueError("level contract has an invalid level")
    if type(contract.get("version")) is not int or contract["version"] != 1:
        raise ValueError("level contract has an invalid version")
    signals = contract.get("signals")
    if not isinstance(signals, dict) or type(signals.get("ui_present")) is not bool:
        raise ValueError("level contract has no canonical ui_present signal")
    stages = contract.get("required_stages") if isinstance(contract, dict) else None
    if not isinstance(stages, list):
        raise ValueError("level contract has no required_stages list")
    expected_stages = level_required_stages(
        level, ui_present=signals["ui_present"]
    )
    if stages != expected_stages:
        raise ValueError("level contract has a non-canonical required stage set")
    matches = [stage for stage in stages if stage.get("stage") == "mutation"]
    if not matches and level == "quick":
        return DEFAULT_BREAK, "level-contract.json:not-required", False, None
    if len(matches) != 1:
        raise ValueError("level contract must contain exactly one mutation stage")
    threshold = matches[0].get("threshold")
    if not isinstance(threshold, int) or not 1 <= threshold <= 100:
        raise ValueError("level contract mutation threshold is invalid")
    enforced_now = matches[0].get("enforced_now") is True
    planned_phase = matches[0].get("planned_phase")
    if planned_phase is not None and not isinstance(planned_phase, int):
        raise ValueError("level contract mutation planned_phase is invalid")
    return threshold, "level-contract.json", enforced_now, planned_phase


# ---------------------------------------------------------------------------
# Stryker (JS/TS)
# ---------------------------------------------------------------------------

_STRYKER_CONFIGS = tuple(
    f"{dot}stryker.{kind}.{ext}"
    for dot in ("", ".") for kind in ("conf", "config") for ext in ("json", "js", "mjs", "cjs")
)
_JSON_REPORT_NAME_RE = re.compile(
    r"""["']?jsonReporter["']?\s*:\s*\{[^}]*?["']?fileName["']?\s*:\s*["'](?P<name>[^"']+)["']"""
)


def _stryker_json_report(project_root: Path) -> Path:
    """Where Stryker writes its JSON report: the project config's
    jsonReporter.fileName, else the json reporter's default."""
    for name in _STRYKER_CONFIGS:
        path = project_root / name
        if path.is_file():
            match = _JSON_REPORT_NAME_RE.search(strip_js_comments(path.read_text(errors="ignore")))
            if match:
                return project_root / match.group("name")
            break
    return project_root / "reports" / "mutation" / "mutation.json"


def _run_stryker(
    files: list[str], project_root: Path, gate_dir: Path, threshold: int
) -> dict:
    npx = which("npx")
    if not npx:
        return {"name": "stryker", "status": "skip", "summary": "npx not on PATH"}
    json_report = gate_dir / "stryker.json"
    json_report.unlink(missing_ok=True)
    # Stryker's CLI has no flag for the JSON report's path (it rejects
    # --jsonReporter.fileName), so the report lands where the project's config
    # or the json reporter's default puts it and moves into this gate's
    # evidence. The incremental file goes there too, and folders the run
    # created are removed, so it leaves nothing new in the tested tree.
    default_report = _stryker_json_report(project_root)
    created = [
        folder for folder in (default_report.parent, *default_report.parent.parents)
        if not folder.exists() and project_root.resolve() in folder.resolve().parents
    ]
    default_report.unlink(missing_ok=True)
    args = [npx, "--no-install", "stryker", "run",
            "--incremental",
            "--incrementalFile", str(gate_dir / "stryker-incremental.json"),
            "--force",
            "--mutate", ",".join(files),
            "--reporters", "json,clear-text"]
    code, out, err = run_subprocess(args, cwd=project_root, timeout=900)
    if default_report.is_file() and not default_report.is_symlink():
        shutil.move(str(default_report), str(json_report))
    for folder in created:  # deepest first
        try:
            folder.rmdir()
        except OSError:
            pass
    failures: list[dict] = []
    findings: list[dict] = []
    score = 0.0
    killed = survived = no_coverage = timeout = total = 0
    try:
        if not json_report.is_file():
            raise ValueError("fresh stryker.json was not produced")
        data = read_json(json_report)
        if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
            raise ValueError("stryker.json is missing its files object")
        for filename, file_data in data["files"].items():
            if not isinstance(file_data, dict):
                raise ValueError(f"invalid Stryker file record for {filename}")
            for m in file_data.get("mutants", []) or []:
                if not isinstance(m, dict) or not m.get("status"):
                    raise ValueError(f"invalid Stryker mutant record for {filename}")
                status = m.get("status")
                total += 1
                if status == "Killed":
                    killed += 1
                elif status == "Survived":
                    survived += 1
                    rec = failure(
                        name=f"{filename}::{m.get('mutatorName', 'Unknown')}",
                        detail=f"Mutant survived: {m.get('replacement') or m.get('description') or 'change not killed'}",
                        location=f"{filename}:{(m.get('location') or {}).get('start', {}).get('line', 0)}",
                    )
                    rec["rule_code"] = m.get("mutatorName") or "Unknown"
                    findings.append(rec)
                elif status == "NoCoverage":
                    no_coverage += 1
                    rec = failure(
                        name=f"{filename}::{m.get('mutatorName', 'Unknown')}::no-coverage",
                        detail="Tests don't exercise this code at all",
                        location=f"{filename}:{(m.get('location') or {}).get('start', {}).get('line', 0)}",
                    )
                    rec["rule_code"] = "NoCoverage"
                    findings.append(rec)
                elif status == "Timeout":
                    timeout += 1
                    failures.append(failure(
                        name=f"{filename}::timeout",
                        detail="mutation timed out",
                        location=filename,
                        signature="stryker-timeout",
                    ))
                else:
                    failures.append(failure(
                        name=f"{filename}::unknown-status",
                        detail=f"unknown mutant status: {status!r}",
                        location=filename,
                        signature="stryker-unknown-status",
                    ))
        if total <= 0:
            raise ValueError("Stryker produced zero mutants")
        score = (killed / total) * 100
    except Exception as e:
        return {"name": "stryker", "status": "error", "summary": f"stryker.json parse error: {e}",
                "raw_stdout": out, "raw_stderr": err, "raw_returncode": code}

    if code != 0:
        failures.append(failure(
            name="stryker::subprocess",
            detail=f"Stryker exited {code}",
            signature="stryker-subprocess-exit",
        ))
    if score < threshold:
        failures.append(failure(
            name="stryker::score-threshold",
            detail=f"mutation score {score:.1f}% is below required {threshold}%",
            signature="stryker-score-threshold",
        ))
    status = "pass" if code == 0 and score >= threshold and not failures else "fail"
    stamp_signatures(failures, "mutation",
                     hints={"language": "ts", "project_root": str(project_root)})
    return {
        "name": "stryker",
        "status": status,
        "summary": f"score={score:.1f}% killed={killed} survived={survived} no-coverage={no_coverage} timeout={timeout} total={total}",
        "raw_returncode": code,
        "failures": failures,
        "raw_stdout": out,
        "raw_stderr": err,
        "extra": {
            "mutationScore": round(score, 2),
            "killed": killed, "survived": survived, "no_coverage": no_coverage,
            "timeout": timeout, "total": total,
            "threshold_break": threshold,
            "findings": findings,
        },
    }


# ---------------------------------------------------------------------------
# mutmut (Python)
# ---------------------------------------------------------------------------

def _run_mutmut(
    files: list[str], project_root: Path, gate_dir: Path, threshold: int,
    binary: Path | None = None,
) -> dict:
    mutmut = str(binary) if binary else which("mutmut")
    cmd: list[str]
    if mutmut:
        cmd = [mutmut]
    else:
        # Try `python -m mutmut`
        cmd = [sys.executable, "-m", "mutmut"]
        check = run_subprocess(cmd + ["version"], cwd=project_root, timeout=10)
        if check[0] != 0:
            return {"name": "mutmut", "status": "skip", "summary": "mutmut not installed"}

    stats_receipt = gate_dir / "mutmut-cicd-stats.json"
    stats_receipt.unlink(missing_ok=True)
    run_cmd = cmd + ["run"]
    output_chunks: list[str] = []
    error_chunks: list[str] = []
    code = res_code = export_code = 1
    res_out = res_err = ""
    stats: dict = {}
    unit_tests = [
        path.relative_to(project_root).as_posix()
        for path in discover_python_unit_tests(project_root)
    ]
    if not unit_tests:
        return {
            "name": "mutmut",
            "status": "error",
            "summary": "mutmut has no non-browser unit-test selection",
        }

    # Run modern mutmut in an isolated copy. Its 3.x CLI removed the legacy
    # --paths-to-mutate flag and reads source_paths from config; a controlled
    # setup.cfg in this disposable tree supplies the exact recomputed file set
    # without ever rewriting the owner's project config or reusing mutants/.
    with tempfile.TemporaryDirectory(prefix=".mutmut-isolation-", dir=gate_dir) as held_value:
        workspace = Path(held_value) / "project"
        shutil.copytree(
            project_root,
            workspace,
            ignore=shutil.ignore_patterns(
                ".git", "_evidence", "__pycache__", ".pytest_cache",
                "mutants", ".mutmut-cache", "node_modules", ".venv",
            ),
        )
        setup_path = workspace / "setup.cfg"
        pyproject_path = workspace / "pyproject.toml"
        if pyproject_path.is_file() and "[tool.mutmut]" in pyproject_path.read_text(errors="ignore"):
            return {
                "name": "mutmut",
                "status": "error",
                "summary": "existing [tool.mutmut] would override the isolated exact setup.cfg",
            }
        parser = configparser.ConfigParser()
        if setup_path.is_file():
            parser.read(setup_path)
        if parser.has_section("mutmut"):
            parser.remove_section("mutmut")
        parser.add_section("mutmut")
        # mutmut 3 copies each source path into mutants/ and mutates only the
        # only_mutate files in it, so source_paths names the files' top-level
        # roots: listing the files alone left their packages' other modules
        # out of mutants/ and every import of them failed.
        source_roots = sorted({Path(path).parts[0] for path in files if Path(path).parts})
        parser.set("mutmut", "source_paths", "\n" + "\n".join(source_roots))
        parser.set("mutmut", "only_mutate", "\n" + "\n".join(files))
        parser.set(
            "mutmut",
            "pytest_add_cli_args_test_selection",
            "\n" + "\n".join(unit_tests),
        )
        parser.set(
            "mutmut",
            "pytest_add_cli_args",
            "\n--ignore-glob=**/_evidence/**"
            "\n--ignore-glob=**/_diffs/**"
            "\n--ignore-glob=**/_snapshots_tmp/**",
        )
        also_copy = [
            child.name
            for child in sorted(workspace.iterdir())
            if child.name not in {
                "mutants", ".mutmut-cache", "setup.cfg", *source_roots
            }
        ]
        parser.set("mutmut", "also_copy", "\n" + "\n".join(also_copy))
        with setup_path.open("w", encoding="utf-8") as config_file:
            parser.write(config_file)

        code, out, err = run_subprocess(run_cmd, cwd=workspace, timeout=1500)
        output_chunks.append(f"# mutmut run\n{out}")
        error_chunks.append(f"# mutmut run\n{err}")
        export_code, export_out, export_err = run_subprocess(
            cmd + ["export-cicd-stats"], cwd=workspace, timeout=60
        )
        output_chunks.append(f"# mutmut export-cicd-stats\n{export_out}")
        error_chunks.append(f"# mutmut export-cicd-stats\n{export_err}")
        source_stats = workspace / "mutants" / "mutmut-cicd-stats.json"
        if source_stats.is_file():
            shutil.copyfile(source_stats, stats_receipt)
        res_code, res_out, res_err = run_subprocess(
            # `--all` is a boolean option that takes a value, not a flag.
            cmd + ["results", "--all", "true"], cwd=workspace, timeout=60
        )
        output_chunks.append(f"# mutmut results --all\n{res_out}")
        error_chunks.append(f"# mutmut results --all\n{res_err}")
        if stats_receipt.is_file():
            loaded = read_json(stats_receipt)
            if isinstance(loaded, dict):
                stats = loaded
        missing_meta = [
            path
            for path in files
            if not (workspace / "mutants" / f"{path}.meta").is_file()
        ]

    failures: list[dict] = []
    findings: list[dict] = []
    required_stats = {
        "killed", "survived", "total", "no_tests", "skipped", "suspicious",
        "timeout", "check_was_interrupted_by_user", "segfault",
    }
    if set(stats) != required_stats or any(
        not isinstance(stats.get(key), int) or stats[key] < 0 for key in required_stats
    ):
        return {
            "name": "mutmut",
            "status": "error",
            "summary": "mutmut did not produce a fresh valid CI/CD stats receipt",
            "raw_returncode": code,
            "raw_results_returncode": res_code,
            "raw_stdout": "\n\n".join(output_chunks),
            "raw_stderr": "\n\n".join(error_chunks),
        }
    killed = stats["killed"]
    survived = stats["survived"]
    timeout = stats["timeout"]
    total = stats["total"]
    incomplete = (
        stats["no_tests"]
        + stats["skipped"]
        + stats["suspicious"]
        + stats["timeout"]
        + stats["check_was_interrupted_by_user"]
        + stats["segfault"]
    )
    if total <= 0:
        return {
            "name": "mutmut",
            "status": "error",
            "summary": "mutmut produced zero mutants",
            "raw_returncode": code,
            "raw_results_returncode": res_code,
            "raw_stdout": "\n\n".join(output_chunks),
            "raw_stderr": "\n\n".join(error_chunks),
        }
    if missing_meta:
        return {
            "name": "mutmut",
            "status": "error",
            "summary": "mutmut did not cover changed Python file(s): " + ", ".join(missing_meta),
            "raw_returncode": code,
            "raw_results_returncode": res_code,
            "raw_stdout": "\n\n".join(output_chunks),
            "raw_stderr": "\n\n".join(error_chunks),
        }
    for line in (res_out or "").splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.match(r"^(?P<name>.+):\s*(?P<status>[a-z ]+)$", line, re.I)
        if not match:
            continue
        mutant_name = match.group("name").strip()
        mutant_status = match.group("status").strip().lower()
        if mutant_status in {"survived", "no tests", "timeout", "suspicious", "segfault"}:
            rec = failure(
                name=f"mutmut::{mutant_name}",
                detail=f"Mutant status: {mutant_status}",
                location=mutant_name,
            )
            rec["rule_code"] = "mutmut-" + mutant_status.replace(" ", "-")
            findings.append(rec)
    score = (killed / total) * 100 if total > 0 else 0.0

    if code != 0 or export_code != 0 or res_code != 0 or incomplete:
        failures.append(failure(
            name="mutmut::incomplete-run",
            detail=(
                f"run={code} export={export_code} results={res_code} "
                f"incomplete_mutants={incomplete}"
            ),
            signature="mutmut-incomplete-run",
        ))
    if score < threshold:
        failures.append(failure(
            name="mutmut::score-threshold",
            detail=f"mutation score {score:.1f}% is below required {threshold}%",
            signature="mutmut-score-threshold",
        ))
    status = "pass" if score >= threshold and not failures else "fail"
    stamp_signatures(failures, "mutation",
                     hints={"language": "py", "project_root": str(project_root)})
    return {
        "name": "mutmut",
        "status": status,
        "summary": f"score={score:.1f}% killed={killed} survived={survived} timeout={timeout} total={total}",
        "raw_returncode": code,
        "failures": failures,
        "raw_stdout": "\n\n".join(output_chunks),
        "raw_stderr": "\n\n".join(error_chunks),
        "raw_results_returncode": res_code,
        "extra": {
            "mutationScore": round(score, 2),
            "killed": killed, "survived": survived, "timeout": timeout, "total": total,
            "threshold_break": threshold,
            "cicd_stats": stats,
            "findings": findings,
            "unit_test_selection": unit_tests,
        },
    }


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
        write_json(gate_dir / "report.json",
                   gate_result(GATE_NAME, "error",
                               start_time=iso_now(), end_time=iso_now(),
                               duration_s=0.0,
                               summary="plan.json missing — classify_diff.py did not run"))
        return 1
    plan = read_json(plan_path)
    try:
        threshold, threshold_source, mutation_enforced, planned_phase = _contract_threshold(evidence)
    except Exception as exc:
        write_json(
            gate_dir / "report.json",
            gate_result(
                GATE_NAME,
                "error",
                start_time=iso_now(),
                end_time=iso_now(),
                duration_s=0.0,
                summary=f"mutation threshold contract is invalid: {exc}",
            ),
        )
        return 1

    change_class = plan.get("change_class") or "unknown"
    if change_class in ("docs-only", "config-only", "no-diff"):
        write_json(gate_dir / "report.json",
                   gate_result(GATE_NAME, "skip",
                               start_time=iso_now(), end_time=iso_now(),
                               duration_s=0.0,
                               summary=f"skipped: change_class={change_class}",
                               skip_reason=f"change_class={change_class}"))
        write_logs(gate_dir, "", "")
        return 0

    # Ambient tool presence is not authorization to activate a future-stage
    # gate. Phase 2's level contract deliberately plans mutation for Phase 3; a
    # global mutmut/Stryker install must not turn that disclosure into a
    # 25-minute blocking run or a terminal reauthor cycle. A project that
    # installed its own engine has opted in, and its stage runs at the level's
    # threshold. Quick carries no mutation stage, so nothing runs there.
    opted_in = (
        _project_engines(project_root)
        if not mutation_enforced and threshold_source == "level-contract.json"
        else {}
    )
    if not mutation_enforced and not opted_in:
        with Stopwatch() as sw:
            pass
        summary = (
            "skipped: this level doesn't require mutation"
            if threshold_source != "level-contract.json"
            else "skipped: mutation isn't enforced at this level and the project has no "
            "mutation tool of its own (mutmut in its .venv, or Stryker in node_modules)"
        )
        result = gate_result(
            GATE_NAME,
            "skip",
            start_time=sw.start_iso,
            end_time=sw.end_iso,
            duration_s=sw.duration_s,
            summary=summary,
            skip_reason=(
                f"level-contract planned-phase={planned_phase}; enforced_now=false"
            ),
            extra={
                "thresholds": {
                    "break": threshold,
                    "low": DEFAULT_LOW,
                    "high": DEFAULT_HIGH,
                    "source": threshold_source,
                    "contract_enforced_now": False,
                    "planned_phase": planned_phase,
                },
                "scope_files": [],
                "scope_source": "not-run-future-stage",
                "language_dispositions": {},
            },
        )
        write_json(gate_dir / "report.json", result)
        write_logs(gate_dir, "", "")
        return 0

    # Mutation only runs after unit passes
    unit_ok, unit_status = _unit_passed_or_skipped(evidence)
    if not unit_ok:
        write_json(gate_dir / "report.json",
                   gate_result(GATE_NAME, "skip",
                               start_time=iso_now(), end_time=iso_now(),
                               duration_s=0.0,
                               summary=f"skipped: unit gate status={unit_status} (mutation only runs after unit passes)",
                               skip_reason=f"unit-status={unit_status}"))
        write_logs(gate_dir, "", "")
        return 0

    tools: list[dict] = []
    failures_agg: list[dict] = []
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    repo_root = Path(plan.get("repo_root") or project_root).resolve()
    try:
        current_files = _current_project_files(plan, project_root, repo_root)
    except Exception as exc:
        write_json(
            gate_dir / "report.json",
            gate_result(
                GATE_NAME,
                "error",
                start_time=iso_now(),
                end_time=iso_now(),
                duration_s=0.0,
                summary=f"could not recompute current mutation scope: {exc}",
            ),
        )
        return 1
    py_files = _changed_py(current_files)
    js_files = _changed_js(current_files)
    language_dispositions: dict[str, dict] = {}

    with Stopwatch() as sw:
        # Python branch
        if py_files:
            mut_avail = (
                check_tool("mutmut") if mutation_enforced
                else {"installed": "python" in opted_in,
                      "install_hint": "install mutmut in the project's .venv"}
            )
            if mut_avail["installed"]:
                rec = _run_mutmut(
                    py_files, project_root, gate_dir, threshold, opted_in.get("python")
                )
                tools.append({k: v for k, v in rec.items() if k not in ("raw_stdout", "raw_stderr", "failures")})
                stdout_chunks.append(f"# mutmut\n{rec.get('raw_stdout', '')}")
                stderr_chunks.append(f"# mutmut\n{rec.get('raw_stderr', '')}")
                failures_agg.extend(rec.get("failures") or [])
                language_dispositions["python"] = {
                    "files": sorted(py_files),
                    "engine": "mutmut",
                    "status": rec.get("status"),
                }
            else:
                tools.append({"name": "mutmut", "status": "skip",
                              "summary": "mutmut not installed",
                              "install_hint": mut_avail.get("install_hint")})
                language_dispositions["python"] = {
                    "files": sorted(py_files),
                    "engine": "mutmut",
                    "status": "unavailable",
                }

        # JS branch
        if js_files:
            stry_avail = (
                check_tool("stryker", project_root=project_root) if mutation_enforced
                else {"installed": "javascript" in opted_in,
                      "install_hint": "npm install --save-dev @stryker-mutator/core"}
            )
            if stry_avail["installed"]:
                rec = _run_stryker(js_files, project_root, gate_dir, threshold)
                tools.append({k: v for k, v in rec.items() if k not in ("raw_stdout", "raw_stderr", "failures")})
                stdout_chunks.append(f"# stryker\n{rec.get('raw_stdout', '')}")
                stderr_chunks.append(f"# stryker\n{rec.get('raw_stderr', '')}")
                failures_agg.extend(rec.get("failures") or [])
                language_dispositions["javascript"] = {
                    "files": sorted(js_files),
                    "engine": "stryker",
                    "status": rec.get("status"),
                }
            else:
                tools.append({"name": "stryker", "status": "skip",
                              "summary": "stryker not installed",
                              "install_hint": stry_avail.get("install_hint")})
                language_dispositions["javascript"] = {
                    "files": sorted(js_files),
                    "engine": "stryker",
                    "status": "unavailable",
                }

        if not py_files and not js_files:
            with_skip = gate_result(GATE_NAME, "skip",
                                    start_time=sw.start_iso, end_time=sw.end_iso,
                                    duration_s=sw.duration_s,
                                    summary="no Python or JS source files changed",
                                    skip_reason="no source files in diff")
            write_json(gate_dir / "report.json", with_skip)
            write_logs(gate_dir, "", "")
            return 0

    ran = [t for t in tools if t.get("status") in ("pass", "fail")]
    errors = [t for t in tools if t.get("status") == "error"]
    missing_languages = []
    if py_files and not any(t.get("name") == "mutmut" for t in ran):
        missing_languages.append("python")
    if js_files and not any(t.get("name") == "stryker" for t in ran):
        missing_languages.append("js")
    if errors:
        status = "error"
        summary = "; ".join(f"{t['name']}: {t.get('summary', '')}" for t in errors)
        skip_reason = None
    elif missing_languages and mutation_enforced:
        status = "error"
        summary = "no completed mutation engine for changed language(s): " + ", ".join(missing_languages)
        skip_reason = None
    elif not ran:
        status = "skip"
        summary = "no mutation tools available — install stryker (JS) or mutmut (Python)"
        skip_reason = "no mutation tools installed"
    else:
        any_fail = any(t.get("status") == "fail" for t in ran)
        status = "fail" if any_fail else "pass"
        summary = "; ".join(f"{t['name']}: {t.get('summary', '')}" for t in ran)
        if missing_languages:
            summary += (
                "; non-enforced unavailable language engine(s): "
                + ", ".join(missing_languages)
            )
        skip_reason = None

    write_logs(gate_dir, "\n\n".join(stdout_chunks), "\n\n".join(stderr_chunks))

    result = gate_result(
        GATE_NAME, status,
        start_time=sw.start_iso, end_time=sw.end_iso, duration_s=sw.duration_s,
        summary=summary,
        artifacts=[str(gate_dir / "stdout.log"), str(gate_dir / "stderr.log")],
        failures=failures_agg,
        skip_reason=skip_reason,
        tools=tools,
        extra={
            "thresholds": {
                "break": threshold,
                "low": DEFAULT_LOW,
                "high": DEFAULT_HIGH,
                "source": threshold_source,
                "contract_enforced_now": mutation_enforced,
                "planned_phase": planned_phase,
            },
            "scope_files": sorted(set(py_files + js_files)),
            "scope_source": "baseline-to-current-tree",
            "language_dispositions": language_dispositions,
        },
    )
    write_json(gate_dir / "report.json", result)
    return 0 if status in ("pass", "skip") else 1


if __name__ == "__main__":
    raise SystemExit(main())
