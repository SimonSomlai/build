"""
Static gate: type checking + linting for Python and JS/TS.

Reads {evidence_dir}/plan.json to know what changed. Runs scoped to the
changed files where possible, falls back to whole-project when the tool
doesn't support scoping cleanly.

Outputs:
  {evidence_dir}/static/report.json
  {evidence_dir}/static/stdout.log
  {evidence_dir}/static/stderr.log

Exit codes:
  0 — pass (or skipped per plan)
  1 — fail
"""

from __future__ import annotations

import argparse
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


GATE_NAME = "static"


def _changed_py(plan: dict) -> list[str]:
    files: list[str] = []
    for bucket in ("backend", "script", "test"):
        for f in plan["buckets"].get(bucket, []) or []:
            if f.endswith(".py"):
                files.append(f)
    return files


def _changed_js(plan: dict) -> list[str]:
    files: list[str] = []
    for bucket in ("frontend", "test"):
        for f in plan["buckets"].get(bucket, []) or []:
            if f.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
                files.append(f)
    return files


def _rel_to_project(files: list[str], project_root: Path, repo_root: Path | None) -> list[str]:
    """Files in plan.json are repo-root relative — re-anchor to project root."""
    if repo_root is None or repo_root == project_root:
        return files
    out: list[str] = []
    rel_prefix = str(project_root.relative_to(repo_root)) + "/" if str(project_root) != str(repo_root) else ""
    for f in files:
        if rel_prefix and f.startswith(rel_prefix):
            out.append(f[len(rel_prefix):])
        else:
            out.append(f)
    return out


def _project_relative_existing(files: list[str], project_root: Path) -> list[str]:
    return [f for f in files if (project_root / f).exists()]


def _tool_targets(files: list[str]) -> list[str]:
    """Make root-level leading-dash files unambiguous to checker CLIs."""
    return [f"./{path}" if path.startswith("-") else path for path in files]


def _current_project_files(plan: dict, project_root: Path, repo_root: Path) -> list[str]:
    """Recompute baseline-to-now scope so a late fixer cannot add unchecked code."""
    baseline = plan.get("baseline")
    if not baseline or baseline == "full-scan":
        return _rel_to_project(list(plan.get("files") or []), project_root, repo_root)
    rel = project_root.relative_to(repo_root).as_posix()
    scope = [] if rel == "." else ["--", rel]
    commands = [
        ["git", "diff", "--name-only", "-z", baseline, "HEAD", *scope],
        ["git", "diff", "--name-only", "-z", *scope],
        ["git", "diff", "--cached", "--name-only", "-z", *scope],
        ["git", "ls-files", "--others", "--exclude-standard", "-z", *scope],
    ]
    files: list[str] = []
    for command in commands:
        code, out, err = run_subprocess(command, cwd=repo_root, timeout=30)
        if code != 0:
            raise RuntimeError(f"static scope command failed: {command!r}: {err}")
        files.extend(path for path in out.split("\0") if path)
    return _rel_to_project(list(dict.fromkeys(files)), project_root, repo_root)


# ---------------------------------------------------------------------------
# Python tools
# ---------------------------------------------------------------------------

