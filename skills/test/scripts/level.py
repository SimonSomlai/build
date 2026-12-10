"""
Level engine for /test — the anti-laziness backbone (Phase 1).

Computes an effort LEVEL from the git diff BEFORE any LLM runs, seals it to the
commit, and produces the required-stage battery the controller then FORCES.

The whole design in one sentence: the tired executor never gets a vote on how
hard to try. A cold, deterministic step reads what changed, and every signal can
only push the level UP (a `max` over an ordered enum). Nothing downstream lowers
it. `classify_diff.py` calls `build_contract()` and writes `level-contract.json`;
`loop_controller.py` reads it and refuses to call a run done until the required
stages produced real work receipts.

Levels: quick < medium < heavy < extreme.
  quick    docs/config/no-diff, or a truly tiny code tweak (rename, copy)
  medium   any real code change that isn't tiny
  heavy    security token, schema/migration, substantial UI, big diff, or a
           changed file that imports a security-classed module
  extreme  destructive/exec op (DROP/DELETE/subprocess/eval/...), a change under
           an app/security or app/auth dir, or a security token + a schema change

Extreme is RESERVED (decided 2026-07-24): a bare security-token touch is
heavy (which already forces the red-team + mutation once those phases land);
extreme is for genuinely new risky surfaces, destructive ops, and live schema.

The token/dir vocabulary below is the tunable risk registry — edit it here.
"""

from __future__ import annotations

import ast
import hashlib
import re
from pathlib import Path

# ---------------------------------------------------------------------------
# The ordered levels
# ---------------------------------------------------------------------------

LEVELS = ("quick", "medium", "heavy", "extreme")
_RANK = {name: i for i, name in enumerate(LEVELS)}


def rank(level: str) -> int:
    return _RANK.get(level, 0)


def max_level(*levels: str) -> str:
    """The highest level among the args (empty -> quick)."""
    best = "quick"
    for lv in levels:
        if lv and rank(lv) > rank(best):
            best = lv
    return best


# ---------------------------------------------------------------------------
# The risk vocabulary (the tunable registry — edit here)
# ---------------------------------------------------------------------------

# Security tokens. High-precision on purpose: a false floor over-scales a trivial
# change, which is exactly what this registry must NOT do. Bare "token"/"session" are
# excluded (design tokens, session-scoped fixtures are everywhere and benign).
# Scanned over the CONTENT of code files only (not css/html/docs/config).
SECURITY_RE = re.compile(
    r"\bauthenticat|\bauthoriz|\bauthz\b|\bmerge_core\b|\bsanitiz|\btrust(ed|_)|"
    r"\bsecret\b|\bpassword\b|\bpasswd\b|\brls\b|\bpermission|\bcrypto|\bhmac\b|"
    r"\bjwt\b|\boauth\b|\bprincipal\b|\bcsrf\b|\bcredential|\bapi[_-]?key\b|"
    r"\bbearer\b|\bidentity_prefilter\b|\brate_limit\b",
    re.IGNORECASE,
)

# Destructive data ops -> extreme. A migration that only ADDS a column is heavy;
# one that DROPs/DELETEs is extreme (this is the real "risky schema op" signal,
# no brittle shipped-table oracle needed).
DESTRUCTIVE_RE = re.compile(
    r"\bdrop\s+table\b|\bdelete\s+from\b|\btruncate\s+table\b|\btruncate\b\s|"
    r"\bdrop\s+column\b|\brm\s+-rf\b|\bshutil\.rmtree\b|\bos\.remove\b|\bos\.unlink\b",
    re.IGNORECASE,
)

# Code-execution / deserialization sinks -> extreme.
EXEC_RE = re.compile(
    r"\bsubprocess\b|\bos\.system\b|(?<![\w.])eval\s*\(|(?<![\w.])exec\s*\(|"
    r"\bshell\s*=\s*True\b|\bpickle\.loads\b|\byaml\.load\s*\((?![^)]*SafeLoader)",
)

# Directory floors -> extreme. A change to a file whose path contains one of
# these segments is extreme regardless of content.
EXTREME_DIR_RE = re.compile(r"(^|/)(security|auth)(/|$)")

# Files whose basename matches this are treated as security-classed for the
# import-graph inheritance check (a changed file importing one of these -> heavy).
SECURITY_MODULE_RE = re.compile(
    r"(merge_core|sanitize|identity_prefilter|rate_limit|supabase_auth|webhook_auth|"
    r"secret_tiers|_secrets|rls_policies|provision_user|provision_agent)",
    re.IGNORECASE,
)

