"""
Classify the diff between HEAD and the last green test run.

Outputs:
  {evidence_dir}/plan.json  — machine-readable classification
  {evidence_dir}/plan.md    — human-readable summary

Resolution order for the diff baseline:
  1. test/last-green git tag (preferred)
  2. HEAD~1 (fallback for projects without a prior /test run)
  3. Full project scan (fallback for projects with no commit history)

Classification per file uses extension + path heuristics:
  .py                 -> backend (unless under tests/ then test)
  .ts/.tsx/.js/.jsx   -> frontend
  .css/.scss          -> frontend
  .html               -> frontend
  .sql                -> schema
  migrations/         -> schema
  .md/.txt/.rst       -> docs
  config-y extensions -> config (.toml, .yaml, .yml, .json, .ini, .cfg, .env*)

A change_class is computed from the union:
  docs-only           -> no code change
  config-only         -> only configs/.env (no docs, no code)
  backend-only        -> only backend (+ optional tests/docs)
  frontend-only       -> only frontend (+ optional tests/docs)
  schema-only         -> only schema (+ optional docs)
  mixed               -> anything else (the common case)
  no-diff             -> baseline produced no files (e.g. clean tree vs last-green)
"""

from __future__ import annotations

import argparse
import ast
import os
import sys
from pathlib import Path

# Allow `python classify_diff.py` to import common.py from the same directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import level  # noqa: E402
from common import iso_now, run_subprocess, write_json  # noqa: E402


CODE_BACKEND = {".py"}
CODE_FRONTEND = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte", ".css", ".scss", ".html"}
SCHEMA_EXT = {".sql"}
DOC_EXT = {".md", ".txt", ".rst", ".adoc"}
CONFIG_EXT = {".toml", ".yaml", ".yml", ".json", ".ini", ".cfg"}


def git_root(cwd: Path | None = None) -> Path | None:
    code, out, _ = run_subprocess(["git", "rev-parse", "--show-toplevel"], cwd=cwd, timeout=10)
    if code != 0:
        return None
    return Path(out.strip())


def tag_exists(tag: str, cwd: Path | None = None) -> bool:
    code, out, _ = run_subprocess(["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"], cwd=cwd, timeout=10)
    return code == 0 and bool(out.strip())


def commit_exists(rev: str, cwd: Path | None = None) -> bool:
    code, _, _ = run_subprocess(["git", "rev-parse", "--verify", "--quiet", rev], cwd=cwd, timeout=10)
    return code == 0


def head_commit(cwd: Path | None = None) -> str | None:
    code, out, _ = run_subprocess(["git", "rev-parse", "HEAD"], cwd=cwd, timeout=10)
    return out.strip() if code == 0 else None


def head_short(cwd: Path | None = None) -> str | None:
    code, out, _ = run_subprocess(["git", "rev-parse", "--short", "HEAD"], cwd=cwd, timeout=10)
    return out.strip() if code == 0 else None


def head_subject(cwd: Path | None = None) -> str | None:
    code, out, _ = run_subprocess(["git", "log", "-1", "--pretty=%s"], cwd=cwd, timeout=10)
    return out.strip() if code == 0 else None


def diff_files(baseline: str, project_root: Path, repo_root: Path) -> list[str]:
    """git diff --name-only baseline...HEAD scoped to project_root."""
    rel = os.path.relpath(project_root, repo_root)
    cmd = ["git", "diff", "--name-only", "-z", baseline, "HEAD"]
    if rel != ".":
        cmd.extend(["--", rel])
    code, out, err = run_subprocess(cmd, cwd=repo_root, timeout=30)
    if code != 0:
        raise RuntimeError(f"git diff file enumeration failed: {err or out}")
    files = [value for value in out.split("\0") if value]
    return files