def run_ruff(files: list[str], project_root: Path) -> dict | None:
    """Return tool record or None if ruff not available."""
    ruff = which("ruff")
    if not ruff:
        return None
    targets = _tool_targets(files) if files else ["."]
    code, out, err = run_subprocess([ruff, "check", "--output-format=json", *targets], cwd=project_root, timeout=120)
    failures: list[dict] = []
    if code == 127:
        return {"name": "ruff", "status": "skip", "summary": "ruff not callable", "raw_returncode": code}
    # ruff returns non-zero on findings; output is JSON array of issues
    parsed = False
    try:
        import json as _json
        issues = _json.loads(out)
        if not isinstance(issues, list):
            raise ValueError("ruff JSON root is not an array")
        parsed = True
    except Exception:
        issues = []
    for iss in issues:
        loc = iss.get("location") or {}
        failures.append(
            failure(
                name=f"ruff::{iss.get('code') or 'lint'}",
                detail=iss.get("message") or "ruff issue",
                location=f"{iss.get('filename')}:{loc.get('row')}:{loc.get('column')}",
                signature=str(iss.get("code") or "ruff-lint"),
            )
        )
    if not parsed or code not in {0, 1} or (code == 1 and not issues):
        status = "error"
        summary = f"ruff did not produce coherent JSON (exit {code})"
    else:
        status = "pass" if code == 0 and not issues else "fail"
        summary = f"{len(issues)} issue(s)"
    stamp_signatures(failures, "static", hints={"tool": "ruff", "project_root": str(project_root)})
    return {
        "name": "ruff",
        "status": status,
        "summary": summary,
        "raw_returncode": code,
        "failures": failures,
        "raw_stdout": out,
        "raw_stderr": err,
    }


_PYRIGHT_LINE_RE = re.compile(r"^(?P<path>[^:]+):(?P<line>\d+):(?P<col>\d+) - (?P<severity>error|warning|information): (?P<msg>.*)$")


def run_pyright(files: list[str], project_root: Path) -> dict | None:
    pyright = which("pyright")
    if not pyright:
        return None
    targets = _tool_targets(files) if files else ["."]
    code, out, err = run_subprocess([pyright, "--outputjson", *targets], cwd=project_root, timeout=180)
    failures: list[dict] = []
    summary = ""
    parsed = False
    try:
        import json as _json
        data = _json.loads(out)
        if not isinstance(data, dict) or not isinstance(data.get("generalDiagnostics"), list):
            raise ValueError("pyright JSON is missing generalDiagnostics")
        parsed = True
        diags = data["generalDiagnostics"]
        errors = [d for d in diags if d.get("severity") == "error"]
        for d in errors:
            r = d.get("range", {}).get("start", {})
            failures.append(
                failure(
                    name="pyright::type-error",
                    detail=d.get("message") or "type error",
                    location=f"{d.get('file')}:{r.get('line', 0) + 1}:{r.get('character', 0) + 1}",
                    signature="pyright-type-error",
                )
            )
        n = len(errors)
        summary = f"{n} type error(s)"
    except Exception:
        summary = f"pyright did not produce parseable JSON (exit {code})"
    if not parsed or (code != 0 and not failures):
        status = "error"
    else:
        status = "pass" if code == 0 and not failures else "fail"
    stamp_signatures(failures, "static", hints={"tool": "pyright", "project_root": str(project_root)})
    return {
        "name": "pyright",
        "status": status,
        "summary": summary,
        "raw_returncode": code,
        "failures": failures,
        "raw_stdout": out,
        "raw_stderr": err,
    }


def run_mypy(files: list[str], project_root: Path) -> dict | None:
    mypy = which("mypy")
    if not mypy:
        return None
    targets = _tool_targets(files) if files else ["."]
    code, out, err = run_subprocess([mypy, "--no-color-output", *targets], cwd=project_root, timeout=180)
    failures: list[dict] = []
    for line in (out or "").splitlines():
        if ": error:" in line:
            failures.append(
                failure(
                    name="mypy::type-error",
                    detail=line.split(": error:", 1)[1].strip(),
                    location=line.split(":", 2)[0] + ":" + line.split(":", 2)[1] if line.count(":") >= 2 else None,
                    signature="mypy-type-error",
                )
            )
    status = "pass" if code == 0 else "fail"
    stamp_signatures(failures, "static", hints={"tool": "mypy", "project_root": str(project_root)})
    return {
        "name": "mypy",
        "status": status,
        "summary": f"{len(failures)} error(s)",
        "raw_returncode": code,
        "failures": failures,
        "raw_stdout": out,
        "raw_stderr": err,
    }


# ---------------------------------------------------------------------------
# JS/TS tools
# ---------------------------------------------------------------------------

def has_tsconfig(project_root: Path) -> bool:
    return (project_root / "tsconfig.json").exists()