CODE_EXTS = {".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs"}
JS_EXTS = {".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs"}
SQL_EXTS = {".sql"}

# Size thresholds
HEAVY_FILES, HEAVY_LINES = 8, 400
MEDIUM_FILES, MEDIUM_LINES = 4, 80
TINY_FILES, TINY_LINES = 2, 20


# ---------------------------------------------------------------------------
# Signal extraction
# ---------------------------------------------------------------------------

def _read(project_root: Path, rel: str) -> str:
    """On-disk content of a working-set file (repo-root-relative). '' if gone."""
    p = project_root / rel
    try:
        if p.exists() and p.is_file():
            return p.read_text(errors="ignore")
    except Exception:
        pass
    return ""


_COMMENT_PREFIXES = ("#", "//", "*", "/*")


def scan_danger(added_lines_by_file: dict) -> dict:
    """Scan the ADDED diff lines of changed CODE/SQL files for danger tokens.

    Added-lines (not full-content) so an unchanged test fixture that merely
    contains `DELETE FROM`, or the level engine's own regex literals, don't force
    a floor. A refactor that MOVES trust logic into a NEW file is still caught
    (the whole new file is added lines), and moving it into an EXISTING file is
    caught by the import-graph inheritance check. Comment-only added lines are
    skipped. Returns matched classes with file-level evidence.
    """
    security: list[str] = []
    destructive: list[str] = []
    execs: list[str] = []
    for rel, lines in added_lines_by_file.items():
        ext = Path(rel).suffix.lower()
        if ext not in CODE_EXTS and ext not in SQL_EXTS:
            continue
        body = "\n".join(ln for ln in lines if not ln.lstrip().startswith(_COMMENT_PREFIXES))
        if not body.strip():
            continue
        if ext in CODE_EXTS and SECURITY_RE.search(body):
            security.append(rel)
        if DESTRUCTIVE_RE.search(body):
            destructive.append(rel)
        if ext in CODE_EXTS and EXEC_RE.search(body):
            execs.append(rel)
    classes = {}
    if security:
        classes["security"] = sorted(set(security))
    if destructive:
        classes["destructive"] = sorted(set(destructive))
    if execs:
        classes["exec"] = sorted(set(execs))
    return classes


def scan_extreme_dirs(files: list[str]) -> list[str]:
    return sorted({f for f in files if EXTREME_DIR_RE.search(f.lower())})


def scan_import_inheritance(files: list[str], project_root: Path) -> list[str]:
    """A changed .py file that imports a security-classed module inherits the
    heavy floor. Best-effort AST parse; failures are silently skipped."""
    inheritors: list[str] = []
    for rel in files:
        if not rel.endswith(".py"):
            continue
        text = _read(project_root, rel)
        if not text:
            continue
        try:
            tree = ast.parse(text)
        except Exception:
            # Fall back to a cheap import-line grep on unparseable files.
            if re.search(r"^\s*(from|import)\s+[\w.]*(" + SECURITY_MODULE_RE.pattern + r")",
                         text, re.MULTILINE | re.IGNORECASE):
                inheritors.append(rel)
            continue
        hit = False
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and SECURITY_MODULE_RE.search(node.module):
                hit = True
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if SECURITY_MODULE_RE.search(a.name):
                        hit = True
        if hit:
            inheritors.append(rel)
    return sorted(set(inheritors))


def _has_ui_substance(buckets: dict, n_lines: int, files: list[str]) -> bool:
    """A frontend change that warrants the full E2E + UI review: JS/TS behavior
    changed, or a non-trivial amount of frontend churn. A pure 3-word copy/CSS
    tweak does not trip this."""
    frontend = buckets.get("frontend", []) or []
    if not frontend:
        return False
    if any(Path(f).suffix.lower() in JS_EXTS for f in frontend):
        return True
    if n_lines >= MEDIUM_LINES or len(frontend) >= MEDIUM_FILES:
        return True
    return False


# ---------------------------------------------------------------------------
# Level computation
# ---------------------------------------------------------------------------

