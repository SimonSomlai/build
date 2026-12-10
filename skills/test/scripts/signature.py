"""
Stable failure signatures for the Ralph loop circuit breaker.

A signature is a deterministic string that identifies the *kind* of failure,
not its surface details. The controller uses signatures to detect "same bug
3 times in a row" → circuit-broken. Signatures are intentionally readable
(not hashes) so summary.md stays debuggable.

Per-gate strategies:

- static: f"static:{tool}:{file}:{line_bucket}:{rule_code}"
    line_bucket bumps the raw line into a 5-line band so a 1-2 line shift
    after an edit doesn't change the signature.

- unit: f"unit:{framework}:{test_file}::{test_name}:{error_class}"
    test_name is the leaf node, not the full nodeid. error_class is the
    Python exception name or assertion type, lowercased.

- playwright: f"playwright:{runner}:{spec_file}::{test_name}:{error_kind}"
    error_kind ∈ {Timeout, ExpectFailed, LocatorError, NetworkError,
    AssertionError, ServerNotRunning, Other}.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

def _normalize_path(raw: str | None, *, project_root: str | None = None) -> str:
    """Return a project-root-relative POSIX path. Strip absolute prefixes."""
    if not raw:
        return ""
    s = str(raw)
    # Strip Windows + POSIX absolute markers, keep paths relative + readable
    if project_root and s.startswith(project_root):
        s = s[len(project_root):].lstrip("/\\")
    # Trim leading ./ and any leading slash
    s = s.lstrip("./").lstrip("/")
    return s.replace("\\", "/")


def _line_bucket(raw_line: Any, band: int = 5) -> str:
    """Bucket a line number into a 5-line band so adjacent edits hash the same.

    Example: line 117 with band=5 → bucket "115-119". Line 120 → "120-124".
    """
    try:
        n = int(raw_line)
    except Exception:
        return "0"
    lo = (n // band) * band
    hi = lo + band - 1
    return f"{lo}-{hi}"


def _parse_location(loc: str | None) -> tuple[str, str]:
    """Parse 'path/to/file.py:120:5' or 'path:120' → (path, line)."""
    if not loc:
        return ("", "")
    parts = loc.split(":")
    path = parts[0] if parts else ""
    line = parts[1] if len(parts) >= 2 else ""
    return path, line


# ---------------------------------------------------------------------------
# Static
# ---------------------------------------------------------------------------

_RULE_FROM_NAME_RE = re.compile(r"::(?P<code>[A-Z][A-Z0-9_-]+)\b")


def _static_rule_code(failure: dict, default: str = "error") -> str:
    """Pull the rule/error code out of a failure record."""
    sig = (failure.get("rule_code") or "").strip()
    if sig:
        return sig
    name = failure.get("name") or ""
    # e.g. "ruff::E501", "pyright::type-error", "tsc::TS2304"
    m = _RULE_FROM_NAME_RE.search(name)
    if m:
        return m.group("code").lower()
    if "::" in name:
        return name.split("::", 1)[1].lower()
    return default


def static_signature(failure: dict, *, tool: str, project_root: str | None = None) -> str:
    path, line = _parse_location(failure.get("location"))
    rel = _normalize_path(path, project_root=project_root)
    bucket = _line_bucket(line) if line else "0"
    rule = _static_rule_code(failure)
    return f"static:{tool}:{rel}:{bucket}:{rule}"


# ---------------------------------------------------------------------------
# Unit
# ---------------------------------------------------------------------------

_PYTEST_NODE_RE = re.compile(r"^(?P<file>[^:]+\.py)::(?P<name>[A-Za-z0-9_:.\[\]\- ]+)$")
_JEST_FULLNAME_RE = re.compile(r"^(?P<file>.+?)\s+>\s+(?P<name>.+)$")
_ERROR_CLASS_RE = re.compile(r"(?P<cls>[A-Z][A-Za-z]+(?:Error|Exception|Failure|Failed))\b")


def _unit_test_id(failure: dict) -> tuple[str, str]:
    name = (failure.get("name") or "").strip()
    loc = failure.get("location") or ""
    # pytest nodeid: tests/test_foo.py::test_bar
    m = _PYTEST_NODE_RE.match(name)
    if m:
        return m.group("file"), m.group("name")
    # raw-script: name is just the file path
    if name.endswith(".py"):
        return name, ""
    # vitest/jest "file > test"
    m = _JEST_FULLNAME_RE.match(name)
    if m:
        return m.group("file"), m.group("name")
    if loc:
        path, _line = _parse_location(loc)
        return path, name
    return "", name


def _unit_error_class(failure: dict) -> str:
    detail = (failure.get("detail") or "").strip()
    m = _ERROR_CLASS_RE.search(detail)
    if m:
        return m.group("cls").lower()
    sig = (failure.get("rule_code") or "").lower()
    if sig:
        return sig
    if "exit code" in detail.lower():
        return "exitnonzero"
    return "failure"


def unit_signature(failure: dict, *, framework: str, project_root: str | None = None) -> str:
    test_file, test_name = _unit_test_id(failure)
    test_file = _normalize_path(test_file, project_root=project_root)
    # Strip parametrize brackets so [param-1] and [param-2] match
    test_name = re.sub(r"\[[^\]]*\]", "[]", test_name)
    err = _unit_error_class(failure)
    return f"unit:{framework}:{test_file}::{test_name}:{err}"


# ---------------------------------------------------------------------------
# Playwright
# ---------------------------------------------------------------------------

_PLAYWRIGHT_ERROR_KINDS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"Timeout\s+\d+ms\s+exceeded|TimeoutError|timed?\s*out", re.I), "timeout"),
    (re.compile(r"expect\(\)\s+failed|expected\b.*\bbut got\b|ExpectFailed", re.I), "expectfailed"),
    (re.compile(r"strict mode violation|locator\.[a-z]+ failed|page\.[a-z]+ failed|Element is not visible|not found", re.I), "locatorerror"),
    (re.compile(r"net::ERR|network error|ERR_CONNECTION|ECONNREFUSED|Connection refused|fetch failed", re.I), "networkerror"),
    (re.compile(r"server-not-running|server.*not reachable|Server at .* is not reachable", re.I), "servernotrunning"),
    (re.compile(r"AssertionError|assert(?:Equal|True|False)", re.I), "assertionerror"),
]


def _playwright_error_kind(failure: dict) -> str:
    sig_existing = (failure.get("rule_code") or "").lower()
    if sig_existing in {"server-not-running"}:
        return "servernotrunning"
    detail = (failure.get("detail") or "") + " " + (failure.get("name") or "")
    for pat, kind in _PLAYWRIGHT_ERROR_KINDS:
        if pat.search(detail):
            return kind
    return "other"


def _playwright_test_id(failure: dict) -> tuple[str, str]:
    name = (failure.get("name") or "").strip()
    loc = failure.get("location") or ""
    # pytest nodeid: tests/test_foo.py::test_bar
    m = _PYTEST_NODE_RE.match(name)
    if m:
        return m.group("file"), m.group("name")
    # raw-script: name is the file path
    if name.endswith(".py") or name.endswith((".ts", ".js", ".tsx", ".jsx")):
        return name, ""
    # JS Playwright: spec is in location, name is the test title
    if loc and not name.endswith(".py"):
        path, _line = _parse_location(loc)
        return path, name
    return "", name


def playwright_signature(failure: dict, *, runner: str, project_root: str | None = None) -> str:
    spec_file, test_name = _playwright_test_id(failure)
    spec_file = _normalize_path(spec_file, project_root=project_root)
    test_name = re.sub(r"\[[^\]]*\]", "[]", test_name)
    kind = _playwright_error_kind(failure)
    return f"playwright:{runner}:{spec_file}::{test_name}:{kind}"


# ---------------------------------------------------------------------------
# Mutation (Phase 3)
# ---------------------------------------------------------------------------

def _mutation_mutator(failure: dict) -> str:
    """Extract the mutation operator name from a failure record."""
    mutator = failure.get("mutator") or failure.get("rule_code") or ""
    if mutator:
        return str(mutator).strip()
    name = failure.get("name") or ""
    # e.g. "ConditionalExpression at api.py:120" → "ConditionalExpression"
    return name.split(" ", 1)[0] if name else "Unknown"


def mutation_signature(failure: dict, *, language: str, project_root: str | None = None) -> str:
    path, line = _parse_location(failure.get("location"))
    rel = _normalize_path(path, project_root=project_root)
    bucket = _line_bucket(line) if line else "0"
    mutator = _mutation_mutator(failure).lower()
    return f"mutation:{language.lower()}:{rel}:{bucket}:{mutator}"


# ---------------------------------------------------------------------------
# Visual (Phase 3)
# ---------------------------------------------------------------------------

def visual_signature(failure: dict, *, project_root: str | None = None) -> str:
    spec_file, test_name = _playwright_test_id(failure)
    spec_file = _normalize_path(spec_file, project_root=project_root)
    test_name = re.sub(r"\[[^\]]*\]", "[]", test_name)
    baseline = (failure.get("baseline_name")
                or failure.get("baseline")
                or "").rsplit("/", 1)[-1]
    return f"visual:{spec_file}::{test_name}:{baseline}"


# ---------------------------------------------------------------------------
# A11y (Phase 3)
# ---------------------------------------------------------------------------

def _hash_selector(selector: str) -> str:
    """Stable 8-char hash. Used to keep a11y signatures stable across minor
    DOM shifts where the selector body changes but the violation persists."""
    import hashlib
    if not selector:
        return "00000000"
    return hashlib.sha1(selector.encode("utf-8")).hexdigest()[:8]


def a11y_signature(failure: dict, *, project_root: str | None = None) -> str:
    route = (failure.get("route") or "").strip() or _parse_location(failure.get("location"))[0]
    route = route or ""
    rule_id = (failure.get("rule_id") or failure.get("rule_code")
               or failure.get("name") or "rule").lower()
    target = (failure.get("target_selector") or failure.get("target")
              or failure.get("selector") or "")
    if isinstance(target, list):
        target = " ".join(str(t) for t in target)
    return f"a11y:{route}:{rule_id}:{_hash_selector(str(target))}"


# ---------------------------------------------------------------------------
# Console (Phase 3)
# ---------------------------------------------------------------------------

_CONSOLE_MESSAGE_CLASSES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bTypeError\b", re.I), "typeerror"),
    (re.compile(r"\bReferenceError\b", re.I), "referenceerror"),
    (re.compile(r"\bSyntaxError\b", re.I), "syntaxerror"),
    (re.compile(r"\bRangeError\b", re.I), "rangeerror"),
    (re.compile(r"net::ERR|Failed to fetch|NetworkError|ECONNREFUSED|fetch failed", re.I), "networkerror"),
    (re.compile(r"404|not found", re.I), "notfound"),
    (re.compile(r"CORS|cross-origin", re.I), "cors"),
    (re.compile(r"Uncaught\b", re.I), "uncaught"),
]


def _console_message_class(failure: dict) -> str:
    text = (failure.get("text") or failure.get("message") or failure.get("detail") or "").strip()
    for pat, cls in _CONSOLE_MESSAGE_CLASSES:
        if pat.search(text):
            return cls
    return "other"


def console_signature(failure: dict, *, project_root: str | None = None) -> str:
    route = (failure.get("route") or "").strip()
    level = (failure.get("level") or "error").lower()
    cls = _console_message_class(failure)
    return f"console:{route}:{level}:{cls}"


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

def compute(gate: str, failure: dict, hints: dict | None = None) -> str:
    """Dispatcher. Picks the strategy from the gate name; falls back to a
    generic readable string for unknown gates so future gates don't crash.
    """
    hints = hints or {}
    project_root = hints.get("project_root")
    if gate == "static":
        tool = (hints.get("tool") or "unknown").lower()
        return static_signature(failure, tool=tool, project_root=project_root)
    if gate == "unit":
        framework = (hints.get("framework") or "unknown").lower()
        return unit_signature(failure, framework=framework, project_root=project_root)
    if gate == "playwright":
        runner = (hints.get("runner") or "unknown").lower()
        return playwright_signature(failure, runner=runner, project_root=project_root)
    if gate == "mutation":
        language = (hints.get("language") or "unknown").lower()
        return mutation_signature(failure, language=language, project_root=project_root)
    if gate == "visual":
        return visual_signature(failure, project_root=project_root)
    if gate == "a11y":
        return a11y_signature(failure, project_root=project_root)
    if gate == "console":
        return console_signature(failure, project_root=project_root)
    # Generic fallback — readable string from name + location + first 20 chars of detail
    loc = failure.get("location") or ""
    detail = (failure.get("detail") or "").strip()[:40].replace(":", "_")
    return f"{gate}:{failure.get('name', '?')}:{loc}:{detail}"


def is_same(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return a == b


if __name__ == "__main__":  # pragma: no cover — manual sanity
    f = {"name": "ruff::E501", "detail": "Line too long", "location": "api.py:120:88"}
    print(compute("static", f, {"tool": "ruff", "project_root": "/x"}))
    g = {"name": "tests/test_leads.py::test_modal", "detail": "AssertionError: foo", "location": "tests/test_leads.py:42"}
    print(compute("unit", g, {"framework": "pytest"}))
    h = {"name": "test_leads.py::test_reject", "detail": "Timeout 30000ms exceeded", "location": "tests/test_leads.py:148"}
    print(compute("playwright", h, {"runner": "pytest-playwright"}))