def changed_line_count(baseline: str | None, project_root: Path, repo_root: Path) -> int:
    """Coarse added+deleted line count over the working set (committed range +
    working tree). Used only as a size signal (thresholds 80/400), so an
    approximate over-count on overlap is fine. Binary files ('-') are skipped;
    untracked files are counted whole."""
    total = 0
    rel = os.path.relpath(project_root, repo_root)
    scope = [] if rel == "." else ["--", rel]

    code_exts = level.CODE_EXTS | level.SQL_EXTS

    def _sum(numstat_out: str) -> int:
        """Parse ``git diff --numstat -z`` without trusting line delimiters.

        Ordinary records are ``added<TAB>deleted<TAB>path<NUL>``.  Rename and
        copy records leave the first path field empty and append the old and
        new paths as two additional NUL fields.  Splitting on NUL first keeps
        tabs/newlines in a valid filename from lowering the size signal.
        """
        n = 0
        fields = numstat_out.split("\0")
        index = 0
        while index < len(fields):
            record = fields[index]
            index += 1
            if not record:
                continue
            parts = record.split("\t", 2)
            if len(parts) != 3:
                raise RuntimeError("malformed NUL-delimited git numstat record")
            added, deleted, path = parts
            if not path:
                if index + 1 >= len(fields):
                    raise RuntimeError("truncated NUL-delimited git rename record")
                _old_path = fields[index]
                path = fields[index + 1]
                index += 2
            if not path:
                raise RuntimeError("git numstat record has an empty path")
            if added.isdigit() and deleted.isdigit():
                # Count non-test code files only: a large docs/config diff or an
                # authored test suite must not inflate the size signal into heavy.
                if Path(path).suffix.lower() in code_exts and classify_file(path) != "test":
                    n += int(added) + int(deleted)
        return n

    if baseline and baseline not in ("full-scan", "HEAD"):
        code, out, err = run_subprocess(["git", "diff", "--numstat", "-z", baseline, "HEAD", *scope],
                                      cwd=repo_root, timeout=30)
        if code != 0:
            raise RuntimeError(f"git committed numstat failed: {err or out}")
        total += _sum(out)
    for extra in (["git", "diff", "--numstat", "-z", *scope], ["git", "diff", "--cached", "--numstat", "-z", *scope]):
        code, out, err = run_subprocess(extra, cwd=repo_root, timeout=30)
        if code != 0:
            raise RuntimeError(f"git working numstat failed: {err or out}")
        total += _sum(out)
    # Untracked files: count their lines whole.
    ls_args = ["git", "ls-files", "--others", "--exclude-standard", "-z"]
    if scope:
        ls_args.extend(scope)
    code, out, err = run_subprocess(ls_args,
                                  cwd=repo_root, timeout=30)
    if code != 0:
        raise RuntimeError(f"git untracked enumeration failed: {err or out}")
    for f in out.split("\0"):
        if not f:
            continue
        p = repo_root / f
        try:
            resolved = p.resolve(strict=True)
            resolved.relative_to(repo_root.resolve())
            if p.is_symlink() or not p.is_file():
                raise RuntimeError("not a regular file")
            if p.suffix.lower() in code_exts and classify_file(f) != "test":
                total += len(p.read_bytes().decode("utf-8", errors="ignore").splitlines())
        except (OSError, ValueError, RuntimeError) as exc:
            raise RuntimeError(f"could not count untracked file {f}: {exc}") from exc
    return total


def working_tree_changes(project_root: Path, repo_root: Path) -> list[str]:
    """Exact unstaged + staged + nested-untracked project file paths."""
    rel = os.path.relpath(project_root, repo_root)
    files: list[str] = []
    scope = [] if rel == "." else ["--", rel]
    commands = [
        ["git", "diff", "--name-only", "-z", *scope],
        ["git", "diff", "--cached", "--name-only", "-z", *scope],
        ["git", "ls-files", "--others", "--exclude-standard", "-z", *scope],
    ]
    for command in commands:
        code, out, err = run_subprocess(command, cwd=repo_root, timeout=30)
        if code != 0:
            raise RuntimeError(f"working-tree enumeration failed: {command!r}: {err or out}")
        files.extend(value for value in out.split("\0") if value)
    return list(dict.fromkeys(files))