def compute_level(*, change_class: str, buckets: dict, n_files: int, n_lines: int,
                  danger: dict, extreme_dirs: list[str], import_inherited: list[str],
                  files: list[str]) -> tuple[str, list[dict]]:
    """Return (level, reasons). level = max over every reason. Each reason is
    {level, why} so the contract can log exactly why a run landed where it did."""
    reasons: list[dict] = []

    def add(level: str, why: str) -> None:
        reasons.append({"level": level, "why": why})

    # --- extreme signals (reserved) ---
    if "destructive" in danger:
        add("extreme", f"destructive data op in {danger['destructive']}")
    if "exec" in danger:
        add("extreme", f"code-exec / deserialization sink in {danger['exec']}")
    if extreme_dirs:
        add("extreme", f"change under a security/auth directory: {extreme_dirs}")
    if "security" in danger and buckets.get("schema"):
        add("extreme", "security token + a schema change (new risky data surface)")

    # --- heavy signals ---
    if "security" in danger:
        add("heavy", f"security token in {danger['security']}")
    if import_inherited:
        add("heavy", f"imports a security-classed module: {import_inherited}")
    if buckets.get("schema"):
        add("heavy", "schema / migration changed")
    if _has_ui_substance(buckets, n_lines, files):
        add("heavy", "substantial frontend change (needs end-to-end + UI review)")
    if n_files >= HEAVY_FILES or n_lines >= HEAVY_LINES:
        add("heavy", f"large diff ({n_files} files, {n_lines} lines)")

    # --- medium / quick baseline from change_class + size ---
    has_code = any(buckets.get(b) for b in ("backend", "frontend", "schema", "script", "test"))
    if change_class in ("no-diff",):
        add("quick", "no diff to verify")
    elif change_class in ("docs-only", "config-only"):
        add("quick", f"{change_class}")
    elif not has_code:
        add("quick", "no code changed")
    else:
        tiny = (n_files <= TINY_FILES and n_lines <= TINY_LINES
                and not buckets.get("schema"))
        if tiny:
            add("quick", f"tiny code change ({n_files} files, {n_lines} lines)")
        else:
            add("medium", "real code change")

    level = max_level(*[r["level"] for r in reasons]) if reasons else "quick"
    return level, reasons


# ---------------------------------------------------------------------------
# The stage plan (level -> required battery, with per-stage enforcement status)
# ---------------------------------------------------------------------------

# enforced_now: does Phase 1 actually enforce this stage's receipt today.
# Stages that light up in later phases carry planned_phase so the contract is
# honest about what is (and isn't) yet being forced.
STAGE_PLAN = [
    {"stage": "static",        "min_level": "quick",  "enforced_now": True},
    {"stage": "unit",          "min_level": "quick",  "enforced_now": True},
    {"stage": "security",      "min_level": "medium", "enforced_now": True},
    {"stage": "authoring",     "min_level": "medium", "enforced_now": False, "planned_phase": 2,
     "note": "independent Test-Smith authoring; enforced via finalize_run baseline check"},
    {"stage": "mutation",      "min_level": "medium", "enforced_now": False, "planned_phase": 3},
    {"stage": "playwright",    "min_level": "heavy",  "enforced_now": False, "planned_phase": 4, "ui": True},
    {"stage": "visual",        "min_level": "heavy",  "enforced_now": False, "planned_phase": 4, "ui": True},
    {"stage": "a11y",          "min_level": "heavy",  "enforced_now": False, "planned_phase": 4, "ui": True},
    {"stage": "console",       "min_level": "heavy",  "enforced_now": False, "planned_phase": 4, "ui": True},
    {"stage": "perf",          "min_level": "heavy",  "enforced_now": False, "planned_phase": 4, "ui": True},
    {"stage": "ui_review",     "min_level": "heavy",  "enforced_now": False, "planned_phase": 4, "ui": True},
    {"stage": "red_team",      "min_level": "heavy",  "enforced_now": False, "planned_phase": 5},
    {"stage": "doc_coherence", "min_level": "medium", "enforced_now": False, "planned_phase": 5},
]

# Mutation thresholds rise with level (used when Phase 3 wakes mutation).
MUTATION_THRESHOLD = {"medium": 60, "heavy": 70, "extreme": 80}

# Convergence budgets (set 2026-07-24): 30 min heavy, 2 hr extreme.
BUDGET = {
    "quick":   {"wall_clock_s": 180,  "max_cycles": 4},
    "medium":  {"wall_clock_s": 600,  "max_cycles": 8},
    "heavy":   {"wall_clock_s": 1800, "max_cycles": 12},
    "extreme": {"wall_clock_s": 7200, "max_cycles": 12},
}


def required_stages(level: str, *, ui_present: bool) -> list[dict]:
    """The battery for a level: every stage whose min_level is <= level. UI stages
    are marked applicable only when a UI/server exists to drive."""
    out: list[dict] = []
    for spec in STAGE_PLAN:
        if rank(spec["min_level"]) > rank(level):
            continue
        entry = {
            "stage": spec["stage"],
            "requirement": "required",
            "enforced_now": spec["enforced_now"],
        }
        if spec.get("ui"):
            entry["applicable"] = bool(ui_present)
            if not ui_present:
                entry["skip_reason"] = "no UI/server surface to drive"
        if "planned_phase" in spec:
            entry["planned_phase"] = spec["planned_phase"]
        if spec.get("note"):
            entry["note"] = spec["note"]
        if spec["stage"] == "mutation" and level in MUTATION_THRESHOLD:
            entry["threshold"] = MUTATION_THRESHOLD[level]
        out.append(entry)
    return out


