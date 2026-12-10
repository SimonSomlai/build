"""
/test loop controller — Phase 2 (Ralph loop + auto-fix sub-agents).

Three modes:

  1. Full pass (default):
       loop_controller.py --project-root .
     Generates run-id, classifies diff, runs requested gates in order. An
     ordinary auto-fix failure writes a fix-request and exits 3; terminal and
     human-review states use the exit codes below. On full green, an eligible
     run moves test/last-green unless --no-tag is set, then exits 0.

  2. Single-gate retry:
       loop_controller.py --gate {name} --run-id {rid} [--fix-report-file PATH]
     Resumes an existing run. Re-runs the named gate, appends to its attempts.
     If the same signature occurs in 3 distinct attempts: marks the gate
     circuit-broken and terminates. If the gate now passes, a changed-tree
     confirmation runs all requested gates; otherwise it cascades the still
     unfinished requested gates.

  3. Phase 1 / CI mode:
       loop_controller.py --project-root . --no-fix
     Runs every applicable gate exactly once. Writes report + summary.
     Exit 0 if all pass, 1 if any fail. No fix-request, no exit 3.

Exit codes:
  0 — all applicable requested gates passed; eligible tag move unless --no-tag
  1 — terminal failure (circuit, error, reauthor, or confirmation failure)
  2 — invalid invocation or unsafe/mismatched resume precondition
  3 — fix needed; fix-request.json written; loop expects Claude to spawn a
      fix sub-agent then re-invoke this controller with --gate ... --run-id ...
  4 — bound visual human review required
"""

from __future__ import annotations

import argparse
import ast
import ctypes
import errno
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import level  # noqa: E402
from common import (  # noqa: E402
    evidence_dir as make_evidence_dir,
    fix_request as build_fix_request,
    failure as make_failure,
    iso_now,
    open_evidence_dir,
    read_json,
    resolve_evidence_dir,
    revalidate_evidence_dir,
    run_bound_classifier,
    run_id as gen_run_id,
    run_subprocess,
    short_status,
    validate_run_id,
    write_json,
)


HERE = Path(__file__).resolve().parent
ALL_GATES = ["static", "unit", "security", "mutation", "playwright", "visual", "a11y", "console"]
GATE_LABELS = {
    "static": "static (types + lint)",
    "unit": "unit",
    "security": "security (pre-screen)",
    "mutation": "mutation",
    "playwright": "playwright (e2e)",
    "visual": "visual regression",
    "a11y": "a11y (axe)",
    "console": "console errors",
}
CIRCUIT_BREAKER_STRIKES = 3
CONTROLLER_CLAIM_NAME = ".controller-claim.json"


def controller_root_claim_name(rid: str) -> str:
    """Evidence-root allocation marker that survives run-directory rebinding."""
    return f".controller-claim-{validate_run_id(rid)}.json"

# Exit codes
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_FIX_NEEDED = 3
EXIT_HUMAN_REVIEW = 4


class PostGateClassificationError(RuntimeError):
    """A gate child changed the frozen classifier inputs before consumption."""


# Per-gate fix mode
FIX_MODE_AUTO = "auto-fix"
FIX_MODE_FIX_ONCE = "fix-once-then-confirm"
FIX_MODE_REAUTHOR = "restart-with-independent-test-authoring"
FIX_MODE = {
    "static": FIX_MODE_AUTO,
    "unit": FIX_MODE_AUTO,
    "security": FIX_MODE_AUTO,
    "mutation": FIX_MODE_REAUTHOR,
    "playwright": FIX_MODE_AUTO,
    "visual": FIX_MODE_FIX_ONCE,
    "a11y": FIX_MODE_AUTO,
    "console": FIX_MODE_AUTO,
}

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_GENERATED_GATE_SPECS = {
    "a11y": ("tests/_a11y-scanner.py", "tests/_a11y-scanner.spec.ts"),
    "console": ("tests/_console-capture.py", "tests/_console-capture.spec.ts"),
}
_PYTEST_REASON_PLUGIN = "_phase2_pytest_reason_plugin"
_PYTEST_BASE_PLUGIN_CANDIDATES = (
    "anyio.pytest_plugin",
    "pytest_metadata.plugin",
    "pytest_jsonreport.plugin",
)
_PYTEST_BROWSER_PLUGIN_CANDIDATES = (
    "pytest_base_url.plugin",
    "pytest_playwright.pytest_playwright",
)
_GATE_SEALED_ENV_VARS = (
    "OPS_DB_URL",
    "OPS_DB_PATH",
    "BASE_URL",
    "AUTH_ENFORCED",
    "AIOS_API_URL",
    "AIOS_RECEIVER_URL",
    "AIOS_API_TOKEN",
    "AIOS_OWNER_KEY",
    "AIOS_MEMBER_KEY",
    "AIOS_AGENT_KEY",
    "PYTHONHOME",
    "PYTHONOPTIMIZE",
    "NODE_OPTIONS",
    "NODE_PATH",
    "TEST_SIGNIN_PATH",
    "PHASE2_CLASSIFICATION_EVIDENCE_DIR",
    "PHASE2_PLAN_SHA256",
    "PHASE2_LEVEL_CONTRACT_SHA256",
    "PHASE2_EVIDENCE_DIR",
    "PHASE2_EVIDENCE_PROJECT_ID",
    "PHASE2_EVIDENCE_TESTS_ID",
    "PHASE2_EVIDENCE_ROOT_ID",
    "PHASE2_EVIDENCE_RUN_ID",
)
_PYTEST_REASON_PLUGIN_SOURCE = '''"""Controller-owned pytest outcome provenance."""
import pytest


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    declared_reason = getattr(report, "wasxfail", None)
    if isinstance(declared_reason, str) and declared_reason.strip():
        receipt = {
            "reason": declared_reason.strip(),
            "source": "pytest.TestReport.wasxfail",
            "when": report.when,
        }
        extra = getattr(report, "_json_report_extra", None)
        if isinstance(extra, dict):
            extra.setdefault("metadata", {})["phase2_declared_outcome"] = receipt
'''


# ---------------------------------------------------------------------------
# Contract enforcement (the anti-laziness layer, Phase 1)
# ---------------------------------------------------------------------------

_LEVEL_CONTRACT_KEYS = {
    "version", "level", "reasons", "floor_reason", "baseline",
    "head_commit", "signals", "required_stages", "budget", "seal",
    "project_root",
}
_LEVEL_SIGNAL_KEYS = {
    "n_files", "n_lines", "change_class", "danger_classes",
    "danger_evidence", "extreme_dirs", "import_inherited",
    "schema_touched", "ui_present", "server_bootable", "spec_present",
    "risk_scope",
}
_LEVEL_DANGER_KEYS = {"security", "destructive", "exec"}
_CHANGE_CLASSES = {
    "no-diff", "docs-only", "config-only", "schema-only",
    "backend-only", "frontend-only", "mixed",
}


def _regular_json_with_sha256(
    path: Path,
    label: str,
    evidence_handle=None,
) -> tuple[dict, str]:
    path = Path(path)
    if evidence_handle is not None:
        try:
            relative = path.relative_to(evidence_handle.path)
        except ValueError as exc:
            raise ValueError(f"{label} is outside the held evidence directory") from exc
        raw = evidence_handle.read_regular_bytes(relative, label)
    else:
        parent = path.parent
        canonical = (
        parent.is_absolute()
        and parent.parent.name == "_evidence"
        and parent.parent.parent.name == "tests"
        )
        if canonical:
            project_root = parent.parent.parent.parent
            with open_evidence_dir(
                project_root, parent.name, create=False
            ) as opened_evidence:
                raw = opened_evidence.read_regular_bytes(path.name, label)
        else:
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"{label} is not a regular file")
            raw = path.read_bytes()
    try:
        value = json.loads(raw)
    except Exception as exc:
        raise ValueError(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} is not a JSON object")
    return value, hashlib.sha256(raw).hexdigest()


def validate_level_contract(contract: dict, plan: dict) -> None:
    """Validate the classifier's complete canonical level-contract shape."""
    if set(contract) != _LEVEL_CONTRACT_KEYS:
        raise ValueError("level contract top-level keys are not canonical")
    if type(contract.get("version")) is not int or contract["version"] != 1:
        raise ValueError("level contract version is invalid")
    level_name = contract.get("level")
    if level_name not in level.BUDGET:
        raise ValueError("level contract level is invalid")
    signals = contract.get("signals")
    if not isinstance(signals, dict) or set(signals) != _LEVEL_SIGNAL_KEYS:
        raise ValueError("level contract signals are not canonical")
    if type(signals.get("ui_present")) is not bool:
        raise ValueError("level contract ui_present signal is invalid")
    for key in ("schema_touched", "server_bootable", "spec_present"):
        if type(signals.get(key)) is not bool:
            raise ValueError(f"level contract {key} signal is invalid")
    for key in ("n_files", "n_lines"):
        if (
            not isinstance(signals.get(key), int)
            or isinstance(signals.get(key), bool)
            or signals[key] < 0
        ):
            raise ValueError(f"level contract {key} signal is invalid")
    if signals.get("change_class") not in _CHANGE_CLASSES:
        raise ValueError("level contract change_class signal is invalid")
    if signals.get("risk_scope") not in {"repo-wide", "project"}:
        raise ValueError("level contract risk_scope signal is invalid")
    danger = signals.get("danger_evidence")
    if (
        not isinstance(danger, dict)
        or not set(danger).issubset(_LEVEL_DANGER_KEYS)
        or any(
            not isinstance(paths, list)
            or not paths
            or any(not isinstance(path, str) or not path for path in paths)
            or paths != sorted(set(paths))
            for paths in danger.values()
        )
    ):
        raise ValueError("level contract danger evidence is invalid")
    danger_classes = signals.get("danger_classes")
    if (
        not isinstance(danger_classes, list)
        or danger_classes != sorted(danger)
    ):
        raise ValueError("level contract danger classes do not match evidence")
    for key in ("extreme_dirs", "import_inherited"):
        value = signals.get(key)
        if (
            not isinstance(value, list)
            or any(not isinstance(item, str) or not item for item in value)
            or value != sorted(set(value))
        ):
            raise ValueError(f"level contract {key} signal is invalid")
    reasons = contract.get("reasons")
    if (
        not isinstance(reasons, list)
        or not reasons
        or any(
            not isinstance(reason, dict)
            or set(reason) != {"level", "why"}
            or reason.get("level") not in level.BUDGET
            or not isinstance(reason.get("why"), str)
            or not reason["why"]
            for reason in reasons
        )
    ):
        raise ValueError("level contract reasons are invalid")
    if level.max_level(*(reason["level"] for reason in reasons)) != level_name:
        raise ValueError("level contract level does not match its reasons")
    if reasons[0]["level"] != level_name:
        raise ValueError("level contract first reason does not establish its floor")
    if contract.get("floor_reason") != reasons[0]["why"]:
        raise ValueError("level contract floor reason is inconsistent")
    required = contract.get("required_stages")
    expected_required = level.required_stages(
        level_name, ui_present=signals["ui_present"]
    )
    if required != expected_required:
        raise ValueError("level contract required stages are not canonical")
    if contract.get("budget") != level.BUDGET[level_name]:
        raise ValueError("level contract budget is not canonical")
    for key in ("baseline", "head_commit", "project_root"):
        if contract.get(key) != plan.get(key):
            raise ValueError(f"level contract {key} does not match plan")
    expected_seal = level._seal(
        level_name,
        expected_required,
        contract.get("head_commit"),
        danger,
    )
    if contract.get("seal") != expected_seal:
        raise ValueError("level contract seal is invalid")


def capture_classification_identity(
    evidence: Path,
    plan: dict,
    evidence_handle=None,
) -> tuple[dict, dict]:
    """Validate and freeze the classifier plan + level-contract byte identity."""
    evidence = Path(evidence)
    if (
        evidence.is_absolute()
        and evidence.parent.name == "_evidence"
        and evidence.parent.parent.name == "tests"
    ):
        evidence = revalidate_evidence_dir(evidence)
    current_plan, plan_sha = _regular_json_with_sha256(
        evidence / "plan.json", "classification plan", evidence_handle
    )
    if current_plan != plan:
        raise ValueError("classification plan bytes do not match the loaded plan")
    contract, contract_sha = _regular_json_with_sha256(
        evidence / "level-contract.json", "level contract", evidence_handle
    )
    validate_level_contract(contract, current_plan)
    identity = {
        "plan_sha256": plan_sha,
        "level_contract_sha256": contract_sha,
        "level_contract_seal": contract["seal"],
        "level": contract["level"],
        "baseline": contract.get("baseline"),
        "head_commit": contract.get("head_commit"),
        "project_root": contract.get("project_root"),
    }
    return contract, identity


def validate_bound_classification(
    agg: dict, evidence: Path, project_root: Path
) -> dict:
    """Recheck mutable classifier inputs against their pre-fixer identity."""
    if all(key in agg for key in ("run_id", "project_root", "evidence_dir")):
        evidence = validate_aggregate_binding(agg, evidence, project_root)
    elif (
        Path(evidence).is_absolute()
        and Path(evidence).parent.name == "_evidence"
        and Path(evidence).parent.parent.name == "tests"
    ):
        evidence = revalidate_evidence_dir(evidence)
    expected = agg.get("classification_identity")
    if not isinstance(expected, dict):
        raise ValueError("aggregate has no frozen classification identity")
    plan, plan_sha = _regular_json_with_sha256(
        evidence / "plan.json", "classification plan"
    )
    if plan != agg.get("plan"):
        raise ValueError("current plan does not match aggregate-embedded plan")
    if expected.get("plan_sha256") != plan_sha:
        raise ValueError("classification plan hash changed after initialization")
    if plan.get("project_root") != str(project_root):
        raise ValueError("classification plan project_root does not match invocation")
    contract, observed = capture_classification_identity(evidence, plan)
    if observed != expected:
        raise ValueError("classification/level-contract identity changed after initialization")
    return contract


def validate_post_gate_classification(
    evidence: Path,
    project_root: Path,
    expected_contract: dict,
    expected_identity: dict,
    evidence_handle=None,
) -> None:
    """Revalidate frozen classifier bytes before inspecting gate output."""
    if not isinstance(expected_contract, dict):
        raise ValueError("gate execution has no frozen level contract")
    if not isinstance(expected_identity, dict):
        raise ValueError("gate execution has no frozen classification identity")
    canonical_root = Path(project_root).resolve(strict=True)
    if evidence_handle is not None:
        evidence_handle.revalidate()
        canonical_evidence = evidence_handle.path
        if evidence_handle.project_root != canonical_root:
            raise ValueError("held evidence project does not match gate invocation")
        if canonical_evidence != Path(evidence):
            raise ValueError("held evidence directory does not match gate invocation")
    else:
        canonical_evidence = revalidate_evidence_dir(Path(evidence))
        expected_evidence = resolve_evidence_dir(
            canonical_root, canonical_evidence.name, create=False
        )
        if canonical_evidence != expected_evidence:
            raise ValueError("gate evidence directory does not match project invocation")
    plan, plan_sha = _regular_json_with_sha256(
        canonical_evidence / "plan.json", "classification plan", evidence_handle
    )
    if plan_sha != expected_identity.get("plan_sha256"):
        raise ValueError("classification plan hash changed during gate execution")
    if plan.get("project_root") != str(canonical_root):
        raise ValueError("classification plan project_root does not match invocation")
    current_contract, observed_identity = capture_classification_identity(
        canonical_evidence, plan, evidence_handle
    )
    if current_contract != expected_contract:
        raise ValueError("level contract changed during gate execution")
    if observed_identity != expected_identity:
        raise ValueError("classification identity changed during gate execution")


def terminalize_classification_error(agg: dict, evidence: Path, detail: str) -> int:
    agg["status"] = "fail"
    agg["ended_at"] = iso_now()
    agg["terminal_failure"] = {
        "gate": "controller",
        "reason": f"classification contract invalid: {detail}",
    }
    write_aggregated(agg, evidence)
    write_summary(evidence)
    print(f"classification contract invalid: {detail}", file=sys.stderr)
    return EXIT_FAIL

def _load_contract(evidence: Path) -> dict | None:
    cpath = evidence / "level-contract.json"
    if not cpath.exists():
        return None
    contract, _ = _regular_json_with_sha256(cpath, "level contract")
    return contract


def load_enforced_set(evidence: Path) -> set[str]:
    """Return enforced gates from a present, parseable level contract.

    New and resumed controller runs additionally validate and hash-bind the
    contract against the classification plan before using this projection.
    """
    contract = _load_contract(evidence)
    if not contract:
        raise ValueError("level contract is missing")
    return set(level.enforced_gate_names(contract))


