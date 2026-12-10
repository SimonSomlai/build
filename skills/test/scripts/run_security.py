"""
Security gate — Part A: the deterministic pre-screen (Phase 1).

Deterministic patterns over the ADDED diff lines, no LLM, can't get tired. It catches the
known-pattern floor: secret leaks, destructive SQL with no WHERE, string-
interpolated SQL (we parameterize, so any interpolation is a finding), and
command-injection sinks. A hard finding fails the run with a file:line. The
LLM red-team head that adds behavioral depth on top is Part B (Phase 5).

Scoped like the level decision: repo-wide risk files (a security-critical file
at repo root that a scoped project imports must still be screened). Comment-only
added lines are skipped. Test files are screened too — a leaked secret in a test
is still a leaked secret.

Outputs:
  {evidence_dir}/security/report.json
  {evidence_dir}/security/findings.json   (hard findings + advisories)
  {evidence_dir}/security/stdout.log / stderr.log

Exit 0 pass/skip, 1 on hard findings.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sys
import tokenize
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import classify_diff as cd  # noqa: E402
from common import (  # noqa: E402
    Stopwatch,
    failure,
    gate_result,
    iso_now,
    read_json,
    run_subprocess,
    stamp_signatures,
    write_json,
    write_logs,
)

GATE_NAME = "security"

_COMMENT_PREFIXES = ("#", "//", "*", "/*")

# --- hard patterns (any hit fails the run) ---------------------------------

# Secret material. Scanned over every text file's added lines.
SECRET_PATTERNS = [
    ("openai-key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("private-key-block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("hardcoded-secret-assign",
     re.compile(r"""(?i)\b(api[_-]?key|secret|passwd|password|access[_-]?token)\b\s*[:=]\s*['"][A-Za-z0-9/+_\-]{16,}['"]""")),
]

# Destructive SQL with no WHERE. Requires a statement terminator (closing quote /
# paren / semicolon) later on the line, so a multi-line SQL string whose WHERE is
# on a following line isn't false-flagged by its opening `"UPDATE t` line.
DESTRUCTIVE_NO_WHERE = re.compile(
    r"""(?i)\b(delete\s+from|update)\s+[\w."'`]+\b(?![^\n]*\bwhere\b)[^\n]*["');]""")

# String-interpolated SQL handed to a DB cursor. We parameterize, so any of these
# is a finding.
SQL_INJECTION_PATTERNS = [
    ("f-string-sql", re.compile(r"""\.execute\w*\s*\(\s*f['"]""")),
    ("percent-format-sql", re.compile(r"""\.execute\w*\s*\([^)]*%[^)]*['"]""")),
    ("concat-sql", re.compile(r"""\.execute\w*\s*\([^)]*['"]\s*\+""")),
    ("dot-format-sql", re.compile(r"""\.execute\w*\s*\([^)]*\.format\s*\(""")),
]

# Command injection: shell with interpolation, or os.system with a built string.
COMMAND_INJECTION_PATTERNS = [
    ("shell-true", re.compile(r"\bshell\s*=\s*True\b")),
    ("os-system-fstring", re.compile(r"""\bos\.system\s*\(\s*f['"]""")),
    ("os-system-concat", re.compile(r"""\bos\.system\s*\([^)]*['"]\s*\+""")),
]

# --- advisory patterns (reported, do NOT fail the run — heuristic) ---------

STATE_CHANGING_ROUTE = re.compile(r"@(?:app|router)\.(post|put|patch|delete)\s*\(")
AUTH_MARKER = re.compile(r"Depends\s*\(|require_owner|require_|_auth|current_user|principal|authoriz", re.IGNORECASE)


# Which signatures HARD-fail the run vs. surface as advisory. Only near-zero
# false-positive patterns fail: specific secret formats and string-interpolated
# SQL/command sinks. The fuzzy ones (generic secret-ish assignments, mass
# DELETE/UPDATE which is often an intentional admin op or a multi-line statement
# whose WHERE is on the next line, bare shell=True, missing-auth-marker) are
# advisories — reported for human eyes, never a false-fail that wedges a run.
HARD_SIGNATURES = {
    "openai-key", "aws-access-key", "github-token", "slack-token", "google-api-key",
    "private-key-block",
    "f-string-sql", "percent-format-sql", "concat-sql", "dot-format-sql",
    "os-system-fstring", "os-system-concat",
}


def _is_comment(line: str) -> bool:
    return line.lstrip().startswith(_COMMENT_PREFIXES)


def _python_percent_sql(line: str) -> bool:
    """Find a formatting operator in execute's query, not a DB-API placeholder.

    Added lines can end inside a call. Keep the tokens yielded before that
    incomplete-line error; string contents and bound parameters aren't SQL
    formatting operators.
    """
    tokens = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(line.strip()).readline):
            if token.type not in {tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT}:
                tokens.append(token)
    except (tokenize.TokenError, IndentationError):
        pass
    for index in range(len(tokens) - 2):
        if not (tokens[index].string == "."
                and tokens[index + 1].type == tokenize.NAME
                and re.fullmatch(r"execute\w*", tokens[index + 1].string)
                and tokens[index + 2].string == "("):
            continue
        depth = 1
        for token in tokens[index + 3:]:
            if token.type != tokenize.OP:
                continue
            if token.string == "%":
                return True
            if token.string in {"(", "[", "{"}:
                depth += 1
            elif token.string in {")", "]", "}"}:
                depth -= 1
                if depth == 0:
                    break
            elif token.string == "," and depth == 1:
                break
    return False