def enforced_gate_names(contract: dict) -> list[str]:
    """The controller-runnable gate names that Phase 1 actually enforces
    (enforced_now AND applicable). Excludes orchestrator-level stages like
    authoring / red_team / ui_review / doc_coherence that aren't controller gates."""
    controller_gates = {"static", "unit", "security", "mutation",
                        "playwright", "visual", "a11y", "console"}
    names = []
    for s in contract.get("required_stages", []):
        if s["stage"] not in controller_gates:
            continue
        if not s.get("enforced_now"):
            continue
        if s.get("applicable") is False:
            continue
        names.append(s["stage"])
    return names


# ---------------------------------------------------------------------------
# The sealed contract
# ---------------------------------------------------------------------------

def _seal(level: str, required: list[dict], head_commit: str | None, danger: dict) -> str:
    enforced = sorted(s["stage"] for s in required if s.get("enforced_now"))
    payload = "|".join([
        level,
        ",".join(enforced),
        head_commit or "no-head",
        ",".join(sorted(danger.keys())),
    ])
    return hashlib.sha256(payload.encode()).hexdigest()


# Test files don't size a run: the level sets how hard to verify production code, and
# tests are the verifying (they still run in static and unit). So authored tests can't
# push a small change into heavy.
CODE_BUCKETS = ("backend", "frontend", "schema", "script")


def build_contract(*, plan: dict, project_root: Path, n_lines: int,
                   added_lines_by_file: dict,
                   ui_present: bool, server_bootable: bool, spec_present: bool) -> dict:
    """Compute the sealed level contract from a risk-view plan dict.

    `plan` here is the REPO-WIDE risk view (gate execution stays project-scoped;
    the level decision scans the whole repo so a security file at repo root that
    a scoped project imports can't dodge the floor). `project_root` must be the
    root the risk files are relative to (the repo root for a repo-wide view).
    `added_lines_by_file` maps each risk file to its added diff lines (danger
    tokens are matched there, not over full content).

    The size signals (`n_files`, `n_lines`) count non-test CODE files only, so a
    1000-line docs commit or a large authored test suite can't inflate the level to
    heavy via the large-diff rule.
    """
    files = plan.get("files", []) or []
    buckets = plan.get("buckets", {}) or {}
    change_class = plan.get("change_class", "no-diff")
    n_files = sum(len(buckets.get(b, []) or []) for b in CODE_BUCKETS)

    # Test files (any test/spec folder) don't count toward the level: a fixture's own `DELETE FROM` is
    # scaffolding, not a production destructive op. The prod code a test covers is
    # in the diff too, and drives the floor there. A test-only change stays medium.
    test_files = set(buckets.get("test", []) or [])
    danger_input = {f: ln for f, ln in added_lines_by_file.items() if f not in test_files}

    danger = scan_danger(danger_input)
    extreme_dirs = scan_extreme_dirs([f for f in files if f not in test_files])
    import_inherited = scan_import_inheritance([f for f in files if f not in test_files], project_root)

    level, reasons = compute_level(
        change_class=change_class, buckets=buckets, n_files=n_files, n_lines=n_lines,
        danger=danger, extreme_dirs=extreme_dirs, import_inherited=import_inherited,
        files=files,
    )
    required = required_stages(level, ui_present=ui_present)
    head_commit = plan.get("head_commit")

    contract = {
        "version": 1,
        "level": level,
        "reasons": reasons,
        "floor_reason": reasons[0]["why"] if reasons else "no signals",
        "baseline": plan.get("baseline"),
        "head_commit": head_commit,
        "signals": {
            "n_files": n_files,
            "n_lines": n_lines,
            "change_class": change_class,
            "danger_classes": sorted(danger.keys()),
            "danger_evidence": danger,
            "extreme_dirs": extreme_dirs,
            "import_inherited": import_inherited,
            "schema_touched": bool(buckets.get("schema")),
            "ui_present": ui_present,
            "server_bootable": server_bootable,
            "spec_present": spec_present,
        },
        "required_stages": required,
        "budget": BUDGET.get(level, BUDGET["medium"]),
        "seal": _seal(level, required, head_commit, danger),
    }
    return contract