def repo_wide_working_set(baseline: str | None, repo_root: Path) -> list[str]:
    """The UNSCOPED changed-file set for the risk/level decision: committed diff
    since baseline + working tree + untracked, across the whole repo. Gate
    EXECUTION stays project-scoped; the level decision must see repo-root files a
    scoped project imports (e.g. a shared module under the repo's scripts/ used
    by an app) or the security floor silently no-ops on a scoped run."""
    files: list[str] = []

    def exact_names(args: list[str]) -> list[str]:
        command = list(args)
        if "--" in command:
            command.insert(command.index("--"), "-z")
        else:
            command.append("-z")
        code, out, err = run_subprocess(["git", *command], cwd=repo_root, timeout=30)
        if code != 0:
            raise RuntimeError(f"git {' '.join(command)} failed: {err or out}")
        return [value for value in out.split("\0") if value]

    if baseline == "full-scan":
        return sorted(set(exact_names(["ls-files", "--cached", "--others", "--exclude-standard"])))
    if baseline and baseline != "HEAD":
        files.extend(exact_names(["diff", "--name-only", baseline, "HEAD", "--"]))
    files.extend(exact_names(["diff", "--name-only", "--"]))
    files.extend(exact_names(["diff", "--cached", "--name-only", "--"]))
    files.extend(exact_names(["ls-files", "--others", "--exclude-standard"]))
    seen: set[str] = set()
    deduped: list[str] = []
    for f in files:
        if f not in seen:
            seen.add(f)
            deduped.append(f)
    return deduped


def add_patch_lines(result: dict[str, list[str]], diff_out: str) -> None:
    current = None
    in_hunk = False
    for line in diff_out.splitlines():
        if line.startswith("diff --git "):
            current, in_hunk = None, False
        elif not in_hunk and line.startswith("+++ "):
            path = line[4:].removesuffix("\t")
            if path == "/dev/null":
                current = path
                continue
            if path.startswith('"'):
                # core.quotePath=true emits Git's C-quoted UTF-8 bytes.
                path = ast.literal_eval("b" + path).decode("utf-8")
            if not path.startswith("b/"):
                raise RuntimeError("unexpected git patch destination")
            current = path[2:]
        elif line.startswith("@@ "):
            if current == "/dev/null":
                continue
            if current not in result:
                raise RuntimeError(f"patch outside enumerated risk scope: {current!r}")
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            result[current].append(line[1:])


def added_lines_by_file(baseline: str | None, repo_root: Path, risk_files: list[str]) -> dict:
    """Map each risk file -> its ADDED diff lines (committed range + working tree
    + whole untracked files). Danger tokens are matched here, not over full file
    content, so unchanged fixtures don't force a floor."""
    result: dict[str, list[str]] = {f: [] for f in risk_files}

    base = ["git", "-c", "core.quotePath=true", "diff", "-U0", "--no-renames",
            "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/"]
    cmds = []
    if baseline and baseline not in ("full-scan", "HEAD"):
        cmds.append([*base, baseline, "HEAD"])
    cmds.extend([base, [*base, "--cached"]])
    for cmd in cmds:
        code, out, err = run_subprocess(cmd, cwd=repo_root, timeout=30)
        if code != 0:
            raise RuntimeError(f"git diff failed: {err or out}")
        add_patch_lines(result, out)

    # Untracked files: the whole file is "added".
    code, out, err = run_subprocess(["git", "ls-files", "--others", "--exclude-standard", "-z"],
                                  cwd=repo_root, timeout=30)
    if code != 0:
        raise RuntimeError(f"git ls-files --others failed: {err or out}")
    for f in out.split("\0"):
        if not f or f not in result:
            continue
        p = repo_root / f
        try:
            resolved = p.resolve(strict=True)
            resolved.relative_to(repo_root.resolve())
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"unsafe/unreadable untracked path {f}: {exc}") from exc
        if p.is_symlink() or not p.is_file():
            raise RuntimeError(f"untracked path is not a regular file: {f}")
        # The level engine only inspects added lines of code and SQL. Keep
        # every path in the risk inventory, but don't decode media archives
        # that cannot contribute a danger-token signal.
        if p.suffix.lower() not in level.CODE_EXTS | level.SQL_EXTS:
            continue
        try:
            result[f] = p.read_bytes().decode("utf-8", errors="ignore").splitlines()
        except OSError as exc:
            raise RuntimeError(f"could not read untracked path {f}: {exc}") from exc
    return result