def _scan_file(rel: str, added: list[str]) -> tuple[list[dict], list[dict]]:
    """Return (hard_findings, advisories) for one file's added lines.

    Secrets are screened in every file (a leaked key in a test is still leaked).
    The behavior patterns (destructive SQL, injection, command exec, route authz)
    are application-logic risks, so they skip test files (fixture teardown wiping
    a table is scaffolding) and schema/migration files (full-table ops there are
    intentional)."""
    hard: list[dict] = []
    advis: list[dict] = []

    def emit(name: str, detail: str, evidence: str) -> None:
        (hard if name in HARD_SIGNATURES else advis).append(_f(rel, name, detail, evidence))

    ext = Path(rel).suffix.lower()
    is_code = ext in level_code_exts() and ext not in {".sql"}
    is_test = cd.classify_file(rel) == "test"
    is_schema = ext == ".sql" or "migration" in rel.lower()
    scan_behavior = is_code and not is_test and not is_schema
    route_added = False
    auth_seen = False
    for raw in added:
        # Secrets — any text file, always.
        for name, rx in SECRET_PATTERNS:
            if rx.search(raw):
                emit(name, "possible hardcoded secret / credential", raw)
        if _is_comment(raw):
            continue
        if not scan_behavior:
            continue
        if DESTRUCTIVE_NO_WHERE.search(raw):
            emit("destructive-sql-no-where",
                 "DELETE/UPDATE with no WHERE on the line (mass data change)", raw)
        for name, rx in SQL_INJECTION_PATTERNS:
            matched = (_python_percent_sql(raw)
                       if name == "percent-format-sql" and ext == ".py"
                       else rx.search(raw))
            if matched:
                emit(name, "string-interpolated SQL — parameterize instead", raw)
        for name, rx in COMMAND_INJECTION_PATTERNS:
            if rx.search(raw):
                emit(name, "shell/command execution with interpolation", raw)
        if STATE_CHANGING_ROUTE.search(raw):
            route_added = True
        if AUTH_MARKER.search(raw):
            auth_seen = True
    if route_added and not auth_seen:
        emit("route-no-auth-marker",
             "new state-changing route added with no visible auth dependency — confirm authz",
             "(added @app.post/put/patch/delete without Depends/auth marker)")
    return hard, advis


def _f(rel: str, name: str, detail: str, evidence: str) -> dict:
    return failure(
        name=f"security::{name}",
        detail=f"{detail} — `{evidence.strip()[:120]}`",
        location=rel,
        signature=name,
    )


# lazy-import level's extension sets without a hard import cycle
def level_code_exts() -> set:
    import level
    return level.CODE_EXTS | level.SQL_EXTS


def _text_lines(path: Path) -> tuple[list[str], bool]:
    """Screen text, while recording binary assets without decoding archives."""
    with path.open("rb") as source:
        prefix = source.read(8192)
        if b"\0" in prefix:
            if path.suffix.lower() in level_code_exts():
                raise RuntimeError(f"NUL bytes in source file: {path}")
            return [], True
        content = prefix + source.read()
    return content.decode("utf-8", errors="ignore").splitlines(), False