def run_tsc(project_root: Path) -> dict | None:
    if not has_tsconfig(project_root):
        return None
    npx = which("npx")
    if not npx:
        return None
    code, out, err = run_subprocess([npx, "--no-install", "tsc", "--noEmit"], cwd=project_root, timeout=300)
    failures: list[dict] = []
    for line in (out or "").splitlines():
        # Pattern: path/to/file.ts(12,5): error TS2304: Cannot find name 'foo'.
        m = re.match(r"^(?P<path>[^(]+)\((?P<line>\d+),(?P<col>\d+)\): error (?P<code>TS\d+): (?P<msg>.*)$", line.strip())
        if m:
            failures.append(
                failure(
                    name=f"tsc::{m.group('code')}",
                    detail=m.group("msg"),
                    location=f"{m.group('path')}:{m.group('line')}:{m.group('col')}",
                    signature=m.group("code"),
                )
            )
    status = "pass" if code == 0 and not failures else "fail"
    stamp_signatures(failures, "static", hints={"tool": "tsc", "project_root": str(project_root)})
    return {
        "name": "tsc",
        "status": status,
        "summary": f"{len(failures)} type error(s)",
        "raw_returncode": code,
        "failures": failures,
        "raw_stdout": out,
        "raw_stderr": err,
    }


def run_eslint(files: list[str], project_root: Path) -> dict | None:
    npx = which("npx")
    if not npx:
        return None
    # Only run if eslint config is present
    eslint_configs = ["eslint.config.js", "eslint.config.mjs", ".eslintrc", ".eslintrc.js", ".eslintrc.json", ".eslintrc.cjs"]
    if not any((project_root / c).exists() for c in eslint_configs):
        return None
    targets = _tool_targets(files) if files else ["."]
    code, out, err = run_subprocess([npx, "--no-install", "eslint", "--format=json", *targets], cwd=project_root, timeout=180)
    failures: list[dict] = []
    parsed = False
    results = []
    try:
        import json as _json
        results = _json.loads(out)
        if not isinstance(results, list):
            raise ValueError("eslint JSON root is not an array")
        parsed = True
        for r in results:
            for msg in r.get("messages", []):
                if msg.get("severity") == 2:  # errors only
                    failures.append(
                        failure(
                            name=f"eslint::{msg.get('ruleId') or 'error'}",
                            detail=msg.get("message") or "eslint error",
                            location=f"{r.get('filePath')}:{msg.get('line')}:{msg.get('column')}",
                            signature=msg.get("ruleId") or "eslint-error",
                        )
                    )
    except Exception:
        results = []
    if not parsed or code not in {0, 1} or (code == 1 and not failures):
        status = "error"
        summary = f"eslint did not produce coherent JSON (exit {code})"
    else:
        status = "pass" if code == 0 and not failures else "fail"
        summary = f"{len(failures)} error(s)"
    stamp_signatures(failures, "static", hints={"tool": "eslint", "project_root": str(project_root)})
    return {
        "name": "eslint",
        "status": status,
        "summary": summary,
        "raw_returncode": code,
        "failures": failures,
        "raw_stdout": out,
        "raw_stderr": err,
    }