def classify_file(path: str) -> str:
    """Return one of: backend, frontend, schema, docs, config, test, script, other."""
    p = path.lower()
    parts = p.split("/")
    name = parts[-1] if parts else p
    ext = "." + name.rsplit(".", 1)[-1] if "." in name else ""

    # .env* — config (capture .env, .env.example, .env.local, etc.)
    if name.startswith(".env"):
        return "config"

    # Path-based hints
    if any(seg in {"tests", "test", "__tests__", "spec", "specs"} for seg in parts[:-1]) or name.startswith("test_") or name.endswith("_test.py") or ".test." in name or ".spec." in name:
        # Tests are still classified by their content's stack so the controller
        # knows whether to run python or node test runners.
        if ext in CODE_FRONTEND:
            return "test"
        if ext == ".py":
            return "test"
        return "test"

    if "migrations" in parts or "migration" in parts:
        return "schema"

    if ext in SCHEMA_EXT:
        return "schema"
    if ext in CODE_BACKEND:
        return "backend"
    if ext in CODE_FRONTEND:
        return "frontend"
    if ext in DOC_EXT:
        return "docs"
    if ext in CONFIG_EXT:
        return "config"

    # Path-only fallbacks
    if "scripts" in parts:
        return "script"
    if "static" in parts or "public" in parts or "assets" in parts:
        return "frontend"
    return "other"