def _strict_security_scope(
    baseline: str | None, repo_root: Path
) -> tuple[list[str], dict[str, list[str]], dict[str, str]]:
    """Return exact changed paths and added lines, failing on every git error."""
    repo_root = Path(repo_root).resolve()

    def git(args: list[str]) -> str:
        code, out, err = run_subprocess(
            ["git", *args], cwd=repo_root, timeout=60
        )
        if code != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {err or out}")
        return out

    def names(args: list[str]) -> list[str]:
        command = list(args)
        if "--" in command:
            command.insert(command.index("--"), "-z")
        else:
            command.append("-z")
        return [value for value in git(command).split("\0") if value]

    if baseline == "full-scan":
        tracked = names(["ls-files", "--cached", "--others", "--exclude-standard"])
        added: dict[str, list[str]] = {}
        dispositions: dict[str, str] = {}
        for rel in tracked:
            path = repo_root / rel
            if path.is_symlink() or not path.is_file():
                dispositions[rel] = "not-a-regular-file"
                continue
            try:
                added[rel], binary = _text_lines(path)
                dispositions[rel] = "binary-no-text" if binary else "full-scan"
            except OSError as exc:
                raise RuntimeError(f"could not read full-scan path {rel}: {exc}") from exc
        return sorted(set(tracked)), added, dispositions

    base = ["-c", "core.quotePath=true", "diff", "--no-ext-diff", "--no-textconv",
            "--no-color", "--no-renames", "--src-prefix=a/", "--dst-prefix=b/", "-U0"]
    diff_commands: list[list[str]] = []
    if baseline and baseline != "HEAD":
        diff_commands.append([*base, baseline, "HEAD", "--"])
    diff_commands.extend([
        [*base, "--"],
        [*base, "--cached", "--"],
    ])
    path_commands: list[list[str]] = []
    if baseline and baseline != "HEAD":
        path_commands.append(["diff", "--name-only", baseline, "HEAD", "--"])
    path_commands.extend([
        ["diff", "--name-only", "--"],
        ["diff", "--cached", "--name-only", "--"],
    ])
    changed: list[str] = []
    for command in path_commands:
        changed.extend(names(command))
    untracked = names(["ls-files", "--others", "--exclude-standard"])
    changed.extend(untracked)
    risk_files = sorted(set(changed))
    added = {path: [] for path in risk_files}

    for command in diff_commands:
        cd.add_patch_lines(added, git(command))
    binary_files = set()
    for rel in untracked:
        path = repo_root / rel
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(repo_root)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"unsafe or unreadable untracked path {rel}: {exc}") from exc
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"untracked security scope path is not a regular file: {rel}")
        try:
            added[rel], binary = _text_lines(path)
            if binary:
                binary_files.add(rel)
        except OSError as exc:
            raise RuntimeError(f"could not read untracked path {rel}: {exc}") from exc
    dispositions = {
        rel: ("binary-no-text" if rel in binary_files else
              "added-lines-scanned" if added.get(rel) else "no-added-lines")
        for rel in risk_files
    }
    return risk_files, added, dispositions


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
                   gate_result(GATE_NAME, "error", start_time=iso_now(), end_time=iso_now(),
                               duration_s=0.0, summary="plan.json missing — classify_diff did not run"))
        return 1
    plan = read_json(plan_path)

    repo_root = cd.git_root(cwd=project_root)
    scope_error = None
    with Stopwatch() as sw:
        if repo_root is None:
            risk_files = list(plan.get("files", []) or [])
            scan_root = project_root
            added = {}
            dispositions = {}
            try:
                for rel in risk_files:
                    path = project_root / rel
                    if path.is_symlink() or not path.is_file():
                        dispositions[rel] = "not-a-regular-file"
                        continue
                    added[rel], binary = _text_lines(path)
                    dispositions[rel] = "binary-no-text" if binary else "full-file-no-git"
            except OSError as exc:
                scope_error = f"security scope read failed: {exc}"
        else:
            scan_root = repo_root
            try:
                risk_files, added, dispositions = _strict_security_scope(
                    plan.get("baseline"), repo_root
                )
            except Exception as exc:
                risk_files, added, dispositions = [], {}, {}
                scope_error = f"security scope reconstruction failed: {exc}"

        # Only files with added text are scannable.
        scannable = {f: ln for f, ln in added.items() if ln}
        hard: list[dict] = []
        advisories: list[dict] = []
        for rel, lines in scannable.items():
            h, a = _scan_file(rel, lines)
            hard.extend(h)
            advisories.extend(a)

    files_scanned = len(scannable)
    scope_sha256 = hashlib.sha256(json.dumps(
        {
            "risk_files": sorted(risk_files),
            "scope_dispositions": {
                key: dispositions[key] for key in sorted(dispositions)
            },
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()).hexdigest()
    stamp_signatures(hard, GATE_NAME, hints={"project_root": str(scan_root)})

    if scope_error:
        status, summary, skip_reason = "error", scope_error, None
    elif files_scanned == 0:
        status, summary, skip_reason = "skip", "no changed files with added lines to screen", "nothing to scan"
    elif hard:
        status, summary, skip_reason = "fail", f"{len(hard)} security finding(s) across {files_scanned} file(s)", None
    else:
        status, summary, skip_reason = "pass", f"clean: {files_scanned} file(s) screened, 0 findings", None

    write_json(gate_dir / "findings.json", {"hard": hard, "advisories": advisories})
    write_logs(gate_dir,
               "\n".join(f"HARD  {f['location']}  {f['name']}" for f in hard)
               + "\n" + "\n".join(f"ADVIS {f['location']}  {f['name']}" for f in advisories),
               "")

    result = gate_result(
        GATE_NAME, status,
        start_time=sw.start_iso, end_time=sw.end_iso, duration_s=sw.duration_s,
        summary=summary, failures=hard, skip_reason=skip_reason,
        artifacts=[str(gate_dir / "findings.json")],
        extra={
            "files_scanned": files_scanned,
            "hard_findings": len(hard),
            "advisories": len(advisories),
            "risk_scope": "repo-wide" if repo_root else "project",
            "risk_files": risk_files,
            "scope_dispositions": dispositions,
            "scope_complete": not scope_error and set(dispositions) == set(risk_files),
            "risk_scope_sha256": scope_sha256,
        },
    )
    write_json(gate_dir / "report.json", result)
    return 0 if status in ("pass", "skip") else 1


if __name__ == "__main__":
    raise SystemExit(main())