def receipt_ok(gate: str, result: dict) -> tuple[bool, str]:
    """Independent, controller-side check that a `pass` did real work — not the
    gate's own say-so. Only gates Phase 1 enforces are checked; others pass."""
    ex = result.get("extra") or {}

    def nested_receipts(
        *, expected_count: int | None = None, allowed_types: set[str] | None = None
    ) -> tuple[bool, str]:
        receipts = ex.get("nested_receipts")
        if not isinstance(receipts, list) or not receipts:
            return False, f"{gate} pass has no nested structured receipt"
        if expected_count is not None and len(receipts) != expected_count:
            return False, (
                f"{gate} nested receipt count is {len(receipts)}, expected "
                f"{expected_count}"
            )
        seen_paths: set[str] = set()
        for receipt in receipts:
            if not isinstance(receipt, dict):
                return False, f"{gate} nested receipt is not an object"
            receipt_type = receipt.get("type")
            if allowed_types is not None and receipt_type not in allowed_types:
                return False, f"{gate} nested receipt type is not allowed: {receipt_type!r}"
            raw_path = receipt.get("path")
            digest = receipt.get("sha256")
            records = receipt.get("records")
            if not isinstance(raw_path, str) or not raw_path:
                return False, f"{gate} nested receipt path is missing"
            path = Path(raw_path)
            if not path.is_absolute() or not path.is_file() or path.is_symlink():
                return False, f"{gate} nested receipt is not a current regular file: {raw_path}"
            resolved = str(path.resolve())
            if resolved in seen_paths:
                return False, f"{gate} nested receipt path is duplicated: {raw_path}"
            seen_paths.add(resolved)
            if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
                return False, f"{gate} nested receipt SHA-256 is invalid"
            if _file_sha256(path) != digest:
                return False, f"{gate} nested receipt bytes changed after the runner"
            if not isinstance(records, int) or isinstance(records, bool) or records <= 0:
                return False, f"{gate} nested receipt has no positive record count"
        return True, ""

    if gate == "unit":
        collected = ex.get("collected", 0)
        if collected <= 0:
            return False, "unit reported pass but collected 0 tests"
        passed = ex.get("passed", 0)
        skipped = ex.get("skipped", 0)
        if (
            not isinstance(passed, int)
            or not isinstance(skipped, int)
            or passed + skipped != collected
            or ex.get("failed", 0)
            or ex.get("errors", 0)
        ):
            return False, (f"unit pass inconsistent: collected={collected} "
                           f"passed={passed} skipped={skipped} "
                           f"failed={ex.get('failed')} errors={ex.get('errors')}")
        structured_tools = [
            tool for tool in result.get("tools") or []
            if tool.get("name") in {"pytest", "vitest", "jest"}
            and tool.get("status") == "pass"
        ]
        if structured_tools:
            ok, why = nested_receipts(
                expected_count=len(structured_tools),
                allowed_types={
                    "pytest-json-report", "vitest-json-report", "jest-json-report"
                },
            )
            if not ok:
                return ok, why
        return True, ""
    if gate == "static":
        if not ex.get("checkers_ran"):
            return False, "static reported pass but no checker actually ran"
        return True, ""
    if gate == "security":
        risk_files = ex.get("risk_files")
        dispositions = ex.get("scope_dispositions")
        if ex.get("hard_findings") != 0:
            return False, "security pass does not declare exactly zero hard findings"
        if not isinstance(ex.get("files_scanned"), int) or ex["files_scanned"] <= 0:
            return False, "security reported pass without a positive scanned-file count"
        if ex.get("scope_complete") is not True:
            return False, "security reported pass without a complete reconstructed scope"
        if (
            not isinstance(risk_files, list)
            or not risk_files
            or not isinstance(dispositions, dict)
            or set(dispositions) != set(risk_files)
        ):
            return False, "security risk-file/disposition receipt is missing or partial"
        expected_scope_hash = hashlib.sha256(json.dumps(
            {
                "risk_files": sorted(risk_files),
                "scope_dispositions": {
                    key: dispositions[key] for key in sorted(dispositions)
                },
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()).hexdigest()
        if ex.get("risk_scope_sha256") != expected_scope_hash:
            return False, "security risk-scope hash is missing or inconsistent"
        return True, ""
    if gate == "playwright":
        executed = ex.get("executed_nodes", 0)
        if not isinstance(executed, int) or executed <= 0:
            return False, "playwright reported pass without a positive executed-node receipt"
        receipts = ex.get("runner_receipts")
        if not isinstance(receipts, list) or not receipts:
            return False, "playwright reported pass without runner receipts"
        for receipt in receipts:
            if not isinstance(receipt, dict) or receipt.get("status") != "pass":
                return False, "playwright pass includes a non-pass runner receipt"
            if not isinstance(receipt.get("executed"), int) or receipt["executed"] <= 0:
                return False, "playwright runner receipt is hollow"
            if receipt.get("failed") not in (0, None):
                return False, "playwright runner receipt contains failures"
        ok, why = nested_receipts(
            expected_count=len(receipts),
            allowed_types={"pytest-json-report", "playwright-json-report"},
        )
        if not ok:
            return ok, why
        return True, ""
    if gate == "visual":
        executed = ex.get("executed_nodes")
        passed = ex.get("passed")
        skipped = ex.get("skipped")
        if (
            not isinstance(executed, int)
            or isinstance(executed, bool)
            or executed <= 0
            or not isinstance(passed, int)
            or isinstance(passed, bool)
            or passed <= 0
            or not isinstance(skipped, int)
            or isinstance(skipped, bool)
            or passed + skipped != executed
            or ex.get("failed") not in (0, None)
            or ex.get("errors") not in (0, None)
        ):
            return False, "visual pass has a hollow or inconsistent outcome receipt"
        ok, why = nested_receipts(
            expected_count=1,
            allowed_types={"pytest-json-report", "playwright-json-report"},
        )
        if not ok:
            return ok, why
        return True, ""
    if gate in {"a11y", "console"}:
        observed = ex.get("routes_scanned") if gate == "a11y" else ex.get("routes_visited")
        expected = ex.get("routes_expected")
        if (
            not isinstance(observed, int)
            or isinstance(observed, bool)
            or observed <= 0
            or not isinstance(expected, int)
            or isinstance(expected, bool)
            or observed != expected
            or ex.get("route_receipt_problems") not in ([], None)
        ):
            return False, f"{gate} pass has incomplete route coverage"
        ok, why = nested_receipts(
            expected_count=1,
            allowed_types={
                "a11y-route-report" if gate == "a11y" else "console-route-report"
            },
        )
        if not ok:
            return ok, why
        return True, ""
    return True, ""


def _skip_is_legit(result: dict) -> bool:
    """A skip is legitimate (not a failure) only when the diff genuinely doesn't
    need this gate — i.e. the change_class narrowed it out. A skip for a missing
    tool or 'nothing to scan' on a REQUIRED gate is a gap, not a green."""
    blob = f"{result.get('skip_reason') or ''} {result.get('summary') or ''}".lower()
    return "change_class" in blob


def enforce(gate: str, result: dict, enforced: set[str]) -> dict:
    """Apply the contract to a gate result. Enforced-required gates must end in a
    non-hollow `pass`; a required-skip (missing tool / no infra) or a hollow pass
    is rewritten to `fail`. Non-enforced gates pass through untouched."""
    status = result.get("status")
    if status == "pass":
        ok, why = receipt_ok(gate, result)
        if not ok:
            return _downgrade(result, gate, f"{gate}:hollow-pass",
                              f"gate reported pass but its work receipt is invalid — {why}")
        return result
    if gate not in enforced:
        return result
    if status == "skip" and not _skip_is_legit(result):
        reason = result.get("skip_reason") or result.get("summary") or "required gate did not run"
        return _downgrade(result, gate, f"{gate}:required-skip",
                          f"required at this level but skipped — {reason}. Install the tool or add the "
                          f"missing test infrastructure; a required check that can't run is not a green.")
    return result


def _downgrade(result: dict, gate: str, signature: str, detail: str) -> dict:
    """Rewrite a gate result to `fail` and append the enforcement failure so the
    Ralph loop / breaker treat it like any other failure."""
    out = dict(result)
    out["status"] = "fail"
    out["summary"] = f"[enforced] {detail}"
    fails = list(out.get("failures") or [])
    fails.append(make_failure(name=f"{gate}::enforcement", detail=detail, signature=signature))
    out["failures"] = fails
    out["enforcement"] = {"downgraded": True, "signature": signature}
    return out


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="/test")
    ap.add_argument("--project-root", default=".", help="Project under test (default: cwd)")
    ap.add_argument("--gates", default=",".join(ALL_GATES),
                    help=f"Comma-separated subset of: {','.join(ALL_GATES)}")
    ap.add_argument("--run-id", default=None,
                    help="Override generated run-id, or resume a prior run (use with --gate)")
    ap.add_argument("--gate", default=None,
                    help="Single-gate retry mode. Re-runs only this gate; on pass, "
                         "continues unfinished requested gates or confirms every "
                         "requested gate after a tree change. Requires --run-id.")
    ap.add_argument("--no-fix", action="store_true",
                    help="Phase 1 mode: no auto-fix loop. Exit 0 on full green, 1 on any "
                         "failure. No fix-request written.")
    ap.add_argument("--fix-report-file", default=None,
                    help="(Used in single-gate retry) Path to the fix sub-agent's report. "
                         "Logged into fix_history[]")
    ap.add_argument("--no-tag", action="store_true",
                    help="Skip moving test/last-green tag even on full green")
    ap.add_argument("--base", default=None,
                    help="Explicit diff baseline (git ref) handed to classify_diff. Verify "
                         "everything since <ref> — for already-committed/legacy code where a "
                         "clean tree would classify as no-diff and skip every gate.")
    ap.add_argument("--plan", default=None,
                    help="Path to the driving spec/plan for a new full pass. Forwarded to "
                         "classification so the level contract records spec presence; retry "
                         "runs must reuse the frozen classification and reject this option.")
    ap.add_argument("--accept-baseline", action="store_true",
                    help="(Visual gate human-review) Promote actual screenshots to baselines "
                         "for the latest visual attempt's failures and mark the gate pass.")
    ap.add_argument("--fix-anyway", action="store_true",
                    help="(Visual gate human-review) Reject the diff, treat as a regular "
                         "failure, route through the standard fix sub-agent.")
    return ap.parse_args()


# ---------------------------------------------------------------------------
# Gate execution
# ---------------------------------------------------------------------------

def _module_importable(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def pytest_plugin_allowlist(gate: str | None = None) -> tuple[str, ...]:
    candidates = list(_PYTEST_BASE_PLUGIN_CANDIDATES)
    if gate in {"playwright", "visual", "a11y", "console"}:
        candidates.extend(_PYTEST_BROWSER_PLUGIN_CANDIDATES)
    return tuple(plugin for plugin in candidates if _module_importable(plugin)) + (
        _PYTEST_REASON_PLUGIN,
    )


def gate_subprocess_env(
    evidence: Path,
    gate: str | None = None,
    *,
    contract: dict | None = None,
    classification_identity: dict | None = None,
    evidence_handle=None,
) -> dict[str, str]:
    """Install the controller-owned pytest outcome-reason evidence plugin.

    pytest-json-report 1.5 normalizes xfail/xpass outcomes but drops
    ``TestReport.wasxfail``. The plugin records that actual pytest-selected
    declaration in report metadata so the final inventory never relabels an
    assertion traceback as the reason.
    """
    evidence = Path(evidence)
    # Never reuse an ignored, fixer-writable import directory. A stale
    # ``sitecustomize.py`` beside the evidence plugin would execute before the
    # gate runner and could tamper with collection before any source-tree seal
    # is consulted. A fresh private directory contains exactly one known file
    # for this invocation and is removed by ``run_gate`` after the child exits.
    # Keep executable import material outside mutable evidence ancestry.  A
    # gate may replace its evidence pathname while it runs; if PYTHONPATH were
    # below that pathname, the child could be redirected to an attacker-owned
    # sitecustomize before any post-child classification check was possible.
    plugin_dir = Path(
        tempfile.mkdtemp(prefix="phase2-pytest-plugin-")
    ).resolve(strict=True)
    os.chmod(plugin_dir, 0o700)
    plugin_path = plugin_dir / f"{_PYTEST_REASON_PLUGIN}.py"
    plugin_path.write_text(_PYTEST_REASON_PLUGIN_SOURCE, encoding="utf-8")
    os.chmod(plugin_path, 0o600)
    entries = list(plugin_dir.iterdir())
    if entries != [plugin_path] or plugin_path.is_symlink():
        shutil.rmtree(plugin_dir, ignore_errors=True)
        raise RuntimeError("controller pytest plugin directory is not exact")
    try:
        env = dict(os.environ)
        dynamic_aios_seams = {
            name
            for name in env
            if name.startswith("AIOS_")
            and name.endswith(("_URL", "_TOKEN", "_KEY"))
        }
        for name in set(_GATE_SEALED_ENV_VARS) | dynamic_aios_seams:
            env[name] = ""
        mutation_break = 60
        contract = contract if contract is not None else _load_contract(evidence)
        if contract is not None:
            current_contract, contract_sha = _regular_json_with_sha256(
                evidence / "level-contract.json", "level contract", evidence_handle
            )
            if current_contract != contract:
                raise RuntimeError("level contract changed after pre-launch validation")
            env["PHASE2_LEVEL_CONTRACT_SHA256"] = contract_sha
            if classification_identity is not None:
                if contract_sha != classification_identity.get(
                    "level_contract_sha256"
                ):
                    raise RuntimeError("level contract hash is not the frozen identity")
                _, plan_sha = _regular_json_with_sha256(
                    evidence / "plan.json", "classification plan", evidence_handle
                )
                if plan_sha != classification_identity.get("plan_sha256"):
                    raise RuntimeError(
                        "classification plan hash is not the frozen identity"
                    )
                env["PHASE2_PLAN_SHA256"] = plan_sha
                env["PHASE2_CLASSIFICATION_EVIDENCE_DIR"] = str(evidence)
        if evidence_handle is not None:
            env.update(evidence_handle.subprocess_identity_env())
        if isinstance(contract, dict):
            for stage in contract.get("required_stages") or []:
                if (
                    stage.get("stage") == "mutation"
                    and isinstance(stage.get("threshold"), int)
                ):
                    mutation_break = stage["threshold"]
                    break
        env["MUTATION_BREAK"] = str(mutation_break)
        env["MUTATION_LOW"] = "60"
        env["MUTATION_HIGH"] = "80"
        env["PYTEST_ADDOPTS"] = ""
        env["PYTHONPATH"] = str(plugin_dir)
        env["PYTHONSTARTUP"] = ""
        env["PYTHONINSPECT"] = ""
        env["PYTHONUSERBASE"] = ""
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONSAFEPATH"] = "1"
        env["PHASE2_PYTEST_PLUGIN_DIR"] = str(plugin_dir)
        env["PHASE2_PYTEST_PLUGIN_SHA256"] = _file_sha256(plugin_path)
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        # Do not inherit arbitrary owner-shell plugins: they can
        # deselect/ignore authored nodes just as effectively as
        # PYTEST_ADDOPTS. This is the sole controller-owned allowlisted plugin.
        env["PYTEST_PLUGINS"] = ",".join(pytest_plugin_allowlist(gate))
        return env
    except Exception:
        shutil.rmtree(plugin_dir, ignore_errors=True)
        raise


def _visual_review_diff_projection(diffs: list[dict]) -> list[dict]:
    """The exact artifact fields shown to the human and later approved."""
    return [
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


def validate_visual_human_review_receipt(
    result: dict,
    human_review: dict,
    evidence: Path,
    project_root: Path,
    attempt_n: int,
) -> list[str]:
    """Bind approval to the exact run, attempt, receipt, and displayed bytes."""
    problems: list[str] = []
    evidence = Path(evidence).resolve()
    project_root = Path(project_root).resolve()
    receipt_path = evidence / "visual" / "human-review.json"
    extra = result.get("extra") or {}
    result_diffs = extra.get("diffs") or []
    expected_projection = _visual_review_diff_projection(result_diffs)
    if not isinstance(human_review, dict):
        return ["visual human-review receipt is not an object"]
    if human_review.get("version") != "1":
        problems.append("visual human-review receipt version is not 1")
    if human_review.get("gate") != "visual":
        problems.append("visual human-review receipt gate is not visual")
    if human_review.get("run_id") != evidence.name:
        problems.append("visual human-review receipt is for another run")
    if human_review.get("attempt_n") != attempt_n:
        problems.append("visual human-review receipt is for another attempt")
    if extra.get("attempt_n") != attempt_n:
        problems.append("visual gate result attempt does not match aggregate attempt")
    try:
        if Path(str(human_review.get("project_root") or "")).resolve() != project_root:
            problems.append("visual human-review project_root does not match")
        if Path(str(human_review.get("evidence_dir") or "")).resolve() != evidence:
            problems.append("visual human-review evidence_dir does not match")
        if Path(str(extra.get("human_review_path") or "")).resolve() != receipt_path:
            problems.append("visual gate result points at another human-review receipt")
    except (OSError, RuntimeError, ValueError):
        problems.append("visual human-review receipt contains an invalid path")
    if human_review.get("failures") != (result.get("failures") or []):
        problems.append("visual human-review failures do not match the gate result")
    if not result_diffs or human_review.get("diffs") != expected_projection:
        problems.append("visual human-review diffs do not exactly match the gate result")
    expected_receipt_hash = extra.get("human_review_sha256")
    if (
        not isinstance(expected_receipt_hash, str)
        or not _SHA256_RE.fullmatch(expected_receipt_hash)
        or not receipt_path.is_file()
        or receipt_path.is_symlink()
        or _file_sha256(receipt_path) != expected_receipt_hash
    ):
        problems.append("visual human-review receipt hash does not match the gate result")

    attempt_dir = (evidence / "visual" / "diffs" / f"attempt-{attempt_n}").resolve()
    for index, diff in enumerate(result_diffs):
        for path_key, hash_key, required in (
            ("actual_path", "actual_sha256", True),
            ("baseline_path", "baseline_sha256", False),
            ("diff_path", "diff_sha256", False),
        ):
            value = diff.get(path_key)
            expected_hash = diff.get(hash_key)
            if not value:
                if required:
                    problems.append(f"visual diff {index} has no archived actual_path")
                elif expected_hash is not None:
                    problems.append(f"visual diff {index} has a hash without {path_key}")
                continue
            path = Path(str(value)).resolve()
            try:
                path.relative_to(attempt_dir)
            except ValueError:
                problems.append(f"visual diff {index} {path_key} is outside its attempt archive")
                continue
            if (
                not isinstance(expected_hash, str)
                or not _SHA256_RE.fullmatch(expected_hash)
                or not path.is_file()
                or path.is_symlink()
                or _file_sha256(path) != expected_hash
            ):
                problems.append(f"visual diff {index} {path_key} hash does not match")
    return problems


def _run_gate_impl(
    gate: str,
    project_root: Path,
    evidence: Path,
    contract: dict | None = None,
    classification_identity: dict | None = None,
    evidence_handle=None,
) -> dict:
    """Run a gate as a subprocess. Returns its report.json content (or an error dict)."""
    script = HERE / f"run_{gate}.py"
    cmd = [sys.executable, "-I", str(script),
           "--project-root", str(project_root),
           "--evidence-dir", str(evidence)]
    report_path = evidence / gate / "report.json"
    stale_path = evidence / gate / "report.previous.json"
    # A retry/confirmation must consume a report from THIS subprocess. Leaving
    # the prior PASS at the canonical path lets a crash or timeout look green.
    canonical_evidence = (
        evidence.is_absolute()
        and evidence.parent.name == "_evidence"
        and evidence.parent.parent.name == "tests"
    )
    try:
        if canonical_evidence:
            if evidence_handle is None or evidence_handle.path != evidence:
                raise ValueError("gate evidence directory is not held/canonical")
            evidence_handle.ensure_directory(gate)
            if evidence_handle.stat_relative(f"{gate}/report.json") is not None:
                evidence_handle.rename_relative(
                    f"{gate}/report.json",
                    f"{gate}/report.previous.json",
                    label=f"{gate} stale report",
                    replace=True,
                )
        elif report_path.exists():
            stale_path.parent.mkdir(parents=True, exist_ok=True)
            stale_path.unlink(missing_ok=True)
            os.replace(report_path, stale_path)
    except Exception as exc:
        return {
            "gate": gate,
            "status": "error",
            "summary": f"could not safely rotate prior gate report: {exc}",
            "duration_s": 0.0,
            "failures": [],
            "tools": [],
        }
    generated_specs: dict[Path, tuple[bytes, int] | None] = {}
    for relative in _GENERATED_GATE_SPECS.get(gate, ()):
        path = Path(project_root).resolve() / relative
        if path.is_symlink() or (path.exists() and not path.is_file()):
            return {
                "gate": gate,
                "status": "error",
                "summary": f"generated gate spec path is not a regular file: {path}",
                "duration_s": 0.0,
                "failures": [],
                "tools": [],
            }
        generated_specs[path] = (
            (path.read_bytes(), path.stat().st_mode & 0o7777)
            if path.is_file() else None
        )
    try:
        child_env = gate_subprocess_env(
            evidence,
            gate,
            contract=contract,
            classification_identity=classification_identity,
            evidence_handle=evidence_handle,
        )
    except Exception as exc:
        return {
            "gate": gate,
            "status": "error",
            "summary": f"could not prepare isolated gate environment: {exc}",
            "duration_s": 0.0,
            "failures": [],
            "tools": [],
        }
    plugin_dir = Path(child_env["PHASE2_PYTEST_PLUGIN_DIR"])
    classification_error: PostGateClassificationError | None = None
    classification_cause: Exception | None = None
    cleanup_errors: list[str] = []
    try:
        code, out, err = run_subprocess(
            cmd,
            timeout=1800,
            env=child_env,
        )
        if contract is not None or classification_identity is not None:
            try:
                validate_post_gate_classification(
                    evidence,
                    project_root,
                    contract,
                    classification_identity,
                    evidence_handle,
                )
            except Exception as exc:
                classification_error = PostGateClassificationError(str(exc))
                classification_cause = exc
    finally:
        # This directory is created immediately above beneath this run's
        # evidence root. It contains no user data and must not become a mutable
        # startup input for a later retry.
        try:
            shutil.rmtree(plugin_dir, ignore_errors=True)
        except Exception as exc:
            cleanup_errors.append(f"pytest plugin cleanup failed: {exc}")
        # The a11y/console runners materialize controller templates under
        # tests/. Restore a pre-existing file byte-for-byte or remove a newly
        # generated one so the gate itself cannot invalidate the tested tree.
        for path, prior in generated_specs.items():
            try:
                if path.is_symlink() or path.is_file():
                    path.unlink(missing_ok=True)
                elif path.exists():
                    shutil.rmtree(path)
                if prior is not None:
                    content, mode = prior
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
                    os.chmod(path, mode)
            except Exception as exc:
                cleanup_errors.append(f"generated spec cleanup failed for {path}: {exc}")
    if classification_error is not None:
        if cleanup_errors:
            classification_error = PostGateClassificationError(
                f"{classification_error}; cleanup error(s): "
                + "; ".join(cleanup_errors)
            )
        raise classification_error from classification_cause
    if cleanup_errors:
        return {
            "gate": gate,
            "status": "error",
            "summary": "gate cleanup failed: " + "; ".join(cleanup_errors),
            "duration_s": 0.0,
            "failures": [],
            "tools": [],
            "controller_exit_code": code,
            "controller_stdout": out[-2000:] if out else "",
            "controller_stderr": err[-2000:] if err else "",
        }
    if report_path.exists():
        try:
            if evidence_handle is not None:
                result, _ = _regular_json_with_sha256(
                    report_path, f"{gate} report", evidence_handle
                )
            else:
                result = read_json(report_path)
        except Exception as e:
            return {
                "gate": gate,
                "status": "error",
                "summary": f"report.json unreadable: {e}",
                "duration_s": 0.0,
                "failures": [],
                "tools": [],
                "controller_exit_code": code,
                "controller_stderr": err[-2000:] if err else "",
            }
        status = result.get("status")
        expects_zero = status in {"pass", "skip"}
        if (code == 0) != expects_zero:
            return {
                "gate": gate,
                "status": "error",
                "summary": (
                    f"gate subprocess/report mismatch: exit={code}, "
                    f"report status={status!r}"
                ),
                "duration_s": result.get("duration_s", 0.0),
                "failures": list(result.get("failures") or []) + [
                    make_failure(
                        name=f"{gate}::subprocess-report",
                        detail=(
                            f"gate subprocess exited {code} but its newly produced "
                            f"report declared {status!r}"
                        ),
                        signature=f"{gate}:subprocess-report-mismatch",
                    )
                ],
                "tools": result.get("tools") or [],
                "controller_exit_code": code,
                "controller_stdout": out[-2000:] if out else "",
                "controller_stderr": err[-2000:] if err else "",
                "reported_result": result,
            }
        if (
            gate == "visual"
            and status == "fail"
            and (result.get("extra") or {}).get("human_review_required") is True
        ):
            human_review_path = evidence / gate / "human-review.json"
            try:
                human_review = read_json(human_review_path)
            except Exception as exc:
                return {
                    "gate": gate,
                    "status": "error",
                    "summary": f"visual human-review receipt is unreadable: {exc}",
                    "duration_s": result.get("duration_s", 0.0),
                    "failures": result.get("failures") or [],
                    "tools": result.get("tools") or [],
                    "controller_exit_code": code,
                }
            attempt_n = (result.get("extra") or {}).get("attempt_n")
            review_problems = validate_visual_human_review_receipt(
                result,
                human_review,
                evidence,
                project_root,
                attempt_n,
            ) if isinstance(attempt_n, int) and attempt_n > 0 else [
                "visual gate result has no valid attempt number"
            ]
            if review_problems:
                return {
                    "gate": gate,
                    "status": "error",
                    "summary": "visual human-review receipt is invalid: " + "; ".join(review_problems),
                    "duration_s": result.get("duration_s", 0.0),
                    "failures": result.get("failures") or [],
                    "tools": result.get("tools") or [],
                    "controller_exit_code": code,
                }
            # ``awaiting-human`` is controller state, not a canonical gate
            # result status. Preserve the source result for evidence while
            # exposing the transition to the loop state machine.
            result["canonical_status"] = "fail"
            result["status"] = "awaiting-human"
            result["human_review_path"] = str(human_review_path)
        result["controller_exit_code"] = code
        return result
    return {
        "gate": gate,
        "status": "error",
        "summary": "gate script did not produce report.json",
        "duration_s": 0.0,
        "failures": [],
        "tools": [],
        "controller_exit_code": code,
        "controller_stdout": out[-2000:] if out else "",
        "controller_stderr": err[-2000:] if err else "",
    }


def run_gate(
    gate: str,
    project_root: Path,
    evidence: Path,
    contract: dict | None = None,
    classification_identity: dict | None = None,
) -> dict:
    """Run a gate while retaining canonical evidence identity across child I/O."""
    evidence = Path(evidence)
    canonical = (
        evidence.is_absolute()
        and evidence.parent.name == "_evidence"
        and evidence.parent.parent.name == "tests"
    )
    if not canonical:
        return _run_gate_impl(
            gate,
            project_root,
            evidence,
            contract,
            classification_identity,
        )
    try:
        with open_evidence_dir(
            project_root, evidence.name, create=False
        ) as evidence_handle:
            if evidence_handle.path != evidence:
                raise ValueError("gate evidence directory is not canonical")
            return _run_gate_impl(
                gate,
                project_root,
                evidence,
                contract,
                classification_identity,
                evidence_handle,
            )
    except PostGateClassificationError:
        raise
    except Exception as exc:
        return {
            "gate": gate,
            "status": "error",
            "summary": f"could not retain safe gate evidence identity: {exc}",
            "duration_s": 0.0,
            "failures": [],
            "tools": [],
        }


# ---------------------------------------------------------------------------
# Aggregated state helpers
# ---------------------------------------------------------------------------

def tree_fingerprint(project_root: Path) -> str:
    """Hash the complete git-visible source tree that gate receipts describe.

    A late fixer can invalidate an earlier green gate without changing HEAD, so
    the confirmation sweep binds its receipts to HEAD + tracked diff + untracked
    files. Ignored runtime/evidence files are deliberately absent. A small
    filesystem fallback preserves the invariant for non-git test fixtures.
    """
    project_root = Path(project_root).resolve()
    digest = hashlib.sha256()
    code, out, _ = run_subprocess(
        ["git", "rev-parse", "--show-toplevel"], cwd=project_root, timeout=10
    )
    if code == 0:
        repo_root = Path(out.strip()).resolve()
        for cmd in (
            ["git", "rev-parse", "HEAD"],
            ["git", "diff", "--binary", "--no-ext-diff", "HEAD", "--", "."],
            ["git", "diff", "--cached", "--binary", "--no-ext-diff", "HEAD", "--", "."],
            ["git", "diff", "--binary", "--no-ext-diff", "--", "."],
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        ):
            rc, stdout, stderr = run_subprocess(cmd, cwd=repo_root, timeout=60)
            if rc != 0:
                raise RuntimeError(f"tree fingerprint command failed: {cmd!r}: {stderr}")
            digest.update("\0".join(cmd).encode())
            digest.update(b"\0")
            digest.update(stdout.encode(errors="surrogateescape"))
        rc, untracked, stderr = run_subprocess(
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
            cwd=repo_root,
            timeout=60,
        )
        if rc != 0:
            raise RuntimeError(f"untracked tree fingerprint failed: {stderr}")
        for rel in sorted(value for value in untracked.split("\0") if value):
            path = (repo_root / rel).resolve(strict=False)
            try:
                path.relative_to(repo_root)
            except ValueError as exc:
                raise RuntimeError(f"untracked path escapes repository: {rel!r}") from exc
            raw_path = repo_root / rel
            digest.update(rel.encode(errors="surrogateescape"))
            digest.update(b"\0")
            if raw_path.is_symlink():
                digest.update(b"symlink\0")
                digest.update(os.readlink(raw_path).encode(errors="surrogateescape"))
            elif raw_path.is_file():
                digest.update(b"file\0")
                digest.update(raw_path.read_bytes())
            else:
                raise RuntimeError(f"untracked path is not a regular file/symlink: {rel!r}")
        return digest.hexdigest()

    ignored_parts = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"}
    for path in sorted(project_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(project_root)
        if any(part in ignored_parts for part in rel.parts):
            continue
        if len(rel.parts) >= 2 and rel.parts[:2] == ("tests", "_evidence"):
            continue
        digest.update(rel.as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def begin_confirmation_sweep(
    agg: dict,
    project_root: Path,
    *,
    reason: str,
) -> dict:
    """Invalidate every stale terminal receipt after a tree-changing fix.

    Attempts and fixer history remain as evidence, but no final PASS can be
    issued until every originally requested gate has a fresh receipt on this
    exact tree. A later fix calls this again, increments the generation, and
    discards the in-progress confirmation receipts.
    """
    previous = agg.get("confirmation_sweep") or {}
    required = list(agg.get("requested_gates") or ALL_GATES)
    confirmation = {
        "required": True,
        "generation": int(previous.get("generation") or 0) + 1,
        "status": "in-progress",
        "reason": reason,
        "started_at": iso_now(),
        "completed_at": None,
        "tree_sha256": tree_fingerprint(project_root),
        "required_gates": required,
        "gate_receipts": {},
        "problems": [],
    }
    agg["confirmation_sweep"] = confirmation
    agg["status"] = "in-progress"
    for gate in required:
        finalize_gate(agg, gate, None)
    return confirmation


def record_confirmation_receipt(
    agg: dict,
    gate: str,
    attempt_n: int,
    result: dict,
    project_root: Path,
) -> None:
    confirmation = agg.get("confirmation_sweep") or {}
    if not confirmation.get("required") or gate not in confirmation.get("required_gates", []):
        return
    observed = tree_fingerprint(project_root)
    expected = confirmation.get("tree_sha256")
    if observed != expected:
        confirmation["status"] = "invalidated"
        confirmation.setdefault("problems", []).append(
            f"tree changed during confirmation before {gate} receipt: "
            f"expected {expected}, observed {observed}"
        )
    confirmation.setdefault("gate_receipts", {})[gate] = {
        "attempt_n": attempt_n,
        "status": result.get("status", "error"),
        "tree_sha256": observed,
        "recorded_at": iso_now(),
    }


def confirmation_sweep_ok(agg: dict, project_root: Path) -> tuple[bool, list[str]]:
    confirmation = agg.get("confirmation_sweep") or {}
    if not confirmation.get("required"):
        initial = agg.get("initial_tree_sha256")
        if initial:
            observed = tree_fingerprint(project_root)
            if observed != initial:
                return False, [
                    "tested tree changed during the run without a confirmation sweep: "
                    f"expected {initial}, observed {observed}"
                ]
        return True, []
    problems = list(confirmation.get("problems") or [])
    expected = confirmation.get("tree_sha256")
    observed = tree_fingerprint(project_root)
    if observed != expected:
        problems.append(
            f"post-fix tree changed after confirmation started: expected {expected}, observed {observed}"
        )
    receipts = confirmation.get("gate_receipts") or {}
    for gate in confirmation.get("required_gates") or []:
        receipt = receipts.get(gate)
        if not receipt:
            problems.append(f"confirmation gate did not rerun: {gate}")
            continue
        if receipt.get("tree_sha256") != expected:
            problems.append(f"confirmation gate ran on a different tree: {gate}")
        if receipt.get("status") not in {"pass", "skip"}:
            problems.append(
                f"confirmation gate was not terminal green: {gate}={receipt.get('status')}"
            )
    return not problems, problems


def _pytest_outcome_detail(test: dict) -> tuple[str, str]:
    """Return diagnostic detail without pretending it is a declared reason."""
    for phase in ("setup", "call", "teardown"):
        phase_data = test.get(phase) or {}
        for field in ("longrepr", "crash", "stderr"):
            detail = phase_data.get(field)
            if not detail:
                continue
            rendered = (
                detail.strip()
                if isinstance(detail, str)
                else json.dumps(detail, sort_keys=True).strip()
            )
            if rendered:
                return rendered, f"{phase}.{field}"
    return "", ""


def _declared_skip_reason(longrepr: str) -> str:
    """Extract only pytest's declared ``Skipped:`` payload.

    pytest-json-report can render a skip location as a Python tuple containing
    an absolute path. Parsing that tuple avoids both leaking the path and
    accidentally retaining its closing quote/parenthesis in the reason.
    """
    try:
        rendered = ast.literal_eval(longrepr)
    except (SyntaxError, ValueError):
        rendered = None
    candidates: list[str] = []
    if isinstance(rendered, (tuple, list)) and len(rendered) >= 3:
        candidates.append(str(rendered[2]))
    candidates.extend(reversed(longrepr.splitlines()))
    for candidate in candidates:
        marker = "Skipped:"
        if marker not in candidate:
            continue
        reason = candidate.rsplit(marker, 1)[1].strip()
        if reason:
            return reason
    return ""


def pytest_outcome_explanation(
    test: dict,
    project_root: Path,
) -> dict[str, str]:
    """Separate declared skip/xfail reason from failure/traceback detail."""
    outcome = str(test.get("outcome") or "")
    detail, detail_source = _pytest_outcome_detail(test)
    reason = ""
    reason_source = ""
    if outcome == "skipped":
        for phase in ("setup", "call", "teardown"):
            phase_data = test.get(phase) or {}
            longrepr = phase_data.get("longrepr")
            if not isinstance(longrepr, str):
                continue
            reason = _declared_skip_reason(longrepr)
            if reason:
                reason_source = f"{phase}.longrepr:Skipped"
                break
    elif outcome in {"xfailed", "xpassed"}:
        receipt = (test.get("metadata") or {}).get("phase2_declared_outcome") or {}
        recorded = receipt.get("reason")
        source = receipt.get("source")
        if (
            isinstance(recorded, str)
            and recorded.strip()
            and source == "pytest.TestReport.wasxfail"
        ):
            reason = recorded.strip()
            reason_source = source
    return {
        "reason": reason,
        "reason_source": reason_source,
        "outcome_detail": detail,
        "outcome_detail_source": detail_source,
    }


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def visual_baseline_destination(project_root: Path, baseline_name: object) -> Path:
    """Resolve an approved snapshot-relative PNG without flattening identity."""
    if not isinstance(baseline_name, str) or not baseline_name or "\\" in baseline_name:
        raise ValueError("visual baseline name is empty or contains a backslash")
    relative = Path(baseline_name)
    if (
        relative.is_absolute()
        or any(part in {"", ".", ".."} for part in relative.parts)
        or relative.suffix.lower() != ".png"
    ):
        raise ValueError(f"visual baseline name is not a safe relative PNG: {baseline_name}")
    project = Path(project_root).resolve()
    root = project / "tests" / "visual" / "__snapshots__"
    lexical = project
    for part in ("tests", "visual", "__snapshots__"):
        lexical = lexical / part
        if lexical.exists() and (lexical.is_symlink() or not lexical.is_dir()):
            raise ValueError(f"visual snapshot root component is unsafe: {lexical}")
    destination = root.joinpath(*relative.parts)
    probe = destination.parent
    while True:
        if probe.exists() and (probe.is_symlink() or not probe.is_dir()):
            raise ValueError(f"visual baseline parent is unsafe: {probe}")
        if probe == root:
            break
        if probe == root.parent:
            raise ValueError("visual baseline destination escapes snapshot root")
        probe = probe.parent
    try:
        destination.parent.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError("visual baseline destination escapes snapshot root") from exc
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise ValueError(f"visual baseline destination is unsafe: {destination}")
    return destination


def _lstat_or_none(path: Path) -> os.stat_result | None:
    """Return an entry's own metadata, including for dangling symlinks."""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _require_regular_or_missing(path: Path, label: str) -> None:
    info = _lstat_or_none(path)
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{label} must be a regular file or absent: {path}")


def _atomic_write_json(
    path: Path,
    data: dict,
    *,
    label: str,
    pre_publish=None,
) -> None:
    """Publish JSON by replacement, never by opening a caller-controlled target."""
    path = Path(path)
    _require_regular_or_missing(path, label)
    raw = json.dumps(data, indent=2, default=str).encode("utf-8")
    fd, temporary_value = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_value)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        if pre_publish is not None:
            pre_publish()
        _require_regular_or_missing(path, label)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def claim_controller_evidence(
    project_root: Path,
    rid: str,
    evidence: Path,
) -> Path:
    """Exclusively claim a new controller run without following path entries.

    Phase-A test authoring may already have populated the run directory, so an
    existing *directory* is valid.  Controller state is not: either an
    aggregate report or a prior claim means this id has already been started
    and must never be overwritten or resurrected.
    """
    with open_evidence_dir(project_root, rid, create=False) as evidence_handle:
        expected = evidence_handle.path
        if Path(evidence) != expected:
            raise ValueError(f"evidence directory is not canonical: {evidence}")

        report_path = expected / "report.json"
        marker_path = expected / CONTROLLER_CLAIM_NAME
        if evidence_handle.stat_leaf("report.json") is not None:
            raise ValueError(f"controller report already exists: {report_path}")
        if evidence_handle.stat_leaf(CONTROLLER_CLAIM_NAME) is not None:
            raise ValueError(f"controller claim already exists: {marker_path}")
        # The classifier overwrites these preauthor artifacts. Permit regular
        # files, but never let its ordinary writes traverse a supplied link.
        for name in ("plan.json", "level-contract.json"):
            evidence_handle.require_regular_or_missing(
                name, f"preauthor {name}"
            )

        payload = json.dumps({
            "version": 1,
            "run_id": rid,
            "project_root": str(evidence_handle.project_root),
            "evidence_dir": str(expected),
            "claimed_at": iso_now(),
        }, indent=2).encode("utf-8")
        # Claim in the retained evidence root first.  If the run directory is
        # concurrently renamed/replaced, this marker still consumes the id and
        # prevents a second controller from claiming the replacement.
        evidence_handle.create_exclusive_root_state_bytes(
            controller_root_claim_name(rid),
            payload,
            label="controller root claim",
        )
        # Close the stat/create interval for state that raced the root claim.
        # The root claim intentionally remains if this detects a collision.
        if evidence_handle.stat_leaf("report.json") is not None:
            raise ValueError(f"controller report already exists: {report_path}")
        if evidence_handle.stat_leaf(CONTROLLER_CLAIM_NAME) is not None:
            raise ValueError(f"controller claim already exists: {marker_path}")
        # Keep even an incomplete exclusive marker: it records that this id
        # was consumed and prevents a restart from overwriting partial work.
        evidence_handle.create_exclusive_bytes(
            CONTROLLER_CLAIM_NAME,
            payload,
            label="controller claim",
        )
        return marker_path


def validate_aggregate_binding(
    agg: dict,
    evidence: Path,
    project_root: Path,
) -> Path:
    """Bind persisted controller state to this canonical invocation."""
    if not isinstance(agg, dict):
        raise ValueError("aggregate report is not a JSON object")
    rid = validate_run_id(agg.get("run_id"))
    canonical_root = Path(project_root).resolve(strict=True)
    canonical_evidence = resolve_evidence_dir(canonical_root, rid, create=False)
    if Path(evidence) != canonical_evidence:
        raise ValueError("aggregate evidence path does not match invocation")
    if agg.get("project_root") != str(canonical_root):
        raise ValueError("aggregate project_root does not match invocation")
    if agg.get("evidence_dir") != str(canonical_evidence):
        raise ValueError("aggregate evidence_dir does not match invocation")
    return canonical_evidence


def init_aggregated(
    run_id: str,
    project_root: Path,
    evidence: Path,
    plan: dict,
    classification_identity: dict,
) -> dict:
    return {
        "run_id": run_id,
        "started_at": iso_now(),
        "ended_at": None,
        "status": "in-progress",
        "project_root": str(project_root),
        "evidence_dir": str(evidence),
        "plan": plan,
        "classification_identity": classification_identity,
        "initial_tree_sha256": tree_fingerprint(project_root),
        "confirmation_sweep": {
            "required": False,
            "generation": 0,
            "status": "not-required",
            "required_gates": [],
            "gate_receipts": {},
            "problems": [],
        },
        "gates": {},
    }


def init_gate_state() -> dict:
    return {
        "attempts": [],
        "signatures_seen": [],
        "final_status": None,
        "fix_history": [],
    }


def record_attempt(agg: dict, gate: str, result: dict) -> int:
    """Append the new attempt; return its attempt_n."""
    g = agg["gates"].setdefault(gate, init_gate_state())
    attempt_n = len(g["attempts"]) + 1
    g["attempts"].append({"attempt_n": attempt_n, "result": result})
    attempt_signatures: set[str] = set()
    for f in result.get("failures") or []:
        sig = f.get("signature")
        if sig and sig not in attempt_signatures:
            g["signatures_seen"].append(sig)
            attempt_signatures.add(sig)
    return attempt_n


def signature_counts(agg: dict, gate: str) -> dict[str, int]:
    """Count a signature at most once per distinct gate attempt."""
    counts: dict[str, int] = {}
    for attempt in agg["gates"].get(gate, {}).get("attempts", []):
        result = attempt.get("result") or {}
        attempt_signatures = {
            failure.get("signature")
            for failure in result.get("failures") or []
            if failure.get("signature")
        }
        for sig in attempt_signatures:
            counts[sig] = counts.get(sig, 0) + 1
    return counts


def breaker_signatures(agg: dict, gate: str, result: dict) -> list[str]:
    """Return current failure signatures that have struck in 3+ attempts."""
    current = {
        failure.get("signature")
        for failure in result.get("failures") or []
        if failure.get("signature")
    }
    counts = signature_counts(agg, gate)
    return sorted(
        sig for sig in current
        if counts.get(sig, 0) >= CIRCUIT_BREAKER_STRIKES
    )


def latest_attempt_result(agg: dict, gate: str) -> dict | None:
    attempts = agg["gates"].get(gate, {}).get("attempts") or []
    return attempts[-1]["result"] if attempts else None


def pending_failed_gates(agg: dict) -> list[str]:
    """Return gates eligible for the documented fixer-report retry path."""
    candidates: list[str] = []
    for gate, state in (agg.get("gates") or {}).items():
        attempts = state.get("attempts") or []
        latest = (attempts[-1].get("result") if attempts else {}) or {}
        if latest.get("status") == "fail" and state.get("final_status") is None:
            candidates.append(gate)
    return candidates


def requested_gate_order(agg: dict) -> list[str]:
    """Return the persisted requested order, with legacy-only fallback."""
    if "requested_gates" not in agg:
        return list(ALL_GATES)
    requested = agg.get("requested_gates")
    if not isinstance(requested, list) or not requested:
        raise ValueError("persisted requested_gates must be a non-empty list")
    if any(not isinstance(gate, str) or gate not in ALL_GATES for gate in requested):
        raise ValueError("persisted requested_gates contains an unknown gate")
    if len(set(requested)) != len(requested):
        raise ValueError("persisted requested_gates contains duplicates")
    return list(requested)


def finalize_gate(agg: dict, gate: str, final_status: str | None) -> None:
    agg["gates"].setdefault(gate, init_gate_state())["final_status"] = final_status


def maybe_terminate_for_circuit_breaker(
    agg: dict,
    evidence: Path,
    project_root: Path,
    gate: str,
    result: dict,
    *,
    no_tag: bool,
) -> int | None:
    """Terminalize when a current failure has reached the strike limit."""
    signatures = breaker_signatures(agg, gate, result)
    if not signatures:
        return None
    finalize_gate(agg, gate, "circuit-broken")
    agg["gates"][gate]["circuit_broken_signatures"] = signatures
    print(
        f"  → CIRCUIT BROKEN on {gate} — signature(s) hit "
        f"{CIRCUIT_BREAKER_STRIKES} strikes: {signatures}"
    )
    return finalize_run(
        agg,
        evidence,
        project_root,
        no_fix=False,
        no_tag=no_tag,
    )


def _publish_aggregated(agg: dict, evidence: Path) -> None:
    evidence = Path(evidence)
    missing = [
        key for key in ("run_id", "project_root", "evidence_dir")
        if key not in agg
    ]
    if missing:
        raise ValueError(
            "aggregate report is missing required binding field(s): "
            + ", ".join(missing)
        )
    project_root = Path(str(agg["project_root"]))
    evidence = validate_aggregate_binding(agg, evidence, project_root)
    with open_evidence_dir(
        project_root, str(agg["run_id"]), create=False
    ) as evidence_handle:
        if evidence_handle.path != evidence:
            raise ValueError("aggregate evidence directory identity is not canonical")
        raw = json.dumps(agg, indent=2, default=str).encode("utf-8")
        evidence_handle.atomic_replace_bytes(
            "report.json",
            raw,
            label="aggregate report",
            pre_publish=lambda: validate_aggregate_binding(
                agg, evidence, project_root
            ),
        )


def write_aggregated(agg: dict, evidence: Path) -> None:
    _publish_aggregated(agg, evidence)


def write_summary(evidence: Path) -> None:
    evidence = Path(evidence)
    if (
        evidence.is_absolute()
        and evidence.parent.name == "_evidence"
        and evidence.parent.parent.name == "tests"
    ):
        evidence = revalidate_evidence_dir(evidence)
    _require_regular_or_missing(evidence / "summary.md", "aggregate summary")
    summary_script = HERE / "write_summary.py"
    code, _, err = run_subprocess(
        [sys.executable, str(summary_script), "--evidence-dir", str(evidence)],
        timeout=60,
    )
    if code != 0:
        print(f"  warn: write_summary failed (exit {code}): {err}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Tag movement
# ---------------------------------------------------------------------------

def maybe_move_tag(project_root: Path, target_commit: str | None) -> str | None:
    """Advance test/last-green to the commit THIS run actually verified, not to
    the current HEAD. In a shared checkout another tab may have committed after
    this run classified; tagging HEAD would mark that untested commit green (the
    last-green leapfrog). We only tag the verified commit, and only if it's still
    an ancestor of HEAD."""
    if not target_commit:
        return "no verified commit to tag (uncommitted tree / no git) — tag not moved"
    code, out, _ = run_subprocess(["git", "rev-parse", "--show-toplevel"], cwd=project_root, timeout=10)
    if code != 0:
        return "not in a git repo — skipped tag move"
    repo_root = Path(out.strip())
    anc, _, _ = run_subprocess(["git", "merge-base", "--is-ancestor", target_commit, "HEAD"],
                               cwd=repo_root, timeout=10)
    if anc != 0:
        return (f"verified commit {target_commit[:8]} is not an ancestor of HEAD — HEAD moved "
                f"underneath the run; tag NOT advanced (re-run /test to verify current HEAD)")
    code, _, err = run_subprocess(["git", "tag", "-f", "test/last-green", target_commit],
                                  cwd=repo_root, timeout=10)
    if code != 0:
        return f"git tag failed: {err.strip()}"
    return f"test/last-green -> {target_commit[:8]} (the verified commit)"


def write_attestation(
    agg: dict,
    evidence: Path,
    contract: dict | None = None,
) -> None:
    """Proof of what the run's declared level actually executed. 'I ran heavy' is
    now falsifiable: a required stage with no receipt, or a seal mismatch, reads
    red here."""
    contract = contract if contract is not None else _load_contract(evidence)
    if not contract:
        return
    stages: dict[str, dict] = {}
    for s in contract.get("required_stages", []):
        name = s["stage"]
        g = agg["gates"].get(name, {})
        attempts = g.get("attempts") or []
        latest = attempts[-1]["result"] if attempts else {}
        stages[name] = {
            "required": True,
            "enforced_now": s.get("enforced_now", False),
            "planned_phase": s.get("planned_phase"),
            "final_status": g.get("final_status"),
            "receipt": latest.get("extra") if s.get("enforced_now") else "not-enforced-this-phase",
        }
    attestation = {
        "level": contract["level"],
        "seal": contract["seal"],
        "head_commit": contract.get("head_commit"),
        "budget": contract.get("budget"),
        "generated_at": iso_now(),
        "stages": stages,
    }
    if all(key in agg for key in ("run_id", "project_root", "evidence_dir")):
        evidence = validate_aggregate_binding(
            agg, evidence, Path(str(agg["project_root"]))
        )
    _atomic_write_json(
        evidence / "level-attestation.json",
        attestation,
        label="level attestation",
        pre_publish=(
            lambda: validate_aggregate_binding(
                agg, evidence, Path(str(agg["project_root"]))
            )
            if all(
                key in agg for key in ("run_id", "project_root", "evidence_dir")
            )
            else None
        ),
    )


# ---------------------------------------------------------------------------
# Fix request
# ---------------------------------------------------------------------------

def write_fix_request(
    agg: dict,
    *,
    gate: str,
    project_root: Path,
    evidence: Path,
    attempt_n: int,
    failures: list[dict],
) -> Path:
    if all(key in agg for key in ("run_id", "project_root", "evidence_dir")):
        evidence = validate_aggregate_binding(agg, evidence, project_root)
    plan = agg["plan"]
    # Derive history from completed attempts before the current one. A single
    # attempt contributes each normalized signature once, even if several
    # parametrized failures collapse to it.
    prev_sigs: list[str] = []
    attempts = agg["gates"].get(gate, {}).get("attempts", [])
    for attempt in attempts[:-1]:
        seen_in_attempt: set[str] = set()
        for prior_failure in (attempt.get("result") or {}).get("failures") or []:
            sig = prior_failure.get("signature")
            if sig and sig not in seen_in_attempt:
                prev_sigs.append(sig)
                seen_in_attempt.add(sig)
    req = build_fix_request(
        gate=gate,
        run_id=agg["run_id"],
        project_root=project_root,
        evidence_dir=evidence,
        attempt_n=attempt_n,
        failures=failures,
        change_class=plan.get("change_class", "unknown"),
        files_changed=plan.get("files", []),
        fix_prompt_template=f"references/fix-prompts.md#{gate}",
        previous_attempt_signatures=prev_sigs,
    )
    gate_dir = evidence / gate
    gate_info = _lstat_or_none(gate_dir)
    if gate_info is None:
        os.mkdir(gate_dir, 0o700)
        gate_info = _lstat_or_none(gate_dir)
    if gate_info is None or not stat.S_ISDIR(gate_info.st_mode):
        raise ValueError(f"gate evidence directory is unsafe: {gate_dir}")
    path = gate_dir / "fix-request.json"
    _atomic_write_json(
        path,
        req,
        label="fix request",
        pre_publish=(
            lambda: validate_aggregate_binding(agg, evidence, project_root)
            if all(
                key in agg for key in ("run_id", "project_root", "evidence_dir")
            )
            else None
        ),
    )
    return path


def terminate_for_independent_reauthoring(
    agg: dict,
    evidence: Path,
    gate: str,
) -> int:
    """A mutation survivor requires new tests, so the current seal is terminal."""
    finalize_gate(agg, gate, "fail")
    agg["ended_at"] = iso_now()
    agg["status"] = "failed-requires-independent-reauthoring"
    agg["restart_required"] = {
        "gate": gate,
        "reason": (
            "mutation failures require a fresh Phase-A Test-Smith, independent "
            "review, and authored-byte seal; no production fixer was authorized"
        ),
    }
    write_aggregated(agg, evidence)
    write_summary(evidence)
    print(
        "  → exit 1: mutation failure requires terminal cleanup and a fresh "
        "Phase-A independent test-authoring/review/seal cycle."
    )
    return EXIT_FAIL


# ---------------------------------------------------------------------------
# Pretty output
# ---------------------------------------------------------------------------

def print_attempt_line(gate: str, attempt_n: int, result: dict) -> None:
    status = result.get("status", "error")
    dur = result.get("duration_s", 0) or 0
    sumr = result.get("summary", "")
    marker = short_status(status)
    print(f"        attempt {attempt_n} → {marker}  ({dur:.1f}s)  {sumr}")


# ---------------------------------------------------------------------------
# Mode A: full pass (Phase 1 default or Phase 2 default)
# ---------------------------------------------------------------------------

def mode_full_pass(args: argparse.Namespace) -> int:
    requested = [g.strip() for g in args.gates.split(",") if g.strip()]
    invalid = [g for g in requested if g not in ALL_GATES]
    if invalid:
        print(f"unknown gates: {invalid}. valid: {ALL_GATES}", file=sys.stderr)
        return 2
    if not requested:
        print("--gates must request at least one gate", file=sys.stderr)
        return 2
    if len(set(requested)) != len(requested):
        print("--gates must not contain duplicates", file=sys.stderr)
        return 2

    rid = gen_run_id() if args.run_id is None else args.run_id
    try:
        rid = validate_run_id(rid)
    except ValueError as exc:
        print(f"invalid run-id: {exc}", file=sys.stderr)
        return 2
    plan_path: Path | None = None
    if getattr(args, "plan", None) is not None:
        try:
            supplied_plan = Path(args.plan)
            if supplied_plan.is_symlink():
                raise ValueError("driving plan must not be a symlink")
            plan_path = supplied_plan.resolve(strict=True)
            if not plan_path.is_file():
                raise ValueError("driving plan is not a regular file")
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"invalid --plan: {exc}", file=sys.stderr)
            return 2
    try:
        project_root = Path(args.project_root).resolve(strict=True)
        evidence = make_evidence_dir(project_root, rid)
        claim_controller_evidence(project_root, rid, evidence)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"unsafe evidence path or reused run-id: {exc}", file=sys.stderr)
        return 2

    mode_label = "phase-1 (no-fix)" if args.no_fix else "ralph loop"
    print(f"/test starting...  mode={mode_label}  run_id={rid}")
    print(f"  project_root: {project_root}")
    print(f"  evidence:     {evidence}")
    print()

    # Classify
    classify = HERE / "classify_diff.py"
    try:
        with open_evidence_dir(
            project_root, rid, create=False
        ) as evidence_handle:
            code, _, err = run_bound_classifier(
                evidence_handle,
                classify,
                project_root,
                base=args.base,
                plan=plan_path,
                # the repo-wide risk scan outgrows 60s when many tabs leave work uncommitted
                timeout=int(os.environ.get("TEST_CLASSIFY_TIMEOUT", "60")),
                subprocess_runner=run_subprocess,
            )
    except Exception as exc:
        print(f"classify_diff failed safely: {exc}", file=sys.stderr)
        return EXIT_FAIL
    if code != 0:
        print(f"classify_diff failed (exit {code}):\n{err}", file=sys.stderr)
        return 1
    try:
        plan = read_json(evidence / "plan.json")
        contract, classification_identity = capture_classification_identity(
            evidence, plan
        )
    except Exception as exc:
        print(f"classification contract invalid: {exc}", file=sys.stderr)
        return EXIT_FAIL
    enforced = set(level.enforced_gate_names(contract))
    print(f"  level: {contract['level']}  ({contract.get('floor_reason', '')})")
    print(f"  enforced gates: {sorted(enforced) or '(none)'}")
    print(f"  change_class: {plan['change_class']}  files: {len(plan['files'])}")
    print()

    agg = init_aggregated(
        rid,
        project_root,
        evidence,
        plan,
        classification_identity,
    )
    agg["requested_gates"] = requested
    write_aggregated(agg, evidence)

    total_gates = len(requested)
    for i, gate in enumerate(requested, 1):
        try:
            contract = validate_bound_classification(agg, evidence, project_root)
        except Exception as exc:
            return terminalize_classification_error(agg, evidence, str(exc))
        enforced = set(level.enforced_gate_names(contract))
        label = GATE_LABELS.get(gate, gate)
        print(f"[{i}/{total_gates}] {label}")
        try:
            child_result = run_gate(
                gate,
                project_root,
                evidence,
                contract,
                agg.get("classification_identity"),
            )
        except PostGateClassificationError as exc:
            return terminalize_classification_error(agg, evidence, str(exc))
        # A gate child can write anywhere in the checkout.  Revalidate the
        # frozen classifier bytes before interpreting, recording, or handing
        # off even a failure/reauthor/human-review result.
        try:
            contract = validate_bound_classification(agg, evidence, project_root)
        except Exception as exc:
            return terminalize_classification_error(agg, evidence, str(exc))
        enforced = set(level.enforced_gate_names(contract))
        result = enforce(gate, child_result, enforced)
        attempt_n = record_attempt(agg, gate, result)
        print_attempt_line(gate, attempt_n, result)
        status = result.get("status", "error")

        if status in ("pass", "skip"):
            finalize_gate(agg, gate, status)
            continue

        # status == "fail" or "error" or "awaiting-human"
        if status == "error":
            finalize_gate(agg, gate, status)
            if not args.no_fix:
                # A gate infrastructure/error receipt is terminal in Ralph
                # mode. Continuing could encounter an ordinary failure and
                # incorrectly turn this run into an actionable exit-3 fixer.
                return finalize_run(
                    agg, evidence, project_root,
                    no_fix=False, no_tag=args.no_tag,
                )
            # --no-fix/CI mode continues only to provide a complete diagnostic
            # picture; the final run status remains failed.
            continue

        if args.no_fix:
            finalize_gate(agg, gate, status)
            continue

        if status == "awaiting-human":
            # The visual gate already wrote human-review.json. Pause the run.
            finalize_gate(agg, gate, "awaiting-human")
            agg["ended_at"] = iso_now()
            agg["status"] = "awaiting-human"
            write_aggregated(agg, evidence)
            write_summary(evidence)
            hr_path = evidence / gate / "human-review.json"
            print()
            print(f"  human-review: {hr_path}")
            print(f"  summary:      {evidence / 'summary.md'}")
            print("  → exit 4 (human review needed). Show the user the diff, then use "
                  "the complete guarded accept/reject block in PLAN.md; human-review.json "
                  "also records resolved commands.")
            return EXIT_HUMAN_REVIEW

        # status == "fail" in Ralph mode: write fix-request and exit 3.
        if FIX_MODE.get(gate) == FIX_MODE_REAUTHOR:
            return terminate_for_independent_reauthoring(agg, evidence, gate)
        failures = result.get("failures") or []
        request_path = write_fix_request(
            agg,
            gate=gate,
            project_root=project_root,
            evidence=evidence,
            attempt_n=attempt_n,
            failures=failures,
        )
        agg["ended_at"] = iso_now()
        agg["status"] = "in-progress"
        write_aggregated(agg, evidence)
        write_summary(evidence)
        print()
        print(f"  fix-request: {request_path}")
        print(f"  summary:     {evidence / 'summary.md'}")
        print(f"  → exit 3 (fix needed). Orchestrator: spawn fix sub-agent, then "
              f"re-invoke with --gate {gate} --run-id {rid}.")
        return EXIT_FIX_NEEDED

    # All gates finished without writing a fix-request.
    return finalize_run(agg, evidence, project_root, no_fix=args.no_fix, no_tag=args.no_tag)


# ---------------------------------------------------------------------------
# Visual gate human-review resolution
# ---------------------------------------------------------------------------

class _DeferredTemporaryDirectory:
    """Explicitly managed transaction storage with no GC-time deletion."""

    def __init__(self, *, prefix: str, dir: Path | None = None) -> None:
        self.name = str(
            Path(tempfile.mkdtemp(prefix=prefix, dir=dir)).resolve(strict=True)
        )
        os.chmod(self.name, 0o700)
        self.preserved = False

    def __enter__(self) -> str:
        return self.name

    def __exit__(self, *_exc: object) -> bool:
        return False

    def preserve(self) -> None:
        self.preserved = True

    def cleanup(self) -> None:
        if not self.preserved:
            shutil.rmtree(self.name)


def _open_absolute_directory_fd(path: Path) -> int:
    """Open an existing absolute directory component-by-component, no-follow."""
    path = Path(path)
    if not path.is_absolute():
        raise ValueError(f"directory path must be absolute: {path}")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(os.sep, flags)
    try:
        for component in path.parts[1:]:
            next_descriptor = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


def _open_visual_destination_parent(
    project_root: Path,
    destination: Path,
    *,
    create: bool,
) -> int:
    """Open a baseline parent beneath the project through held no-follow fds."""
    project = Path(project_root).resolve(strict=True)
    destination = Path(destination)
    try:
        relative_parent = destination.parent.relative_to(project)
    except ValueError as exc:
        raise ValueError("visual baseline parent escapes project root") from exc
    descriptor = _open_absolute_directory_fd(project)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        for component in relative_parent.parts:
            if create:
                try:
                    os.mkdir(component, 0o755, dir_fd=descriptor)
                except FileExistsError:
                    pass
            next_descriptor = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


def _read_visual_destination(
    parent_fd: int,
    leaf_name: str,
) -> tuple[dict, bytes | None]:
    """Return stable regular-file identity/bytes, or an explicit missing state."""
    try:
        entry = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return {"exists": False, "sha256": None}, None
    if not stat.S_ISREG(entry.st_mode):
        raise ValueError(f"visual baseline is not a regular file: {leaf_name}")
    descriptor = os.open(
        leaf_name,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
        dir_fd=parent_fd,
    )
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError(f"visual baseline is not a regular file: {leaf_name}")
        if (opened.st_dev, opened.st_ino) != (entry.st_dev, entry.st_ino):
            raise ValueError(f"visual baseline identity changed while opening: {leaf_name}")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
        current = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError(f"visual baseline identity changed while reading: {leaf_name}")
        return {
            "exists": True,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "device": opened.st_dev,
            "inode": opened.st_ino,
            "size": opened.st_size,
        }, raw
    finally:
        os.close(descriptor)


def _visual_destination_snapshot(
    project_root: Path,
    destination: Path,
    *,
    create_parent: bool,
) -> dict:
    parent_fd = _open_visual_destination_parent(
        project_root, destination, create=create_parent
    )
    try:
        state, _ = _read_visual_destination(parent_fd, destination.name)
        return state
    finally:
        os.close(parent_fd)


def _backup_visual_destination(
    project_root: Path,
    destination: Path,
    expected_state: dict,
    backup: Path,
) -> None:
    parent_fd = _open_visual_destination_parent(
        project_root, destination, create=False
    )
    try:
        observed, raw = _read_visual_destination(parent_fd, destination.name)
    finally:
        os.close(parent_fd)
    if observed != expected_state or raw is None:
        raise ValueError(f"live visual baseline changed before backup: {destination}")
    descriptor = os.open(
        backup,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        offset = 0
        while offset < len(raw):
            offset += os.write(descriptor, raw[offset:])
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _preflight_visual_transaction_entry(
    project_root: Path,
    staged_path: Path,
    destination: Path,
    expected_staged_sha256: str,
) -> tuple[dict, dict]:
    """Bind a swap file and destination parent on one filesystem."""
    staged_fd = _open_absolute_directory_fd(staged_path.parent)
    destination_fd = _open_visual_destination_parent(
        project_root, destination, create=False
    )
    try:
        staged_state, _ = _read_visual_destination(
            staged_fd, staged_path.name
        )
        if (
            not staged_state.get("exists")
            or staged_state.get("sha256") != expected_staged_sha256
        ):
            raise ValueError("visual transaction staged bytes changed")
        staged_parent = os.fstat(staged_fd)
        destination_parent = os.fstat(destination_fd)
        if staged_parent.st_dev != destination_parent.st_dev:
            raise ValueError(
                "visual transaction staging and destination are on different filesystems"
            )
        return staged_state, {
            "device": destination_parent.st_dev,
            "inode": destination_parent.st_ino,
        }
    finally:
        os.close(destination_fd)
        os.close(staged_fd)


def _atomic_visual_rename(
    source_parent_fd: int,
    source_name: str,
    destination_parent_fd: int,
    destination_name: str,
    *,
    exchange: bool,
) -> None:
    """Rename without a lost-update window, or fail if unsupported.

    An exchange preserves both names at the linearization point.  A
    no-replace move installs a file only while the destination is absent.
    There is intentionally no fallback to POSIX ``rename(2)`` because it
    would silently overwrite a writer that won the final instruction race.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    source = os.fsencode(source_name)
    destination = os.fsencode(destination_name)
    if sys.platform == "darwin":
        function = getattr(libc, "renameatx_np", None)
        flag = 0x00000002 if exchange else 0x00000004
    elif sys.platform.startswith("linux"):
        function = getattr(libc, "renameat2", None)
        flag = 0x00000002 if exchange else 0x00000001
    else:
        function = None
        flag = 0
    if function is None:
        raise RuntimeError(
            "atomic visual rename primitive is unavailable on this platform"
        )
    function.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    function.restype = ctypes.c_int
    ctypes.set_errno(0)
    if function(
        source_parent_fd,
        source,
        destination_parent_fd,
        destination,
        flag,
    ) == 0:
        return
    error = ctypes.get_errno()
    unsupported = {
        errno.ENOSYS,
        errno.EINVAL,
        getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
        errno.EOPNOTSUPP,
    }
    if error in unsupported:
        raise RuntimeError(
            "atomic visual rename primitive is unsupported by this filesystem"
        )
    raise OSError(
        error,
        os.strerror(error),
        f"{source_name} -> {destination_name}",
    )


def _atomic_visual_exchange(
    source_parent_fd: int,
    source_name: str,
    destination_parent_fd: int,
    destination_name: str,
) -> None:
    _atomic_visual_rename(
        source_parent_fd,
        source_name,
        destination_parent_fd,
        destination_name,
        exchange=True,
    )


def _atomic_visual_move_no_replace(
    source_parent_fd: int,
    source_name: str,
    destination_parent_fd: int,
    destination_name: str,
) -> None:
    _atomic_visual_rename(
        source_parent_fd,
        source_name,
        destination_parent_fd,
        destination_name,
        exchange=False,
    )


def _replace_visual_destination(
    project_root: Path,
    staged_path: Path,
    destination: Path,
    expected_state: dict,
    expected_replacement_sha256: str,
    journal: dict,
) -> dict:
    """Atomically publish without discarding a last-instruction writer."""
    destination_fd = _open_visual_destination_parent(
        project_root, destination, create=False
    )
    staged_fd = _open_absolute_directory_fd(staged_path.parent)
    try:
        staged_info = os.stat(
            staged_path.name, dir_fd=staged_fd, follow_symlinks=False
        )
        if not stat.S_ISREG(staged_info.st_mode):
            raise ValueError(f"staged visual baseline is not regular: {staged_path}")
        journal["expected_promoted_identity"] = {
            "device": staged_info.st_dev,
            "inode": staged_info.st_ino,
        }
        staged_state = {
            "exists": True,
            "sha256": expected_replacement_sha256,
            "device": staged_info.st_dev,
            "inode": staged_info.st_ino,
            "size": staged_info.st_size,
        }
        prior_staged_state = journal.get("staged_state")
        if prior_staged_state is not None and prior_staged_state != staged_state:
            raise ValueError(f"staged visual baseline identity changed: {staged_path}")
        destination_parent = os.fstat(destination_fd)
        expected_parent = journal.get("destination_parent_state")
        observed_parent = {
            "device": destination_parent.st_dev,
            "inode": destination_parent.st_ino,
        }
        if expected_parent is not None and expected_parent != observed_parent:
            raise ValueError(
                f"visual destination parent identity changed: {destination.parent}"
            )
        if os.fstat(staged_fd).st_dev != destination_parent.st_dev:
            raise ValueError(
                "visual transaction staging and destination are on different filesystems"
            )
        journal["staged_state"] = staged_state
        observed, _ = _read_visual_destination(
            destination_fd, destination.name
        )
        if observed != expected_state:
            raise ValueError(
                f"live visual baseline changed after review: {destination}"
            )
        journal["swap_slot"] = str(staged_path)
        if expected_state.get("exists"):
            journal["publication_mode"] = "exchange"
            journal["mutation_attempted"] = True
            _atomic_visual_exchange(
                staged_fd,
                staged_path.name,
                destination_fd,
                destination.name,
            )
        else:
            journal["publication_mode"] = "no-replace"
            journal["mutation_attempted"] = True
            _atomic_visual_move_no_replace(
                staged_fd,
                staged_path.name,
                destination_fd,
                destination.name,
            )
        # Journal at the first instruction after the mutation.  Any later
        # read/fsync/close exception must still route this destination through
        # rollback or durable unresolved-recovery evidence.
        journal["renamed"] = True
        if expected_state.get("exists"):
            displaced_state, _ = _read_visual_destination(
                staged_fd, staged_path.name
            )
            journal["displaced_state"] = displaced_state
            if displaced_state != expected_state:
                raise ValueError(
                    f"live visual baseline won the atomic publication race: "
                    f"{destination}"
                )
        promoted_state, _ = _read_visual_destination(
            destination_fd, destination.name
        )
        journal["promoted_state"] = promoted_state
        if (
            not promoted_state.get("exists")
            or promoted_state.get("sha256") != expected_replacement_sha256
            or (
                promoted_state.get("device"), promoted_state.get("inode")
            ) != (staged_info.st_dev, staged_info.st_ino)
        ):
            raise ValueError(
                f"promoted visual baseline bytes changed: {destination}"
            )
        os.fsync(destination_fd)
        return promoted_state
    finally:
        os.close(staged_fd)
        os.close(destination_fd)


def _read_absolute_regular_no_follow(path: Path, label: str) -> bytes:
    parent_fd = _open_absolute_directory_fd(Path(path).parent)
    try:
        descriptor = os.open(
            Path(path).name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_fd,
        )
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                raise ValueError(f"{label} is not a regular file")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            current = os.stat(
                Path(path).name, dir_fd=parent_fd, follow_symlinks=False
            )
            if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                raise ValueError(f"{label} identity changed while reading")
            return b"".join(chunks)
        finally:
            os.close(descriptor)
    finally:
        os.close(parent_fd)


def _rollback_visual_destination(
    project_root: Path,
    entry: dict,
    backup: Path | None,
) -> None:
    """Atomically restore one baseline while preserving every raced writer."""
    destination = Path(entry["destination"])
    original_state = entry["original_state"]
    if not entry.get("mutation_attempted") and not entry.get("renamed"):
        observed = _visual_destination_snapshot(
            project_root, destination, create_parent=False
        )
        if observed == original_state:
            return
        raise ValueError(
            "destination changed before the controller attempted publication"
        )
    promoted_hash = entry["promoted_sha256"]
    swap_value = entry.get("swap_slot")
    if not isinstance(swap_value, str) or not Path(swap_value).is_absolute():
        raise ValueError("visual rollback has no absolute transaction swap slot")
    swap_path = Path(swap_value)
    publication_mode = entry.get("publication_mode")
    if publication_mode not in {"exchange", "no-replace"}:
        raise ValueError("visual rollback has no safe publication mode")
    destination_fd = _open_visual_destination_parent(
        project_root, destination, create=False
    )
    swap_fd = _open_absolute_directory_fd(swap_path.parent)
    try:
        observed, _ = _read_visual_destination(
            destination_fd, destination.name
        )
        swap_before, _ = _read_visual_destination(swap_fd, swap_path.name)
        staged_state = entry.get("staged_state")
        if not isinstance(staged_state, dict):
            raise ValueError("visual rollback has no staged identity")

        # If the atomic syscall succeeded but its wrapper raised before the
        # first post-call Python instruction, infer that mutation from both
        # names.  Anything else is ambiguous and must retain both names.
        if not entry.get("renamed"):
            not_mutated = observed == original_state and swap_before == staged_state
            if publication_mode == "exchange":
                mutated = observed == staged_state and swap_before.get("exists")
            else:
                mutated = observed == staged_state and not swap_before.get("exists")
            if not_mutated:
                return
            if not mutated:
                raise ValueError(
                    "visual publication outcome is ambiguous; both names retained"
                )
            entry["renamed"] = True
            if publication_mode == "exchange":
                entry["displaced_state"] = swap_before

        rollback_target = (
            entry.get("displaced_state") or original_state
            if publication_mode == "exchange"
            else {"exists": False, "sha256": None}
        )
        # An already-restored state is complete only when the swap slot still
        # holds the promoted inode.  Checking the destination alone could
        # conceal a raced writer that the exchange preserved in the slot.
        if observed == rollback_target and swap_before == staged_state:
            return
        expected_promoted = entry.get("promoted_state")
        if expected_promoted is not None:
            if observed != expected_promoted:
                raise ValueError("live destination drifted after promotion")
        elif (
            not observed.get("exists")
            or observed.get("sha256") != promoted_hash
            or (
                observed.get("device"), observed.get("inode")
            ) != (
                (entry.get("expected_promoted_identity") or {}).get("device"),
                (entry.get("expected_promoted_identity") or {}).get("inode"),
            )
        ):
            raise ValueError("live destination is not the promoted bytes")

        if publication_mode == "exchange":
            if swap_before != rollback_target:
                raise ValueError("visual rollback swap slot drifted")
            entry["rollback_attempted"] = True
            entry["rollback_expected_destination_state"] = rollback_target
            entry["rollback_expected_swap_state"] = observed
            _atomic_visual_exchange(
                destination_fd,
                destination.name,
                swap_fd,
                swap_path.name,
            )
            entry["rollback_moved"] = True
            restored, _ = _read_visual_destination(
                destination_fd, destination.name
            )
            preserved, _ = _read_visual_destination(
                swap_fd, swap_path.name
            )
            if restored != rollback_target or preserved != observed:
                entry["rollback_verification_failed"] = True
                entry["rollback_reversal_attempted"] = True
                try:
                    # Exchange is its own preservation-safe inverse.  Put a
                    # writer that won immediately before rollback back at the
                    # live destination when possible, while retaining both
                    # names if any further race occurs.
                    _atomic_visual_exchange(
                        destination_fd,
                        destination.name,
                        swap_fd,
                        swap_path.name,
                    )
                except Exception as reverse_exc:
                    entry["rollback_reversal_error"] = str(reverse_exc)
                raise ValueError(
                    "visual rollback exchange raced; both versions retained"
                )
        else:
            if swap_before.get("exists"):
                raise ValueError("visual rollback no-replace slot is occupied")
            entry["rollback_attempted"] = True
            entry["rollback_expected_destination_state"] = rollback_target
            entry["rollback_expected_swap_state"] = observed
            _atomic_visual_move_no_replace(
                destination_fd,
                destination.name,
                swap_fd,
                swap_path.name,
            )
            entry["rollback_moved"] = True
            restored, _ = _read_visual_destination(
                destination_fd, destination.name
            )
            preserved, _ = _read_visual_destination(
                swap_fd, swap_path.name
            )
            if restored.get("exists") or preserved != observed:
                entry["rollback_verification_failed"] = True
                entry["rollback_reversal_attempted"] = True
                try:
                    _atomic_visual_move_no_replace(
                        swap_fd,
                        swap_path.name,
                        destination_fd,
                        destination.name,
                    )
                except Exception as reverse_exc:
                    entry["rollback_reversal_error"] = str(reverse_exc)
                raise ValueError(
                    "visual rollback removal raced; displaced bytes retained"
                )
        os.fsync(destination_fd)
        if swap_fd != destination_fd:
            os.fsync(swap_fd)
    finally:
        os.close(swap_fd)
        os.close(destination_fd)


def _rollback_visual_destinations(
    project_root: Path,
    committed: list[dict],
    backups: dict[Path, Path],
    rolled_back: list[str],
    problems: list[str],
) -> None:
    unresolved: list[dict] = []
    for entry in reversed(committed):
        destination = Path(entry["destination"])
        try:
            backup = backups.get(destination)
            _rollback_visual_destination(project_root, entry, backup)
            if entry.get("renamed"):
                rolled_back.append(str(destination))
        except Exception as exc:
            # A fault can be raised after the restoration itself succeeded.
            # Verify both names before declaring it resolved.  Destination
            # bytes alone are insufficient: an exchange race can put the
            # reviewed original back while preserving a competing writer in
            # the transaction slot.
            try:
                observed = _visual_destination_snapshot(
                    project_root, destination, create_parent=False
                )
                expected_destination = entry.get(
                    "rollback_expected_destination_state"
                )
                expected_swap = entry.get("rollback_expected_swap_state")
                swap_value = entry.get("swap_slot")
                if (
                    not isinstance(expected_destination, dict)
                    or not isinstance(expected_swap, dict)
                    or not isinstance(swap_value, str)
                ):
                    restored = False
                else:
                    swap_path = Path(swap_value)
                    swap_fd = _open_absolute_directory_fd(swap_path.parent)
                    try:
                        current_swap, _ = _read_visual_destination(
                            swap_fd, swap_path.name
                        )
                    finally:
                        os.close(swap_fd)
                    restored = (
                        observed == expected_destination
                        and current_swap == expected_swap
                        and not entry.get("rollback_verification_failed")
                    )
            except Exception:
                restored = False
            if restored:
                if entry.get("renamed"):
                    rolled_back.append(str(destination))
            else:
                problems.append(f"rollback failed for {destination}: {exc}")
                unresolved.append(entry)
    committed[:] = list(reversed(unresolved))


def _preserve_visual_rollback_recovery(
    project_root: Path,
    staging_owner: _DeferredTemporaryDirectory | None,
    committed: list[dict],
    backups: dict[Path, Path],
    resolution: dict,
) -> None:
    """Retain every unresolved original and describe its recovery material."""
    if not committed:
        return
    if staging_owner is None:
        raise RuntimeError("unresolved visual rollback has no transaction storage")
    staging_owner.preserve()
    entries: list[dict] = []
    for entry in committed:
        destination = Path(entry["destination"])
        backup = backups.get(destination)
        swap_value = entry.get("swap_slot")
        swap_path = Path(swap_value) if isinstance(swap_value, str) else None
        backup_hash: str | None = None
        backup_problem: str | None = None
        backup_state: dict | None = None
        swap_hash: str | None = None
        swap_problem: str | None = None
        swap_state: dict | None = None
        destination_state: dict | None = None
        destination_problem: str | None = None
        try:
            destination_state = _visual_destination_snapshot(
                project_root, destination, create_parent=False
            )
        except Exception as exc:
            destination_problem = str(exc)
        if backup is not None:
            try:
                backup_raw = _read_absolute_regular_no_follow(
                    backup, "visual rollback backup"
                )
                backup_hash = hashlib.sha256(backup_raw).hexdigest()
                backup_state = {
                    "exists": True,
                    "sha256": backup_hash,
                    "size": len(backup_raw),
                }
            except Exception as exc:
                backup_problem = str(exc)
        if swap_path is not None:
            try:
                swap_fd = _open_absolute_directory_fd(swap_path.parent)
                try:
                    swap_state, _ = _read_visual_destination(
                        swap_fd, swap_path.name
                    )
                finally:
                    os.close(swap_fd)
                swap_hash = swap_state.get("sha256")
                if not swap_state.get("exists"):
                    swap_problem = "swap slot is missing"
            except Exception as exc:
                swap_problem = str(exc)
        entries.append({
            "destination": str(destination),
            "destination_state": destination_state,
            "destination_problem": destination_problem,
            "promoted_sha256": entry.get("promoted_sha256"),
            "promoted_state": entry.get("promoted_state"),
            "displaced_state": entry.get("displaced_state"),
            "publication_mode": entry.get("publication_mode"),
            "rollback_moved": entry.get("rollback_moved", False),
            "swap_path": str(swap_path) if swap_path is not None else None,
            "swap_state": swap_state,
            "swap_sha256": swap_hash,
            "swap_problem": swap_problem,
            "original_existed": backup is not None,
            "backup_path": str(backup) if backup is not None else None,
            "backup_state": backup_state,
            "backup_sha256": backup_hash,
            "backup_problem": backup_problem,
        })
    recovery = {
        "status": "unresolved",
        "transaction_dir": staging_owner.name,
        "destinations": entries,
    }
    resolution["unresolved_rollback_count"] = len(entries)
    resolution["unresolved_rollback_paths"] = [
        entry["destination"] for entry in entries
    ]
    resolution["rollback_recovery"] = recovery


def _terminalize_visual_resolution(
    agg: dict,
    evidence: Path,
    detail: str,
) -> int:
    """Persist a non-resumable visual-resolution failure and return exit 1."""
    gate_state = (agg.get("gates") or {}).get("visual") or {}
    attempts = gate_state.get("attempts") or []
    latest = (attempts[-1].get("result") if attempts else {}) or {}
    gate_state["final_status"] = "error"
    latest["status"] = "error"
    latest["human_review_resolution_status"] = "fail"
    latest.setdefault("extra", {})["human_review_required"] = False
    resolution = gate_state.get("human_review_resolution")
    if isinstance(resolution, dict):
        resolution["status"] = "fail"
        resolution.setdefault("problems", []).append(detail)
    agg["status"] = "fail"
    agg["ended_at"] = iso_now()
    agg["terminal_failure"] = {
        "gate": "visual",
        "reason": f"visual human-review resolution failed: {detail}",
    }
    if isinstance(resolution, dict) and resolution.get("rollback_recovery"):
        agg["terminal_failure"]["rollback_recovery"] = resolution[
            "rollback_recovery"
        ]
    try:
        write_aggregated(agg, evidence)
    except Exception as publish_exc:
        # A fault injected into the public writer must not leave the old
        # awaiting-human report resumable.  Retry through the lower-level
        # checked atomic publisher; unsafe evidence paths still fail closed.
        agg["terminal_failure"]["publication_error"] = str(publish_exc)
        try:
            _publish_aggregated(agg, evidence)
        except Exception as fallback_exc:
            print(
                "visual terminal state could not be published safely: "
                f"{fallback_exc}",
                file=sys.stderr,
            )
    try:
        write_summary(evidence)
    except Exception as summary_exc:
        print(f"visual terminal summary failed: {summary_exc}", file=sys.stderr)
    print(f"visual human-review resolution failed: {detail}", file=sys.stderr)
    return EXIT_FAIL


def _resolve_visual_human_review_impl(args: argparse.Namespace, agg: dict, evidence: Path, project_root: Path) -> int:
    """Handle --accept-baseline (promote actuals to baselines, gate=pass) and
    --fix-anyway (treat as regular failure, write fix-request, exit 3)."""
    gate_state = agg["gates"].get("visual", {})
    attempts = gate_state.get("attempts") or []
    if not attempts:
        print("visual gate has no attempts — nothing to resolve", file=sys.stderr)
        return 2
    latest = attempts[-1]["result"]
    latest_attempt_n = attempts[-1].get("attempt_n")
    receipt_path = evidence / "visual" / "human-review.json"
    try:
        human_review = read_json(receipt_path)
    except Exception as exc:
        print(f"visual human-review receipt is unreadable: {exc}", file=sys.stderr)
        return 2
    review_problems: list[str] = []
    if agg.get("status") != "awaiting-human":
        review_problems.append("aggregate run is not awaiting-human")
    if gate_state.get("final_status") != "awaiting-human":
        review_problems.append("visual gate is not awaiting-human")
    if latest.get("status") != "awaiting-human" or latest.get("canonical_status") != "fail":
        review_problems.append("latest visual attempt is not the canonical human-review transition")
    if (latest.get("extra") or {}).get("human_review_required") is not True:
        review_problems.append("latest visual attempt did not request human review")
    if not isinstance(latest_attempt_n, int) or latest_attempt_n <= 0:
        review_problems.append("latest visual attempt number is invalid")
    else:
        review_problems.extend(
            validate_visual_human_review_receipt(
                latest,
                human_review,
                evidence,
                project_root,
                latest_attempt_n,
            )
        )
    if review_problems:
        print(
            "visual human-review state is not approvable: "
            + "; ".join(review_problems),
            file=sys.stderr,
        )
        return 2
    diffs = (latest.get("extra") or {}).get("diffs") or []
    failures = latest.get("failures") or []

    if args.accept_baseline:
        # run_visual archives each screenshot triplet and records `actual_path`.
        # Fail closed before marking the gate pass: an empty diff set, a missing
        # actual, a duplicate destination, or any copy failure means the human
        # approval was not fully applied and the cascade must not continue.
        baselines_dir = project_root / "tests" / "visual" / "__snapshots__"
        planned: list[dict] = []
        promoted: list[str] = []
        promotion_receipts: list[dict[str, str]] = []
        skipped: list[dict[str, str]] = []
        problems: list[str] = []
        seen_destinations: set[Path] = set()
        staging_owner: _DeferredTemporaryDirectory | None = None
        backups: dict[Path, Path] = {}
        committed: list[dict] = []

        resolution_claim = {
            "version": 1,
            "run_id": evidence.name,
            "attempt_n": latest_attempt_n,
            "human_review_sha256": (latest.get("extra") or {}).get(
                "human_review_sha256"
            ),
            "claimed_at": iso_now(),
        }
        claim_relative = (
            f"visual/resolution-attempt-{latest_attempt_n}.claim.json"
        )
        try:
            with open_evidence_dir(
                project_root, evidence.name, create=False
            ) as evidence_handle:
                if evidence_handle.path != evidence:
                    raise ValueError("visual evidence directory is not canonical")
                evidence_handle.create_exclusive_bytes(
                    claim_relative,
                    json.dumps(resolution_claim, indent=2).encode("utf-8"),
                    label="visual resolution claim",
                    create_parents=True,
                )
        except ValueError as exc:
            print(f"visual resolution is already claimed or unsafe: {exc}", file=sys.stderr)
            return 2
        agg["status"] = "resolving-human"
        agg["visual_resolution_claim"] = resolution_claim
        try:
            # Crash-closed before the first baseline mutation.  A killed
            # resolver leaves either this non-resumable aggregate or the
            # exclusive claim above, so a second accept cannot replay it.
            write_aggregated(agg, evidence)
        except Exception as exc:
            return _terminalize_visual_resolution(
                agg, evidence, f"visual resolution claim publication failed: {exc}"
            )

        if not diffs:
            problems.append("visual approval contained no diffs to promote")
        for d in diffs:
            actual_value = d.get("actual_path")
            baseline_name = d.get("baseline_name") or "(unknown)"
            if not actual_value:
                skipped.append({
                    "baseline_name": baseline_name,
                    "actual_path": "",
                    "reason": "diff has no actual_path",
                })
                continue
            actual = Path(actual_value)
            if not actual.is_absolute() or actual.is_symlink() or not actual.is_file():
                skipped.append({
                    "baseline_name": baseline_name,
                    "actual_path": str(actual),
                    "reason": "actual_path is not an absolute regular file",
                })
                continue
            dst_name = d.get("baseline_name") or actual.name.replace("-actual", "")
            try:
                dst = visual_baseline_destination(project_root, dst_name)
            except ValueError as exc:
                skipped.append({
                    "baseline_name": str(dst_name),
                    "actual_path": str(actual),
                    "reason": str(exc),
                })
                continue
            if dst in seen_destinations:
                skipped.append({
                    "baseline_name": baseline_name,
                    "actual_path": str(actual),
                    "reason": f"duplicate promotion destination: {dst}",
                })
                continue
            reviewed_baseline_hash = d.get("baseline_sha256")
            if (
                reviewed_baseline_hash is not None
                and (
                    not isinstance(reviewed_baseline_hash, str)
                    or not _SHA256_RE.fullmatch(reviewed_baseline_hash)
                )
            ):
                skipped.append({
                    "baseline_name": baseline_name,
                    "actual_path": str(actual),
                    "reason": "reviewed baseline hash is invalid",
                })
                continue
            try:
                baseline_state = _visual_destination_snapshot(
                    project_root, dst, create_parent=True
                )
            except Exception as exc:
                skipped.append({
                    "baseline_name": baseline_name,
                    "actual_path": str(actual),
                    "reason": f"could not bind live baseline state: {exc}",
                })
                continue
            expected_present = reviewed_baseline_hash is not None
            if (
                baseline_state.get("exists") is not expected_present
                or baseline_state.get("sha256") != reviewed_baseline_hash
            ):
                skipped.append({
                    "baseline_name": baseline_name,
                    "actual_path": str(actual),
                    "reason": "live baseline differs from the human-reviewed pre-state",
                })
                continue
            seen_destinations.add(dst)
            planned.append({
                "actual": actual,
                "destination": dst,
                "actual_sha256": str(d.get("actual_sha256") or ""),
                "baseline_state": baseline_state,
            })

        rolled_back: list[str] = []
        rollback_performed = False
        if not problems and not skipped:
            # Stage every actual and every pre-existing destination before the
            # first destination mutation. A failed stage copy therefore leaves
            # all baselines byte-identical. Commit uses atomic exchange or
            # no-replace; if a later commit fails, restore every prior one.
            staging_owner = _DeferredTemporaryDirectory(
                prefix=f"phase2-visual-attempt-{latest_attempt_n}-"
            )
            with staging_owner as staging_value:
                staging = Path(staging_value)
                staged: list[tuple[Path, dict]] = []
                backups = {}
                for index, item in enumerate(planned):
                    actual = item["actual"]
                    dst = item["destination"]
                    approved_hash = item["actual_sha256"]
                    staged_path = staging / f"{index:04d}.actual"
                    try:
                        shutil.copyfile(actual, staged_path)
                    except Exception as e:
                        skipped.append({
                            "baseline_name": dst.name,
                            "actual_path": str(actual),
                            "reason": f"stage copy failed: {e}",
                        })
                        break
                    if (
                        not _SHA256_RE.fullmatch(approved_hash)
                        or _file_sha256(staged_path) != approved_hash
                    ):
                        skipped.append({
                            "baseline_name": dst.relative_to(baselines_dir).as_posix(),
                            "actual_path": str(actual),
                            "reason": "staged actual bytes do not match the approved receipt hash",
                        })
                        break
                    staged.append((staged_path, item))

                if not skipped:
                    for index, (_, item) in enumerate(staged):
                        dst = item["destination"]
                        try:
                            if visual_baseline_destination(
                                project_root,
                                dst.relative_to(baselines_dir).as_posix(),
                            ) != dst:
                                raise ValueError("visual destination identity changed")
                            if not item["baseline_state"]["exists"]:
                                continue
                            backup = staging / f"{index:04d}.baseline"
                            _backup_visual_destination(
                                project_root,
                                dst,
                                item["baseline_state"],
                                backup,
                            )
                        except Exception as e:
                            skipped.append({
                                "baseline_name": dst.name,
                                "actual_path": "",
                                "reason": f"baseline backup failed: {e}",
                            })
                            break
                        backups[dst] = backup

                if not skipped:
                    for staged_path, item in staged:
                        try:
                            (
                                item["staged_state"],
                                item["destination_parent_state"],
                            ) = _preflight_visual_transaction_entry(
                                project_root,
                                staged_path,
                                item["destination"],
                                item["actual_sha256"],
                            )
                        except Exception as exc:
                            skipped.append({
                                "baseline_name": item["destination"].name,
                                "actual_path": str(staged_path),
                                "reason": f"visual transaction preflight failed: {exc}",
                            })
                            break

                if not skipped:
                    agg["visual_resolution_transaction"] = {
                        "version": 1,
                        "status": "prepared",
                        "attempt_n": latest_attempt_n,
                        "transaction_dir": str(staging),
                        "destinations": [
                            {
                                "destination": str(item["destination"]),
                                "swap_path": str(staged_path),
                                "publication_mode": (
                                    "exchange"
                                    if item["baseline_state"].get("exists")
                                    else "no-replace"
                                ),
                                "original_state": item["baseline_state"],
                                "promoted_sha256": item["actual_sha256"],
                                "staged_state": item["staged_state"],
                                "destination_parent_state": item[
                                    "destination_parent_state"
                                ],
                                "backup_path": (
                                    str(backups[item["destination"]])
                                    if item["destination"] in backups
                                    else None
                                ),
                            }
                            for staged_path, item in staged
                        ],
                    }
                    try:
                        # Publish the transaction/swap mapping before the
                        # first atomic rename.  The earlier exclusive claim
                        # prevents replay; this record makes crash recovery
                        # material discoverable as well.
                        write_aggregated(agg, evidence)
                    except Exception as exc:
                        skipped.append({
                            "baseline_name": "(transaction)",
                            "actual_path": "",
                            "reason": (
                                "visual transaction publication failed: "
                                f"{exc}"
                            ),
                        })

                committed = []
                if not skipped:
                    for staged_path, item in staged:
                        dst = item["destination"]
                        journal = {
                            "destination": dst,
                            "original_state": item["baseline_state"],
                            "promoted_sha256": item["actual_sha256"],
                            "promoted_state": None,
                            "renamed": False,
                            "staged_state": item["staged_state"],
                            "destination_parent_state": item[
                                "destination_parent_state"
                            ],
                        }
                        # Journal before entering the mutation helper.  Its
                        # first post-rename instruction marks `renamed`, so an
                        # fsync/close exception can never hide a changed dst.
                        committed.append(journal)
                        try:
                            # Revalidate after creating missing parents; no
                            # symlink may redirect the approved relative path.
                            if visual_baseline_destination(
                                project_root,
                                dst.relative_to(baselines_dir).as_posix(),
                            ) != dst:
                                raise ValueError("visual destination identity changed")
                            _replace_visual_destination(
                                project_root,
                                staged_path,
                                dst,
                                item["baseline_state"],
                                item["actual_sha256"],
                                journal,
                            )
                        except Exception as e:
                            skipped.append({
                                "baseline_name": dst.name,
                                "actual_path": str(staged_path),
                                "reason": f"atomic promotion failed: {e}",
                            })
                            _rollback_visual_destinations(
                                project_root,
                                committed,
                                backups,
                                rolled_back,
                                problems,
                            )
                            rollback_performed = True
                            break
                if not skipped and not problems:
                    for item in planned:
                        actual = item["actual"]
                        dst = item["destination"]
                        approved_hash = item["actual_sha256"]
                        try:
                            actual_hash = _file_sha256(actual)
                            baseline_hash = _file_sha256(dst)
                        except Exception as exc:
                            problems.append(
                                f"post-promotion verification failed for {dst.name}: {exc}"
                            )
                            break
                        if actual_hash != approved_hash or baseline_hash != approved_hash:
                            problems.append(
                                f"post-promotion hash mismatch for {dst.name}"
                            )
                            break
                        promotion_receipts.append({
                            "actual_path": str(actual),
                            "actual_sha256": approved_hash,
                            "baseline_path": str(dst),
                            "baseline_sha256": baseline_hash,
                        })
                if problems and committed and not rollback_performed:
                    _rollback_visual_destinations(
                        project_root,
                        committed,
                        backups,
                        rolled_back,
                        problems,
                    )
                    rollback_performed = True
                    promotion_receipts = []
                if not skipped and not problems:
                    promoted = [
                        str(item["destination"]) for _, item in staged
                    ]

        complete = bool(diffs) and len(promoted) == len(diffs) and not skipped and not problems
        resolution = {
            "after_attempt_n": len(attempts),
            "logged_at": iso_now(),
            "resolution": "accept-baseline",
            "status": "pass" if complete else "fail",
            "diff_count": len(diffs),
            "promoted_count": len(promoted),
            "skipped_count": len(skipped),
            "promoted_paths": promoted,
            "promotions": promotion_receipts,
            "skipped_promotions": skipped,
            "rolled_back_count": len(rolled_back),
            "rolled_back_paths": rolled_back,
            "problems": problems,
        }
        resolution["agent_report"] = (
            f"Human approved baseline update. Promoted {len(promoted)}/{len(diffs)} "
            f"actual screenshot(s); skipped {len(skipped)}."
            + (f" Problems: {problems}" if problems else "")
        )
        gate_state["human_review_resolution"] = resolution
        gate_state.setdefault("fix_history", []).append(resolution)

        if not complete:
            if staging_owner is not None:
                if committed:
                    problems.append(
                        "visual rollback remains unresolved; recovery material retained"
                    )
                    _preserve_visual_rollback_recovery(
                        project_root,
                        staging_owner,
                        committed,
                        backups,
                        resolution,
                    )
                else:
                    try:
                        staging_owner.cleanup()
                        agg.pop("visual_resolution_transaction", None)
                    except Exception as cleanup_exc:
                        problems.append(
                            f"visual staging cleanup failed: {cleanup_exc}"
                        )
            resolution["rolled_back_count"] = len(rolled_back)
            resolution["rolled_back_paths"] = list(rolled_back)
            resolution["problems"] = list(problems)
            print(
                "[resolve] visual: baseline approval FAILED — "
                f"promoted {len(promoted)}/{len(diffs)}; skipped {len(skipped)}.",
                file=sys.stderr,
            )
            if problems:
                print(f"          problems: {problems}", file=sys.stderr)
            if skipped:
                print(f"          skipped: {skipped}", file=sys.stderr)
            return _terminalize_visual_resolution(
                agg, evidence, "human-approved visual promotion was incomplete"
            )

        try:
            agg.pop("visual_resolution_transaction", None)
            begin_confirmation_sweep(
                agg,
                project_root,
                reason="human-approved visual baselines changed the tested tree",
            )
            validate_bound_classification(agg, evidence, project_root)
            # Backups remain live until this write confirms that the aggregate
            # now requires a fresh all-gate sweep for the promoted tree.
            write_aggregated(agg, evidence)
        except Exception as confirmation_exc:
            _rollback_visual_destinations(
                project_root,
                committed,
                backups,
                rolled_back,
                problems,
            )
            rollback_performed = True
            promoted = []
            promotion_receipts = []
            problems.append(
                f"confirmation setup/publication failed: {confirmation_exc}"
            )
            resolution.update({
                "status": "fail",
                "promoted_count": 0,
                "promoted_paths": [],
                "promotions": [],
                "rolled_back_count": len(rolled_back),
                "rolled_back_paths": list(rolled_back),
                "problems": list(problems),
            })
            if staging_owner is not None:
                if committed:
                    resolution["problems"].append(
                        "visual rollback remains unresolved; recovery material retained"
                    )
                    _preserve_visual_rollback_recovery(
                        project_root,
                        staging_owner,
                        committed,
                        backups,
                        resolution,
                    )
                else:
                    try:
                        staging_owner.cleanup()
                    except Exception as cleanup_exc:
                        resolution["problems"].append(
                            f"visual staging cleanup failed: {cleanup_exc}"
                        )
            return _terminalize_visual_resolution(
                agg, evidence, "visual confirmation setup/publication raised"
            )

        try:
            if staging_owner is not None:
                staging_owner.cleanup()
        except Exception as cleanup_exc:
            # Aggregate publication already bound the promoted tree.  Preserve
            # those destinations, terminalize the run, and never cascade.
            return _terminalize_visual_resolution(
                agg, evidence, f"visual staging cleanup failed: {cleanup_exc}"
            )
        print(
            f"[resolve] visual: accepted baseline. Promoted "
            f"{len(promoted)}/{len(diffs)} screenshot(s)."
        )
        return cascade_remaining(agg, evidence, project_root, args)

    # --fix-anyway: the human decision reclassifies the latest executed visual
    # attempt from awaiting-human to a pending failure. It is not a new gate
    # execution (and must not duplicate signatures/strike counts), but it must
    # satisfy the same retry selector as every other fix-request.
    latest["status"] = "fail"
    latest["summary"] = "human rejected visual diff; production fix required"
    latest["human_review_decision"] = "fix-anyway"
    gate_state["final_status"] = None
    validate_bound_classification(agg, evidence, project_root)
    gate_state.setdefault("fix_history", []).append({
        "after_attempt_n": len(attempts),
        "agent_report": "Human rejected the visual diff.",
        "logged_at": iso_now(),
        "resolution": "fix-anyway",
    })
    breaker_exit = maybe_terminate_for_circuit_breaker(
        agg,
        evidence,
        project_root,
        "visual",
        latest,
        no_tag=args.no_tag,
    )
    if breaker_exit is not None:
        return breaker_exit
    request_path = write_fix_request(
        agg,
        gate="visual",
        project_root=project_root,
        evidence=evidence,
        attempt_n=len(attempts),
        failures=failures,
    )
    agg["ended_at"] = iso_now()
    agg["status"] = "in-progress"
    write_aggregated(agg, evidence)
    write_summary(evidence)
    print(f"[resolve] visual: rejected — wrote fix-request {request_path}")
    print(f"  → exit 3 (fix needed). Spawn fix sub-agent, then re-invoke with "
          f"--gate visual --run-id {args.run_id}.")
    return EXIT_FIX_NEEDED


def _resolve_visual_human_review(
    args: argparse.Namespace,
    agg: dict,
    evidence: Path,
    project_root: Path,
) -> int:
    """Convert unexpected resolution faults into durable terminal state."""
    try:
        return _resolve_visual_human_review_impl(
            args, agg, evidence, project_root
        )
    except Exception as exc:
        return _terminalize_visual_resolution(
            agg, evidence, f"unexpected visual resolution exception: {exc}"
        )


# ---------------------------------------------------------------------------
# Mode B: single-gate retry
# ---------------------------------------------------------------------------

def mode_retry(args: argparse.Namespace) -> int:
    accept_baseline = bool(getattr(args, "accept_baseline", False))
    fix_anyway = bool(getattr(args, "fix_anyway", False))
    if getattr(args, "plan", None) is not None:
        print(
            "--plan is valid only for a new full pass; retries reuse the frozen "
            "classification identity",
            file=sys.stderr,
        )
        return 2
    if accept_baseline and fix_anyway:
        print(
            "--accept-baseline and --fix-anyway are mutually exclusive",
            file=sys.stderr,
        )
        return 2
    if (accept_baseline or fix_anyway) and args.gate != "visual":
        print(
            "visual resolution flags require --gate visual",
            file=sys.stderr,
        )
        return 2
    if not args.run_id:
        print("--gate requires --run-id (resume an existing run)", file=sys.stderr)
        return 2
    if args.gate not in ALL_GATES:
        print(f"--gate must be one of {ALL_GATES}", file=sys.stderr)
        return 2

    try:
        rid = validate_run_id(args.run_id)
    except ValueError as exc:
        print(f"invalid run-id: {exc}", file=sys.stderr)
        return 2
    try:
        project_root = Path(args.project_root).resolve(strict=True)
        evidence = resolve_evidence_dir(project_root, rid, create=False)
        agg_path = evidence / "report.json"
        agg, _ = _regular_json_with_sha256(agg_path, "aggregate report")
        if agg.get("run_id") != rid:
            raise ValueError("aggregate run_id does not match invocation")
        validate_aggregate_binding(agg, evidence, project_root)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"unsafe or mismatched resume state: {exc}", file=sys.stderr)
        return 2

    # The classifier plan and level contract govern every later gate and
    # threshold. Detect evidence tampering before parsing a fix request or a
    # visual-review receipt, even when some other resume precondition is also
    # malformed.
    try:
        validate_bound_classification(agg, evidence, project_root)
    except Exception as exc:
        return terminalize_classification_error(agg, evidence, str(exc))

    try:
        requested = requested_gate_order(agg)
    except ValueError as exc:
        print(f"ordinary retry refused: {exc}", file=sys.stderr)
        return 2
    if args.gate not in requested:
        print(
            f"retry gate {args.gate!r} is outside persisted requested_gates",
            file=sys.stderr,
        )
        return 2

    # --- Visual gate human-review resolution -------------------------------
    if args.gate == "visual" and (accept_baseline or fix_anyway):
        try:
            validate_bound_classification(agg, evidence, project_root)
        except Exception as exc:
            return terminalize_classification_error(agg, evidence, str(exc))
        return _resolve_visual_human_review(args, agg, evidence, project_root)

    # Ordinary retries are valid only for the exact pending exit-3 handoff.
    # Refuse terminal-state resurrection or a stale/mismatched request before
    # mutating aggregate state or consuming a fixer report.
    retry_problems: list[str] = []
    if agg.get("status") != "in-progress":
        retry_problems.append(
            f"aggregate status is {agg.get('status')!r}, not 'in-progress'"
        )
    gate_state = (agg.get("gates") or {}).get(args.gate) or {}
    attempts = gate_state.get("attempts") or []
    latest = (attempts[-1].get("result") if attempts else {}) or {}
    if gate_state.get("final_status") is not None or latest.get("status") != "fail":
        retry_problems.append("requested gate is not a pending failed gate")
    if not retry_problems:
        breaker_exit = maybe_terminate_for_circuit_breaker(
            agg,
            evidence,
            project_root,
            args.gate,
            latest,
            no_tag=args.no_tag,
        )
        if breaker_exit is not None:
            return breaker_exit
    request_path = evidence / args.gate / "fix-request.json"
    try:
        if request_path.is_symlink() or not request_path.is_file():
            raise ValueError("not a regular file")
        request = read_json(request_path)
    except Exception as exc:
        retry_problems.append(f"current fix-request is unavailable: {exc}")
    else:
        if not isinstance(request, dict):
            retry_problems.append("current fix-request is not an object")
        else:
            expected = {
                "run_id": agg.get("run_id"),
                "gate": args.gate,
                "attempt_n": len(attempts),
                "project_root": str(project_root),
                "evidence_dir": str(evidence),
            }
            for key, value in expected.items():
                if request.get(key) != value:
                    retry_problems.append(
                        f"current fix-request {key} does not match {value!r}"
                    )
    if retry_problems:
        print(
            "ordinary retry refused: " + "; ".join(retry_problems),
            file=sys.stderr,
        )
        return 2

    try:
        contract = validate_bound_classification(agg, evidence, project_root)
    except Exception as exc:
        return terminalize_classification_error(agg, evidence, str(exc))

    agg["status"] = "in-progress"

    # Log the fix-agent report if provided
    if args.fix_report_file:
        try:
            report_text = Path(args.fix_report_file).read_text()
        except Exception as e:
            report_text = f"(failed to read: {e})"
        prev_attempts = len(agg["gates"].get(args.gate, {}).get("attempts", []))
        agg["gates"].setdefault(args.gate, init_gate_state())["fix_history"].append({
            "after_attempt_n": prev_attempts,
            "agent_report": report_text,
            "logged_at": iso_now(),
            "report_file": str(Path(args.fix_report_file).resolve()),
        })

    confirmation = agg.get("confirmation_sweep") or {}
    bound_tree = confirmation.get("tree_sha256") or agg.get("initial_tree_sha256")
    current_tree = tree_fingerprint(project_root)
    if args.fix_report_file or (bound_tree and current_tree != bound_tree):
        reason = (
            f"fixer report applied for {args.gate}"
            if args.fix_report_file
            else f"tree changed before retrying {args.gate}"
        )
        begin_confirmation_sweep(agg, project_root, reason=reason)

    print(f"/test retry...  gate={args.gate}  run_id={args.run_id}")
    print(f"  project_root: {project_root}")
    print(f"  evidence:     {evidence}")
    print()

    # Re-run the requested gate
    try:
        contract = validate_bound_classification(agg, evidence, project_root)
    except Exception as exc:
        return terminalize_classification_error(agg, evidence, str(exc))
    enforced = set(level.enforced_gate_names(contract))
    label = GATE_LABELS.get(args.gate, args.gate)
    print(f"[retry] {label}")
    try:
        child_result = run_gate(
            args.gate,
            project_root,
            evidence,
            contract,
            agg.get("classification_identity"),
        )
    except PostGateClassificationError as exc:
        return terminalize_classification_error(agg, evidence, str(exc))
    try:
        contract = validate_bound_classification(agg, evidence, project_root)
    except Exception as exc:
        return terminalize_classification_error(agg, evidence, str(exc))
    enforced = set(level.enforced_gate_names(contract))
    result = enforce(args.gate, child_result, enforced)
    attempt_n = record_attempt(agg, args.gate, result)
    record_confirmation_receipt(agg, args.gate, attempt_n, result, project_root)
    print_attempt_line(args.gate, attempt_n, result)
    status = result.get("status", "error")

    if status == "error":
        finalize_gate(agg, args.gate, "error")
        return finalize_run(agg, evidence, project_root, no_fix=False, no_tag=args.no_tag)

    if status in ("pass", "skip"):
        finalize_gate(agg, args.gate, status)
        # Cascade: continue any gates that haven't yet completed
        return cascade_remaining(agg, evidence, project_root, args)

    if status == "awaiting-human":
        finalize_gate(agg, args.gate, "awaiting-human")
        agg["ended_at"] = iso_now()
        agg["status"] = "awaiting-human"
        write_aggregated(agg, evidence)
        write_summary(evidence)
        hr_path = evidence / args.gate / "human-review.json"
        print()
        print(f"  human-review: {hr_path}")
        print(f"  summary:      {evidence / 'summary.md'}")
        print("  → exit 4. Use the complete guarded accept/reject block in PLAN.md; "
              "human-review.json also records resolved commands.")
        return EXIT_HUMAN_REVIEW

    # status == "fail"
    if FIX_MODE.get(args.gate) == FIX_MODE_REAUTHOR:
        return terminate_for_independent_reauthoring(agg, evidence, args.gate)
    failures = result.get("failures") or []
    # Trip only a signature present in this failed attempt that has appeared in
    # three distinct attempts. Duplicate records inside one attempt count once.
    breaker_exit = maybe_terminate_for_circuit_breaker(
        agg,
        evidence,
        project_root,
        args.gate,
        result,
        no_tag=args.no_tag,
    )
    if breaker_exit is not None:
        return breaker_exit

    # New / mixed signatures — write fix-request, exit 3.
    request_path = write_fix_request(
        agg,
        gate=args.gate,
        project_root=project_root,
        evidence=evidence,
        attempt_n=attempt_n,
        failures=failures,
    )
    agg["ended_at"] = iso_now()
    write_aggregated(agg, evidence)
    write_summary(evidence)
    print()
    print(f"  fix-request: {request_path}")
    print(f"  summary:     {evidence / 'summary.md'}")
    print(f"  → exit 3 (fix needed). Spawn fix sub-agent, then re-invoke with "
          f"--gate {args.gate} --run-id {args.run_id}.")
    return 3


def cascade_remaining(agg: dict, evidence: Path, project_root: Path, args: argparse.Namespace) -> int:
    """After a retry succeeds, run pending gates in persisted requested order.

    A confirmation generation resets every requested final status, so this same
    path becomes an all-requested sweep after a tree-changing fix or promotion.
    """
    try:
        validate_bound_classification(agg, evidence, project_root)
    except Exception as exc:
        return terminalize_classification_error(agg, evidence, str(exc))
    try:
        requested = requested_gate_order(agg)
    except ValueError as exc:
        agg["status"] = "fail"
        agg["ended_at"] = iso_now()
        write_aggregated(agg, evidence)
        write_summary(evidence)
        print(f"invalid persisted gate scope: {exc}", file=sys.stderr)
        return EXIT_FAIL
    remaining = [g for g in requested
                 if agg["gates"].get(g, {}).get("final_status") is None]
    if not remaining:
        return finalize_run(agg, evidence, project_root, no_fix=False, no_tag=args.no_tag)

    print()
    print(f"  cascade: continuing {remaining}")
    for gate in remaining:
        try:
            contract = validate_bound_classification(agg, evidence, project_root)
        except Exception as exc:
            return terminalize_classification_error(agg, evidence, str(exc))
        enforced = set(level.enforced_gate_names(contract))
        label = GATE_LABELS.get(gate, gate)
        print(f"[cascade] {label}")
        try:
            child_result = run_gate(
                gate,
                project_root,
                evidence,
                contract,
                agg.get("classification_identity"),
            )
        except PostGateClassificationError as exc:
            return terminalize_classification_error(agg, evidence, str(exc))
        try:
            contract = validate_bound_classification(agg, evidence, project_root)
        except Exception as exc:
            return terminalize_classification_error(agg, evidence, str(exc))
        enforced = set(level.enforced_gate_names(contract))
        result = enforce(gate, child_result, enforced)
        attempt_n = record_attempt(agg, gate, result)
        record_confirmation_receipt(agg, gate, attempt_n, result, project_root)
        print_attempt_line(gate, attempt_n, result)
        status = result.get("status", "error")

        if status == "error":
            finalize_gate(agg, gate, "error")
            return finalize_run(
                agg, evidence, project_root,
                no_fix=False, no_tag=args.no_tag,
            )
        if status in ("pass", "skip"):
            finalize_gate(agg, gate, status)
            continue
        if status == "awaiting-human":
            finalize_gate(agg, gate, "awaiting-human")
            agg["ended_at"] = iso_now()
            agg["status"] = "awaiting-human"
            write_aggregated(agg, evidence)
            write_summary(evidence)
            hr_path = evidence / gate / "human-review.json"
            print()
            print(f"  human-review: {hr_path}")
            print(f"  summary:      {evidence / 'summary.md'}")
            print("  → exit 4 (human review needed). Show the user the diff, then use "
                  "the complete guarded accept/reject block in PLAN.md; human-review.json "
                  "also records resolved commands.")
            return EXIT_HUMAN_REVIEW

        # fail — write fix-request and exit 3
        if FIX_MODE.get(gate) == FIX_MODE_REAUTHOR:
            return terminate_for_independent_reauthoring(agg, evidence, gate)
        failures = result.get("failures") or []
        breaker_exit = maybe_terminate_for_circuit_breaker(
            agg,
            evidence,
            project_root,
            gate,
            result,
            no_tag=args.no_tag,
        )
        if breaker_exit is not None:
            return breaker_exit
        request_path = write_fix_request(
            agg,
            gate=gate,
            project_root=project_root,
            evidence=evidence,
            attempt_n=attempt_n,
            failures=failures,
        )
        agg["ended_at"] = iso_now()
        write_aggregated(agg, evidence)
        write_summary(evidence)
        print()
        print(f"  fix-request: {request_path}")
        print(f"  summary:     {evidence / 'summary.md'}")
        print(f"  → exit 3 (fix needed). Spawn fix sub-agent, then re-invoke with "
              f"--gate {gate} --run-id {agg['run_id']}.")
        return EXIT_FIX_NEEDED

    return finalize_run(agg, evidence, project_root, no_fix=False, no_tag=args.no_tag)


# ---------------------------------------------------------------------------
# Finalization
# ---------------------------------------------------------------------------

def finalize_run(agg: dict, evidence: Path, project_root: Path, *, no_fix: bool, no_tag: bool) -> int:
    """Compute the run's terminal status, move the tag if appropriate, write
    artifacts, and return the controller exit code."""
    try:
        contract = validate_bound_classification(agg, evidence, project_root)
    except Exception as exc:
        return terminalize_classification_error(agg, evidence, str(exc))
    finals = {g: agg["gates"].get(g, {}).get("final_status") for g in ALL_GATES}
    # Any error or fail or circuit-broken → run failed
    has_fail = any(f in ("fail", "error", "circuit-broken") for f in finals.values() if f is not None)
    awaiting = any(f == "awaiting-human" for f in finals.values() if f is not None)
    # CI/--no-fix is deliberately non-interactive: preserve the visual attempt
    # receipt, but terminalize an unresolved human-review state as exit 1.
    if no_fix and awaiting:
        has_fail = True
    # Gates that never ran (not in --gates filter) stay None — treat as benign
    any_pass = any(f == "pass" for f in finals.values())
    all_skipped = all(f in (None, "skip") for f in finals.values())
    confirmation_ok, confirmation_problems = confirmation_sweep_ok(agg, project_root)
    confirmation = agg.get("confirmation_sweep") or {}
    if confirmation.get("required"):
        confirmation["status"] = "pass" if confirmation_ok else "fail"
        confirmation["problems"] = confirmation_problems
        confirmation["completed_at"] = iso_now() if confirmation_ok else None
    elif confirmation_problems:
        confirmation["status"] = "fail"
        confirmation["problems"] = confirmation_problems
    if not confirmation_ok:
        has_fail = True

    if awaiting and not has_fail:
        agg["status"] = "awaiting-human"
        agg["ended_at"] = iso_now()
        write_aggregated(agg, evidence)
        write_summary(evidence)
        print()
        print(f"  summary: {evidence / 'summary.md'}")
        print(f"  report:  {evidence / 'report.json'}")
        return EXIT_HUMAN_REVIEW
    if has_fail:
        agg["status"] = "fail"
    else:
        agg["status"] = "pass"
    agg["ended_at"] = iso_now()
    write_aggregated(agg, evidence)
    write_attestation(agg, evidence, contract)
    write_summary(evidence)

    # The plan and level contract are mutable evidence files. Recheck their
    # original byte identities after emitting final artifacts and immediately
    # before any tag movement or terminal return.
    try:
        validate_bound_classification(agg, evidence, project_root)
    except Exception as exc:
        return terminalize_classification_error(agg, evidence, str(exc))

    if agg["status"] == "pass" and not no_tag and any_pass and not all_skipped:
        verified_commit = (agg.get("plan") or {}).get("head_commit")
        msg = maybe_move_tag(project_root, verified_commit)
        if msg:
            print(f"  → {msg}")

    print()
    print(f"  summary: {evidence / 'summary.md'}")
    print(f"  report:  {evidence / 'report.json'}")

    release_root_claim(project_root, agg.get("run_id"))
    if agg["status"] == "pass":
        return 0
    return 1


def release_root_claim(project_root: Path, rid) -> None:
    """Drop the evidence-root claim once a run has ended in pass or fail.

    The claim only stops a second controller taking this id mid-run. From here the
    run's own report.json blocks a reuse. Best effort: a failed delete changes nothing.
    """
    try:
        with open_evidence_dir(project_root, validate_run_id(rid), create=False) as evidence_handle:
            evidence_handle.remove_root_state(controller_root_claim_name(rid), missing_ok=True)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

def _ensure_venv_on_path(project_root: Path) -> None:
    """Prepend a project .venv's bin dir to PATH so the gate runners' which() finds
    pytest/ruff/etc. without the caller activating the venv first. Looks at
    project_root/.venv, then walks up to (and including) the repo root."""
    try:
        p = project_root.resolve()
    except Exception:
        return
    for d in [p, *p.parents]:
        bindir = d / ".venv" / "bin"
        if (bindir / "pytest").exists() or (bindir / "python").exists():
            parts = os.environ.get("PATH", "").split(os.pathsep)
            if str(bindir) not in parts:
                os.environ["PATH"] = str(bindir) + os.pathsep + os.environ.get("PATH", "")
            return
        if (d / ".git").exists():
            break


def main() -> int:
    args = parse_args()
    if args.run_id is not None:
        try:
            validate_run_id(args.run_id)
        except ValueError as exc:
            print(f"invalid run-id: {exc}", file=sys.stderr)
            return 2
    if (args.accept_baseline or args.fix_anyway) and not args.gate:
        print("visual resolution flags require --gate visual", file=sys.stderr)
        return 2
    _ensure_venv_on_path(Path(args.project_root))
    if args.gate:
        return mode_retry(args)
    return mode_full_pass(args)


if __name__ == "__main__":
    raise SystemExit(main())