def run_node_check(files: list[str], project_root: Path) -> dict | None:
    """Exit-bound syntax coverage for plain JS projects with no lint config."""
    targets = [path for path in files if Path(path).suffix.lower() in {".js", ".mjs", ".cjs"}]
    if not targets:
        return None
    node = which("node")
    if not node:
        return None
    failures: list[dict] = []
    stdout: list[str] = []
    stderr: list[str] = []
    for target in targets:
        code, out, err = run_subprocess(
            [node, "--check", *_tool_targets([target])], cwd=project_root, timeout=120
        )
        stdout.append(f"# {target}\n{out}")
        stderr.append(f"# {target}\n{err}")
        if code != 0:
            failures.append(failure(
                name=f"node-check::{target}",
                detail=(err or out or f"node --check exited {code}").strip(),
                location=target,
                signature="node-check-failure",
            ))
    stamp_signatures(
        failures,
        "static",
        hints={"tool": "node-check", "project_root": str(project_root)},
    )
    return {
        "name": "node-check",
        "status": "pass" if not failures else "fail",
        "summary": f"{len(targets)} file(s) syntax-checked; {len(failures)} failed",
        "raw_returncode": 0 if not failures else 1,
        "failures": failures,
        "raw_stdout": "\n\n".join(stdout),
        "raw_stderr": "\n\n".join(stderr),
    }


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

    repo_root = Path(plan["repo_root"]).resolve() if plan.get("repo_root") else project_root
    try:
        current_files = _current_project_files(plan, project_root, repo_root)
    except Exception as exc:
        result = gate_result(
            GATE_NAME,
            "error",
            start_time=iso_now(),
            end_time=iso_now(),
            duration_s=0.0,
            summary=f"could not recompute current static-check scope: {exc}",
            failures=[failure(
                name="static::scope",
                detail=str(exc),
                signature="static-scope-error",
            )],
        )
        write_json(gate_dir / "report.json", result)
        return 1
    current_plan = {"buckets": {}}
    for path in current_files:
        suffix = Path(path).suffix.lower()
        if suffix == ".py":
            current_plan["buckets"].setdefault("backend", []).append(path)
        elif suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}:
            current_plan["buckets"].setdefault("frontend", []).append(path)
    py_files = _project_relative_existing(_changed_py(current_plan), project_root)
    js_files = _project_relative_existing(_changed_js(current_plan), project_root)

    tools: list[dict] = []
    failures_agg: list[dict] = []
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    with Stopwatch() as sw:
        # Python branch: prefer pyright, fall back to mypy; always run ruff if present
        if py_files:
            pyright_rec = run_pyright(py_files, project_root)
            if pyright_rec:
                tools.append({k: v for k, v in pyright_rec.items() if k not in ("raw_stdout", "raw_stderr", "failures")})
                stdout_chunks.append(f"# pyright\n{pyright_rec.get('raw_stdout', '')}")
                stderr_chunks.append(f"# pyright\n{pyright_rec.get('raw_stderr', '')}")
                failures_agg.extend(pyright_rec.get("failures", []))
            else:
                mypy_rec = run_mypy(py_files, project_root)
                if mypy_rec:
                    tools.append({k: v for k, v in mypy_rec.items() if k not in ("raw_stdout", "raw_stderr", "failures")})
                    stdout_chunks.append(f"# mypy\n{mypy_rec.get('raw_stdout', '')}")
                    stderr_chunks.append(f"# mypy\n{mypy_rec.get('raw_stderr', '')}")
                    failures_agg.extend(mypy_rec.get("failures", []))
                else:
                    tools.append({"name": "python-typecheck", "status": "skip", "summary": "no pyright/mypy on PATH"})

            ruff_rec = run_ruff(py_files, project_root)
            if ruff_rec:
                tools.append({k: v for k, v in ruff_rec.items() if k not in ("raw_stdout", "raw_stderr", "failures")})
                stdout_chunks.append(f"# ruff\n{ruff_rec.get('raw_stdout', '')}")
                stderr_chunks.append(f"# ruff\n{ruff_rec.get('raw_stderr', '')}")
                failures_agg.extend(ruff_rec.get("failures", []))
            else:
                tools.append({"name": "ruff", "status": "skip", "summary": "ruff not on PATH"})

        # JS/TS branch
        if js_files and (plan["stack"]["has_ts"] or has_tsconfig(project_root)):
            tsc_rec = run_tsc(project_root)
            if tsc_rec:
                tools.append({k: v for k, v in tsc_rec.items() if k not in ("raw_stdout", "raw_stderr", "failures")})
                stdout_chunks.append(f"# tsc\n{tsc_rec.get('raw_stdout', '')}")
                stderr_chunks.append(f"# tsc\n{tsc_rec.get('raw_stderr', '')}")
                failures_agg.extend(tsc_rec.get("failures", []))
            else:
                tools.append({"name": "tsc", "status": "skip", "summary": "tsc not runnable (no npx or no tsconfig.json)"})

        if js_files:
            eslint_rec = run_eslint(js_files, project_root)
            if eslint_rec:
                tools.append({k: v for k, v in eslint_rec.items() if k not in ("raw_stdout", "raw_stderr", "failures")})
                stdout_chunks.append(f"# eslint\n{eslint_rec.get('raw_stdout', '')}")
                stderr_chunks.append(f"# eslint\n{eslint_rec.get('raw_stderr', '')}")
                failures_agg.extend(eslint_rec.get("failures", []))
            else:
                tools.append({"name": "eslint", "status": "skip", "summary": "eslint not configured for this project"})

            node_rec = run_node_check(js_files, project_root)
            if node_rec:
                tools.append({k: v for k, v in node_rec.items() if k not in ("raw_stdout", "raw_stderr", "failures")})
                stdout_chunks.append(f"# node --check\n{node_rec.get('raw_stdout', '')}")
                stderr_chunks.append(f"# node --check\n{node_rec.get('raw_stderr', '')}")
                failures_agg.extend(node_rec.get("failures", []))
            elif not any(Path(path).suffix.lower() in {".js", ".mjs", ".cjs"} for path in js_files):
                tools.append({"name": "node-check", "status": "skip", "summary": "no plain JavaScript files"})
            else:
                tools.append({"name": "node-check", "status": "skip", "summary": "node not on PATH"})

    ran = [t for t in tools if t.get("status") in ("pass", "fail")]
    errors = [t for t in tools if t.get("status") == "error"]
    python_checker_names = {"pyright", "mypy", "ruff"}
    js_checker_names = {"tsc", "eslint", "node-check"}
    missing_languages = []
    if py_files and not any(t.get("name") in python_checker_names for t in ran):
        missing_languages.append("python")
    if js_files and not any(t.get("name") in js_checker_names for t in ran):
        missing_languages.append("js")
    if errors:
        status = "error"
        summary = "static checker infrastructure error: " + ", ".join(
            f"{t['name']}: {t.get('summary', '')}" for t in errors
        )
        skip_reason = None
    elif missing_languages:
        status = "error"
        summary = "no successful static checker for changed language(s): " + ", ".join(missing_languages)
        skip_reason = None
    elif not ran:
        status = "skip"
        summary = "no static checkers available — install pyright/ruff (Python) or eslint/tsc (JS)"
        skip_reason = "no static tools available on PATH"
    else:
        any_fail = any(t.get("status") == "fail" for t in ran)
        status = "fail" if any_fail else "pass"
        summary = ", ".join(f"{t['name']}: {t.get('summary', '')}" for t in ran)
        skip_reason = None

    write_logs(gate_dir, "\n\n".join(stdout_chunks), "\n\n".join(stderr_chunks))

    # Language-aware receipt: the controller can tell a real pass (a checker ran
    # over files) from a hollow one, and from a legit not-applicable (a JS-only
    # diff has no .py for pyright — that's not-applicable, not a skip or a fail).
    languages_present = []
    if py_files:
        languages_present.append("python")
    if js_files:
        languages_present.append("js")

    result = gate_result(
        GATE_NAME, status,
        start_time=sw.start_iso, end_time=sw.end_iso, duration_s=sw.duration_s,
        summary=summary,
        artifacts=[str(gate_dir / "stdout.log"), str(gate_dir / "stderr.log")],
        failures=failures_agg,
        skip_reason=skip_reason,
        tools=tools,
        extra={
            "files_checked": len(py_files) + len(js_files),
            "checkers_ran": [t["name"] for t in ran],
            "languages_present": languages_present,
            "scope_files": sorted(set(py_files + js_files)),
            "scope_source": "baseline-to-current-tree",
        },
    )
    write_json(gate_dir / "report.json", result)

    return 0 if status in ("pass", "skip") else 1


if __name__ == "__main__":
    raise SystemExit(main())