def detect_stack(files: list[str], project_root: Path) -> dict:
    """Detect which stacks are present in the project + diff."""
    has_py_file = any(f.endswith(".py") for f in files)
    has_js_file = any(f.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")) for f in files)

    pkg = (project_root / "package.json").exists()
    pyproj = (project_root / "pyproject.toml").exists() or (project_root / "requirements.txt").exists()
    has_py_project = pyproj or any(project_root.rglob("*.py"))
    has_js_project = pkg or any(project_root.rglob("package.json"))

    return {
        "has_python": has_py_file or has_py_project,
        "has_js": has_js_file or has_js_project,
        "has_ts": any(f.endswith((".ts", ".tsx")) for f in files) or (project_root / "tsconfig.json").exists(),
        "package_json": pkg,
        "pyproject_toml": (project_root / "pyproject.toml").exists(),
        "requirements_txt": (project_root / "requirements.txt").exists(),
        "tsconfig_json": (project_root / "tsconfig.json").exists(),
    }


def compute_change_class(buckets: dict[str, list[str]]) -> str:
    has_backend = bool(buckets.get("backend"))
    has_frontend = bool(buckets.get("frontend"))
    has_schema = bool(buckets.get("schema"))
    has_docs = bool(buckets.get("docs"))
    has_config = bool(buckets.get("config"))
    has_test = bool(buckets.get("test"))
    has_script = bool(buckets.get("script"))
    has_other = bool(buckets.get("other"))

    has_any_code = has_backend or has_frontend or has_schema or has_script or has_test
    has_any_change = has_any_code or has_docs or has_config or has_other

    if not has_any_change:
        return "no-diff"
    if has_docs and not (has_any_code or has_config or has_other):
        return "docs-only"
    if has_config and not (has_any_code or has_docs or has_other):
        return "config-only"
    if has_schema and not (has_backend or has_frontend or has_script):
        return "schema-only"
    if has_backend and not (has_frontend or has_schema):
        return "backend-only"
    if has_frontend and not (has_backend or has_schema):
        return "frontend-only"
    return "mixed"


def has_tests_dir(project_root: Path) -> bool:
    """Heuristic: any test infrastructure visible at the project root."""
    candidates = [
        project_root / "tests",
        project_root / "test",
        project_root / "__tests__",
        project_root / "spec",
        project_root / "specs",
    ]
    return any(c.exists() and c.is_dir() for c in candidates)


def build_plan(project_root: Path, evidence_dir: Path, base: str | None = None) -> dict:
    project_root = project_root.resolve()
    repo_root = git_root(cwd=project_root)

    baseline_used = None
    files: list[str] = []
    fallback_note: str | None = None

    if repo_root is None:
        # Not in a git repo at all — full project scan as a last resort.
        baseline_used = "full-scan"
        fallback_note = "Not inside a git repository — scanning project files."
        for path in project_root.rglob("*"):
            if path.is_file() and ".git" not in path.parts and "_evidence" not in path.parts:
                files.append(str(path.relative_to(project_root)))
    elif base:
        # Explicit baseline: verify everything since <ref>. The lever for
        # already-committed / legacy code, where the tree is clean and the
        # default HEAD~1 would classify as no-diff and skip every gate.
        # A base that doesn't resolve stops the run: falling back to
        # test/last-green would quietly check a different range.
        if not commit_exists(f"{base}^{{commit}}", cwd=repo_root):
            raise SystemExit(f"--base {base} doesn't resolve to a commit in this repo")
        baseline_used = base
        fallback_note = f"explicit --base {base}."
        files = diff_files(base, project_root, repo_root)
    else:
        if tag_exists("test/last-green", cwd=repo_root) and commit_exists("test/last-green", cwd=repo_root):
            baseline_used = "test/last-green"
            files = diff_files("test/last-green", project_root, repo_root)
        elif commit_exists("HEAD~1", cwd=repo_root):
            baseline_used = "HEAD~1"
            fallback_note = "test/last-green tag absent — falling back to HEAD~1."
            files = diff_files("HEAD~1", project_root, repo_root)
        else:
            baseline_used = "HEAD"
            fallback_note = "test/last-green tag absent and no HEAD~1 — falling back to working-tree status."
            files = working_tree_changes(project_root, repo_root)

    # Always union uncommitted working-tree changes (the dirty-tree fix). A dirty
    # tree is part of what the user is testing, so a security-critical edit left
    # uncommitted must never classify as no-diff -> quick -> green. This runs for
    # every branch above (including --base and full-scan-with-repo).
    if repo_root is not None:
        wt = working_tree_changes(project_root, repo_root)
        if wt:
            before = len(files)
            seen = set(files)
            files = files + [f for f in wt if f not in seen]
            added = len(files) - before
            if before == 0 and added:
                fallback_note = ((fallback_note + " ") if fallback_note else "") + \
                    "No committed diff vs baseline — using uncommitted working-tree changes."
            elif added:
                fallback_note = ((fallback_note + " ") if fallback_note else "") + \
                    f"Unioned {added} uncommitted working-tree change(s)."

    # Classify each file
    buckets: dict[str, list[str]] = {}
    for f in files:
        cat = classify_file(f)
        buckets.setdefault(cat, []).append(f)

    change_class = compute_change_class(buckets)
    stack = detect_stack(files, project_root)

    plan = {
        "generated_at": iso_now(),
        "project_root": str(project_root),
        "repo_root": str(repo_root) if repo_root else None,
        "baseline": baseline_used,
        "head_commit": head_commit(cwd=repo_root),
        "head_short": head_short(cwd=repo_root),
        "head_subject": head_subject(cwd=repo_root),
        "fallback_note": fallback_note,
        "change_class": change_class,
        "files": files,
        "buckets": buckets,
        "stack": stack,
        "has_tests_dir": has_tests_dir(project_root),
        "gate_applicability": _gate_applicability(change_class, stack, buckets, project_root),
    }
    return plan


def _gate_applicability(change_class: str, stack: dict, buckets: dict, project_root: Path) -> dict:
    """Decide whether each gate should run for this diff."""
    docs_only = change_class == "docs-only"
    config_only = change_class == "config-only"
    no_diff = change_class == "no-diff"
    backend_only = change_class == "backend-only"

    # Static: skip on docs-only and no-diff.
    static_run = not (docs_only or no_diff)

    # Unit: skip on docs-only and config-only and no-diff.
    unit_run = not (docs_only or config_only or no_diff)

    # Playwright: only when frontend or schema files changed, AND a tests dir
    # exists. Backend-only diffs skip e2e.
    has_frontend_or_schema = bool(buckets.get("frontend")) or bool(buckets.get("schema"))
    pw_run = has_frontend_or_schema and has_tests_dir(project_root) and not docs_only

    # Mutation: any source file changed. Skips on docs-only / config-only / no-diff.
    has_source = bool(buckets.get("backend")) or bool(buckets.get("frontend")) or bool(buckets.get("script"))
    mutation_run = has_source and not (docs_only or config_only or no_diff)

    # Visual / a11y / console: only when frontend changed.
    has_frontend = bool(buckets.get("frontend"))
    frontend_facing_run = has_frontend and not (docs_only or no_diff or backend_only)

    return {
        "static": {
            "run": static_run,
            "skip_reason": None if static_run else f"change_class={change_class}",
        },
        "unit": {
            "run": unit_run,
            "skip_reason": None if unit_run else f"change_class={change_class}",
        },
        "mutation": {
            "run": mutation_run,
            "skip_reason": None if mutation_run else (
                f"change_class={change_class}" if (docs_only or config_only or no_diff)
                else "no source files in diff"
            ),
        },
        "playwright": {
            "run": pw_run,
            "skip_reason": None if pw_run else (
                "no frontend/schema files changed in this diff" if not has_frontend_or_schema
                else "no tests/ directory found in project root"
            ),
        },
        "visual": {
            "run": frontend_facing_run,
            "skip_reason": None if frontend_facing_run else (
                f"change_class={change_class}" if (docs_only or no_diff or backend_only)
                else "no frontend files changed"
            ),
        },
        "a11y": {
            "run": frontend_facing_run,
            "skip_reason": None if frontend_facing_run else (
                f"change_class={change_class}" if (docs_only or no_diff or backend_only)
                else "no frontend files changed"
            ),
        },
        "console": {
            "run": frontend_facing_run,
            "skip_reason": None if frontend_facing_run else (
                f"change_class={change_class}" if (docs_only or no_diff or backend_only)
                else "no frontend files changed"
            ),
        },
    }


def write_plan_md(plan: dict, path: Path, contract: dict | None = None) -> None:
    lines: list[str] = []
    lines.append("# /test Plan")
    lines.append("")
    lines.append(f"**Generated:** {plan['generated_at']}")
    lines.append(f"**Project root:** `{plan['project_root']}`")
    if plan.get("repo_root"):
        lines.append(f"**Repo root:** `{plan['repo_root']}`")
    lines.append(f"**Baseline:** `{plan['baseline']}`")
    if plan.get("head_short"):
        subj = plan.get("head_subject") or ""
        lines.append(f"**HEAD:** {plan['head_short']} — {subj}")
    if plan.get("fallback_note"):
        lines.append("")
        lines.append(f"> {plan['fallback_note']}")
    lines.append("")
    lines.append(f"**Change class:** `{plan['change_class']}`")
    lines.append("")
    if contract:
        lines.append(f"## Level: `{contract['level']}`")
        lines.append("")
        lines.append(f"**Why:** {contract['floor_reason']}")
        lines.append(f"**Signals:** {contract['signals']['n_files']} files, "
                     f"{contract['signals']['n_lines']} lines, "
                     f"danger={contract['signals']['danger_classes'] or 'none'}, "
                     f"ui={contract['signals']['ui_present']}")
        lines.append(f"**Budget:** {contract['budget']['wall_clock_s']}s wall-clock, "
                     f"{contract['budget']['max_cycles']} cycles")
        lines.append("")
        if len(contract.get("reasons", [])) > 1:
            lines.append("Escalation reasons:")
            for r in contract["reasons"]:
                lines.append(f"- `{r['level']}` — {r['why']}")
            lines.append("")
        lines.append("Required stages:")
        for s in contract["required_stages"]:
            flags = []
            if s.get("enforced_now"):
                flags.append("ENFORCED")
            elif s.get("planned_phase"):
                flags.append(f"planned P{s['planned_phase']}")
            if s.get("applicable") is False:
                flags.append(f"n/a — {s.get('skip_reason', '')}")
            if s.get("threshold"):
                flags.append(f"≥{s['threshold']}%")
            lines.append(f"- **{s['stage']}** ({', '.join(flags) or 'required'})")
        lines.append("")
        lines.append(f"_seal: `{contract['seal'][:16]}…`_")
        lines.append("")
    lines.append("## Stack")
    stack = plan["stack"]
    lines.append(f"- Python: {stack['has_python']}")
    lines.append(f"- JS: {stack['has_js']}")
    lines.append(f"- TS: {stack['has_ts']}")
    lines.append(f"- package.json: {stack['package_json']}")
    lines.append(f"- pyproject.toml: {stack['pyproject_toml']}")
    lines.append(f"- requirements.txt: {stack['requirements_txt']}")
    lines.append(f"- tsconfig.json: {stack['tsconfig_json']}")
    lines.append(f"- tests dir present: {plan['has_tests_dir']}")
    lines.append("")
    lines.append("## Files changed")
    if not plan["files"]:
        lines.append("- (none)")
    else:
        for cat in ["backend", "frontend", "schema", "test", "config", "script", "docs", "other"]:
            items = plan["buckets"].get(cat) or []
            if not items:
                continue
            lines.append(f"### {cat} ({len(items)})")
            for f in items:
                lines.append(f"- `{f}`")
            lines.append("")
    lines.append("## Gate applicability")
    for gate, info in plan["gate_applicability"].items():
        marker = "RUN" if info["run"] else f"SKIP — {info['skip_reason']}"
        lines.append(f"- **{gate}**: {marker}")
    lines.append("")
    path.write_text("\n".join(lines))


def detect_surfaces(project_root: Path, repo_root: Path | None, buckets: dict) -> tuple[bool, bool]:
    """(ui_present, server_bootable) — best-effort, informational in Phase 1."""
    ui_present = (
        (project_root / "static" / "index.html").exists()
        or (project_root / "templates").is_dir()
        or bool(buckets.get("frontend"))
    )
    conftest = project_root / "tests" / "conftest.py"
    has_live_server = False
    if conftest.exists():
        try:
            has_live_server = "live_server" in conftest.read_text(errors="ignore")
        except Exception:
            has_live_server = False
    launch = any([
        (project_root / ".claude" / "launch.json").exists(),
        bool(repo_root) and (repo_root / ".claude" / "launch.json").exists(),
    ])
    server_bootable = has_live_server or launch
    return ui_present, server_bootable


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project-root", default=".", help="Project under test (default: cwd)")
    ap.add_argument("--evidence-dir", required=True, help="Where to write plan.json + plan.md")
    ap.add_argument("--base", default=None,
                    help="Explicit diff baseline (a git ref). Verify everything since <ref>. "
                         "Use for already-committed/legacy code where a clean tree would classify "
                         "as no-diff. Overrides the test/last-green and HEAD~1 fallbacks.")
    ap.add_argument("--plan", default=None,
                    help="Path to the spec/plan driving this run. Records spec_present in the "
                         "level contract (an oracle source for authoring).")
    args = ap.parse_args()

    project_root = Path(args.project_root).resolve()
    evidence = Path(args.evidence_dir).resolve()
    evidence.mkdir(parents=True, exist_ok=True)

    plan = build_plan(project_root, evidence, base=args.base)
    write_json(evidence / "plan.json", plan)

    # --- Level contract (the anti-laziness backbone) ---
    # The risk/level decision scans the WHOLE repo (unscoped), so a security file
    # at repo root that this scoped project imports can't dodge the floor. Gate
    # execution (plan.json above) stays project-scoped.
    repo_root = git_root(cwd=project_root)
    if repo_root:
        risk_files = repo_wide_working_set(plan.get("baseline"), repo_root)
        risk_buckets: dict[str, list[str]] = {}
        for f in risk_files:
            risk_buckets.setdefault(classify_file(f), []).append(f)
        risk_plan = {
            "files": risk_files,
            "buckets": risk_buckets,
            "change_class": compute_change_class(risk_buckets),
            "baseline": plan.get("baseline"),
            "head_commit": plan.get("head_commit"),
        }
        risk_root = repo_root
        n_lines = changed_line_count(plan.get("baseline"), repo_root, repo_root)
        added_map = added_lines_by_file(plan.get("baseline"), repo_root, risk_files)
    else:
        risk_plan = plan
        risk_root = project_root
        n_lines = 0
        added_map = {}
    ui_present, server_bootable = detect_surfaces(project_root, repo_root, plan.get("buckets", {}))
    spec_present = bool(args.plan and Path(args.plan).exists())
    contract = level.build_contract(
        plan=risk_plan, project_root=risk_root, n_lines=n_lines, added_lines_by_file=added_map,
        ui_present=ui_present, server_bootable=server_bootable, spec_present=spec_present,
    )
    contract["signals"]["risk_scope"] = "repo-wide" if repo_root else "project"
    contract["project_root"] = str(project_root)
    write_json(evidence / "level-contract.json", contract)
    write_plan_md(plan, evidence / "plan.md", contract=contract)

    print(f"Wrote {evidence / 'plan.json'}")
    print(f"Wrote {evidence / 'plan.md'}")
    print(f"Wrote {evidence / 'level-contract.json'}")
    print(f"change_class: {plan['change_class']}  files: {len(plan['files'])}  "
          f"lines: {n_lines}")
    print(f"LEVEL: {contract['level']}  ({contract['floor_reason']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
