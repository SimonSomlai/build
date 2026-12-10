"""Pure regressions for gate-runner receipt and timeout contracts."""

from __future__ import annotations

import copy
import hashlib
import json
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import loop_controller as lc  # noqa: E402
import common  # noqa: E402
import check_test_integrity as cti  # noqa: E402
import classify_diff as cd  # noqa: E402
import run_a11y as ra  # noqa: E402
import run_console as rc  # noqa: E402
import run_mutation as rm  # noqa: E402
import run_playwright as rp  # noqa: E402
import run_security as rsec  # noqa: E402
import run_static as rs  # noqa: E402
import run_unit as ru  # noqa: E402
import run_visual as rv  # noqa: E402
import write_summary as ws  # noqa: E402

SKILL_DIR = Path(__file__).resolve().parents[1]
def _arm_visual_human_review(
    aggregate: dict, evidence: Path, project_root: Path
) -> Path:
    """Create the exact immutable runner receipt required before approval."""
    state = aggregate["gates"]["visual"]
    attempt = state["attempts"][-1]
    attempt_n = attempt["attempt_n"]
    result = attempt["result"]
    result["status"] = "awaiting-human"
    result["canonical_status"] = "fail"
    extra = result.setdefault("extra", {})
    extra["attempt_n"] = attempt_n
    extra["human_review_required"] = True
    for index, diff in enumerate(extra.get("diffs") or []):
        baseline_name = diff.get("baseline_name")
        if baseline_name and not diff.get("baseline_path"):
            try:
                destination = lc.visual_baseline_destination(
                    project_root, baseline_name
                )
                if destination.is_file() and not destination.is_symlink():
                    archive = (
                        evidence
                        / "visual"
                        / "diffs"
                        / f"attempt-{attempt_n}"
                        / f"helper-{index:04d}-baseline.png"
                    )
                    archive.parent.mkdir(parents=True, exist_ok=True)
                    archive.write_bytes(destination.read_bytes())
                    diff["baseline_path"] = str(archive)
            except ValueError:
                # Unsafe destinations are intentionally left unbound so the
                # production resolver, rather than this fixture, rejects them.
                pass
        for path_key, hash_key in (
            ("actual_path", "actual_sha256"),
            ("baseline_path", "baseline_sha256"),
            ("diff_path", "diff_sha256"),
        ):
            value = diff.get(path_key)
            if value and Path(value).is_file():
                diff[hash_key] = hashlib.sha256(Path(value).read_bytes()).hexdigest()
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / "plan.json").write_text(
        json.dumps({"baseline": "phase2-base"}), encoding="utf-8"
    )
    receipt = rv._request_human_review(
        project_root=project_root,
        evidence=evidence,
        failures=result.get("failures") or [],
        diffs=extra.get("diffs") or [],
        run_id=evidence.name,
        attempt_n=attempt_n,
    )
    extra["human_review_path"] = str(receipt)
    extra["human_review_sha256"] = hashlib.sha256(receipt.read_bytes()).hexdigest()
    canonical = project_root.resolve() / "tests" / "_evidence" / evidence.name
    if evidence == canonical:
        aggregate.setdefault("run_id", evidence.name)
        _bind_classification(aggregate, evidence, project_root, level_name="heavy")
    return receipt


def _git(tmp_path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=tmp_path,
        check=True,
        text=True,
        capture_output=True,
    ).stdout


def _init_repo(tmp_path: Path) -> str:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "gate@example.invalid")
    _git(tmp_path, "config", "user.name", "Gate Regression")
    (tmp_path / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(tmp_path, "add", "seed.txt")
    _git(tmp_path, "commit", "-qm", "seed")
    return _git(tmp_path, "rev-parse", "HEAD").strip()


def _canonical_classification(
    project_root: Path,
    *,
    level_name: str = "quick",
) -> tuple[dict, dict]:
    """Return the minimal plan plus a canonical level contract for controller tests."""
    project_root = project_root.resolve()
    plan = {
        "project_root": str(project_root),
        "baseline": "HEAD",
        "head_commit": "a" * 40,
        "change_class": "backend-only" if level_name != "quick" else "no-diff",
        "files": ["app.py"] if level_name != "quick" else [],
    }
    reasons = [{"level": level_name, "why": f"canonical {level_name} test"}]
    danger: dict[str, list[str]] = {}
    required = lc.level.required_stages(level_name, ui_present=False)
    contract = {
        "version": 1,
        "level": level_name,
        "reasons": reasons,
        "floor_reason": reasons[0]["why"],
        "baseline": plan["baseline"],
        "head_commit": plan["head_commit"],
        "signals": {
            "n_files": 1 if level_name != "quick" else 0,
            "n_lines": 1 if level_name != "quick" else 0,
            "change_class": plan["change_class"],
            "danger_classes": [],
            "danger_evidence": danger,
            "extreme_dirs": [],
            "import_inherited": [],
            "schema_touched": False,
            "ui_present": False,
            "server_bootable": False,
            "spec_present": False,
            "risk_scope": "repo-wide",
        },
        "required_stages": required,
        "budget": lc.level.BUDGET[level_name],
        "seal": lc.level._seal(level_name, required, plan["head_commit"], danger),
        "project_root": str(project_root),
    }
    return plan, contract


def _bind_classification(
    aggregate: dict,
    evidence: Path,
    project_root: Path,
    *,
    level_name: str = "quick",
) -> tuple[dict, dict]:
    plan, contract = _canonical_classification(
        project_root, level_name=level_name
    )
    evidence.mkdir(parents=True, exist_ok=True)
    lc.write_json(evidence / "plan.json", plan)
    lc.write_json(evidence / "level-contract.json", contract)
    _, identity = lc.capture_classification_identity(evidence, plan)
    aggregate["plan"] = plan
    aggregate["classification_identity"] = identity
    if (
        aggregate.get("run_id") == evidence.name
        and evidence == project_root.resolve() / "tests" / "_evidence" / evidence.name
    ):
        aggregate["project_root"] = str(project_root.resolve())
        aggregate["evidence_dir"] = str(evidence)
    return plan, contract


def _trust_classification(monkeypatch, *, level_name: str = "quick") -> dict:
    plan, contract = _canonical_classification(
        Path("/tmp/phase2-controller-test"), level_name=level_name
    )
    identity = {
        "plan_sha256": "1" * 64,
        "level_contract_sha256": "2" * 64,
        "level_contract_seal": contract["seal"],
        "level": contract["level"],
        "baseline": contract["baseline"],
        "head_commit": contract["head_commit"],
        "project_root": contract["project_root"],
    }
    monkeypatch.setattr(
        lc,
        "capture_classification_identity",
        lambda _evidence, _plan: (copy.deepcopy(contract), copy.deepcopy(identity)),
    )
    monkeypatch.setattr(
        lc,
        "validate_bound_classification",
        lambda _aggregate, _evidence, _project: copy.deepcopy(contract),
    )
    monkeypatch.setattr(
        lc,
        "run_bound_classifier",
        lambda *_args, **_kwargs: (0, "", ""),
    )
    return plan


def test_pytest_timeout_has_phase_two_headroom():
    assert ru.PYTEST_TIMEOUT_S == 1200


def test_run_pytest_uses_the_configured_timeout(tmp_path, monkeypatch):
    captured: dict[str, object] = {}

    monkeypatch.setattr(ru, "which", lambda name: "/test-bin/pytest")
    monkeypatch.setattr(ru.importlib.util, "find_spec", lambda _module: None)

    def fake_run_subprocess(args, **kwargs):
        captured["args"] = args
        captured.update(kwargs)
        return 0, "1 passed", ""

    monkeypatch.setattr(ru, "run_subprocess", fake_run_subprocess)

    result = ru.run_pytest(tmp_path, tmp_path / "unit")

    assert result["status"] == "pass"
    assert captured["timeout"] == ru.PYTEST_TIMEOUT_S


def test_generic_unit_gate_omits_json_flags_when_plugin_is_unavailable(
    tmp_path, monkeypatch
):
    captured: dict[str, object] = {}
    monkeypatch.setattr(ru, "which", lambda name: "/test-bin/pytest")
    monkeypatch.setattr(ru.importlib.util, "find_spec", lambda _module: None)

    def fake_run_subprocess(args, **kwargs):
        captured["args"] = args
        return 0, "1 passed", ""

    monkeypatch.setattr(ru, "run_subprocess", fake_run_subprocess)

    result = ru.run_pytest(tmp_path, tmp_path / "unit")

    assert result["status"] == "pass"
    assert "--json-report" not in captured["args"]
    assert not any(
        str(arg).startswith("--json-report-file=") for arg in captured["args"]
    )


def test_unit_phase2_nested_json_must_be_fresh(tmp_path, monkeypatch):
    gate_dir = tmp_path / "unit"
    gate_dir.mkdir()
    stale = gate_dir / "pytest.json"
    stale.write_text(json.dumps({"tests": [{"outcome": "passed"}]}))
    monkeypatch.setenv("PHASE2_PYTEST_PLUGIN_DIR", "/controller/plugin")
    monkeypatch.setattr(ru, "which", lambda _name: "/test-bin/pytest")
    monkeypatch.setattr(ru.importlib.util, "find_spec", lambda _module: object())
    monkeypatch.setattr(ru, "_sealed_env", lambda: {})
    monkeypatch.setattr(
        ru, "run_subprocess", lambda *_args, **_kwargs: (0, "1 passed", "")
    )

    result = ru.run_pytest(tmp_path, gate_dir)

    assert result["status"] == "error"
    assert "fresh parseable pytest.json" in result["summary"]
    assert not stale.exists()


def test_playwright_phase2_nested_json_must_be_fresh(tmp_path, monkeypatch):
    gate_dir = tmp_path / "playwright"
    gate_dir.mkdir()
    stale = gate_dir / "pytest.json"
    stale.write_text(json.dumps({"tests": [{"outcome": "passed"}]}))
    monkeypatch.setenv("PHASE2_PYTEST_PLUGIN_DIR", "/controller/plugin")
    monkeypatch.setattr(rp, "which", lambda _name: "/test-bin/pytest")
    monkeypatch.setattr(
        rp, "run_subprocess", lambda *_args, **_kwargs: (0, "1 passed", "")
    )
    monkeypatch.setattr(rp, "_playwright_env", lambda *_args: {})

    result = rp.run_pytest_playwright(tmp_path, gate_dir, [])

    assert result["status"] == "error"
    assert "fresh parseable pytest.json" in result["summary"]
    assert not stale.exists()


def test_js_playwright_nested_json_must_be_fresh(tmp_path, monkeypatch):
    spec = tmp_path / "tests" / "e2e" / "example.spec.ts"
    spec.parent.mkdir(parents=True)
    spec.write_text("test('fresh receipt', async () => {});\n", encoding="utf-8")
    gate_dir = tmp_path / "playwright"
    gate_dir.mkdir()
    stale = gate_dir / "results.json"
    stale.write_text(json.dumps({"suites": []}))
    monkeypatch.setattr(rp, "which", lambda _name: "/test-bin/npx")
    monkeypatch.setattr(
        rp, "run_subprocess", lambda *_args, **_kwargs: (0, "", "")
    )

    result = rp.run_npx_playwright(tmp_path, gate_dir)

    assert result["status"] == "error"
    assert not stale.exists()


def test_unit_subprocess_seals_inherited_live_targets_and_credentials(monkeypatch):
    inherited = {
        **{name: f"live-{name.lower()}" for name in ru.SEALED_ENV_VARS},
        "AIOS_FUTURE_TARGET_URL": "https://live.invalid",
        "AIOS_FUTURE_CREDENTIAL_TOKEN": "live-token",
        "AIOS_FUTURE_CREDENTIAL_KEY": "live-key",
        "PYTEST_PLUGINS": "evil_collection_plugin,_phase2_pytest_reason_plugin",
        "PYTHONPATH": "/tmp/untrusted-pythonpath",
        "UNRELATED_TEST_VALUE": "preserved",
    }
    for name, value in inherited.items():
        monkeypatch.setenv(name, value)

    sealed = ru._sealed_env()

    for name in set(ru.SEALED_ENV_VARS) | {
        "AIOS_FUTURE_TARGET_URL",
        "AIOS_FUTURE_CREDENTIAL_TOKEN",
        "AIOS_FUTURE_CREDENTIAL_KEY",
    }:
        assert name in sealed
        assert sealed[name] == ""
    assert sealed["UNRELATED_TEST_VALUE"] == "preserved"
    assert sealed["PYTHONPATH"] == ""
    assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD" not in sealed
    assert sealed["PYTEST_PLUGINS"] == ""


def test_pytest_reason_plugin_records_actual_xfail_and_xpass_and_seals_deselection(
    tmp_path, monkeypatch
):
    tests_path = tmp_path / "test_outcomes.py"
    tests_path.write_text(
        """import pytest

@pytest.mark.xfail(reason="declared failure reason")
def test_expected_failure():
    assert False, "different assertion traceback"

@pytest.mark.xfail(reason="declared pass reason")
def test_unexpected_pass():
    assert True
""",
        encoding="utf-8",
    )
    hostile = tmp_path / "hostile"
    hostile.mkdir()
    marker = tmp_path / "sitecustomize-loaded"
    (hostile / "sitecustomize.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('loaded')\n",
        encoding="utf-8",
    )
    (hostile / "evil_collection_plugin.py").write_text(
        "def pytest_collection_modifyitems(items):\n    items.clear()\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(hostile))
    monkeypatch.setenv("PYTEST_PLUGINS", "evil_collection_plugin")
    monkeypatch.setenv("OPS_DB_URL", "postgresql://live.invalid/ops")
    monkeypatch.setenv("OPS_DB_PATH", "/live/ops.db")
    monkeypatch.setenv("BASE_URL", "https://live.invalid")
    monkeypatch.setenv("AIOS_FUTURE_TARGET_URL", "https://aios.live.invalid")
    monkeypatch.setenv("PYTHONHOME", "/tmp/hostile-python-home")
    monkeypatch.setenv("PYTHONOPTIMIZE", "2")
    monkeypatch.setenv("NODE_OPTIONS", "--require=/tmp/hostile-node-hook.js")
    monkeypatch.setenv("NODE_PATH", "/tmp/hostile-node-modules")
    monkeypatch.setenv(
        "PYTEST_ADDOPTS", "--deselect=test_outcomes.py::test_expected_failure"
    )
    evidence = tmp_path / "evidence"
    stale_plugin_dir = evidence / "controller-plugins"
    stale_plugin_dir.mkdir(parents=True)
    (stale_plugin_dir / "sitecustomize.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('stale-loaded')\n",
        encoding="utf-8",
    )
    env = lc.gate_subprocess_env(evidence, "unit")
    report_path = evidence / "pytest.json"
    assert Path(env["PYTHONPATH"]).parent != evidence
    assert (Path(env["PYTHONPATH"]).stat().st_mode & 0o777) == 0o700
    assert Path(env["PYTHONPATH"]) != stale_plugin_dir
    assert [path.name for path in Path(env["PYTHONPATH"]).iterdir()] == [
        "_phase2_pytest_reason_plugin.py"
    ]

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(tests_path),
            "-q",
            "--json-report",
            f"--json-report-file={report_path}",
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert not marker.exists()
    assert env["PYTEST_ADDOPTS"] == ""
    assert env["OPS_DB_URL"] == env["OPS_DB_PATH"] == env["BASE_URL"] == ""
    assert env["AIOS_FUTURE_TARGET_URL"] == ""
    assert env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
    assert env["PYTHONSTARTUP"] == env["PYTHONINSPECT"] == ""
    assert env["PYTHONNOUSERSITE"] == env["PYTHONSAFEPATH"] == "1"
    assert env["PYTHONHOME"] == env["PYTHONOPTIMIZE"] == ""
    assert env["NODE_OPTIONS"] == env["NODE_PATH"] == ""
    assert env["PYTEST_PLUGINS"].split(",") == list(
        lc.pytest_plugin_allowlist("unit")
    )
    report = json.loads(report_path.read_text())
    outcomes = {test["nodeid"]: test for test in report["tests"]}
    assert set(outcomes) == {
        "test_outcomes.py::test_expected_failure",
        "test_outcomes.py::test_unexpected_pass",
    }
    expected = lc.pytest_outcome_explanation(
        outcomes["test_outcomes.py::test_expected_failure"], tmp_path
    )
    unexpected = lc.pytest_outcome_explanation(
        outcomes["test_outcomes.py::test_unexpected_pass"], tmp_path
    )
    assert outcomes["test_outcomes.py::test_expected_failure"]["outcome"] == "xfailed"
    assert expected["reason"] == "declared failure reason"
    assert expected["reason_source"] == "pytest.TestReport.wasxfail"
    assert "different assertion traceback" in expected["outcome_detail"]
    assert outcomes["test_outcomes.py::test_unexpected_pass"]["outcome"] == "xpassed"
    assert unexpected["reason"] == "declared pass reason"


def test_unit_rejects_tampered_controller_plugin_directory(tmp_path, monkeypatch):
    env = lc.gate_subprocess_env(tmp_path / "evidence", "unit")
    plugin_dir = Path(env["PHASE2_PYTEST_PLUGIN_DIR"])
    (plugin_dir / "sitecustomize.py").write_text("raise RuntimeError('hostile')\n")
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(RuntimeError, match="failed exact validation"):
        ru._sealed_env()


def test_pytest_plugin_allowlist_omits_unavailable_optional_plugins(monkeypatch):
    available = {"pytest_jsonreport.plugin", "anyio.pytest_plugin"}
    monkeypatch.setattr(lc, "_module_importable", lambda module: module in available)

    unit_plugins = lc.pytest_plugin_allowlist("unit")
    browser_plugins = lc.pytest_plugin_allowlist("playwright")

    assert unit_plugins == (
        "anyio.pytest_plugin",
        "pytest_jsonreport.plugin",
        "_phase2_pytest_reason_plugin",
    )
    assert browser_plugins == unit_plugins
    assert "pytest_playwright.pytest_playwright" not in browser_plugins
    assert "pytest_base_url.plugin" not in browser_plugins


@pytest.mark.parametrize(
    "longrepr, expected",
    [
        (
            "('/private/tmp/test_dates.py', 39, \"Skipped: needs a past day\")",
            "needs a past day",
        ),
        ("/private/tmp/test_dates.py:39: Skipped: needs a future day", "needs a future day"),
    ],
)
def test_skip_reason_parser_drops_location_and_tuple_punctuation(longrepr, expected):
    explanation = lc.pytest_outcome_explanation(
        {
            "outcome": "skipped",
            "nodeid": "tests/test_dates.py::test_window",
            "setup": {"longrepr": longrepr},
        },
        Path("."),
    )

    assert explanation["reason"] == expected
    assert explanation["reason_source"] == "setup.longrepr:Skipped"
    assert "/private/tmp" not in explanation["reason"]


def test_real_controller_entry_does_not_load_owner_or_cwd_sitecustomize(tmp_path):
    hostile = tmp_path / "hostile"
    hostile.mkdir()
    marker = tmp_path / "startup-loaded"
    payload = f"from pathlib import Path\nPath({str(marker)!r}).write_text('loaded')\n"
    (hostile / "sitecustomize.py").write_text(payload, encoding="utf-8")
    (tmp_path / "sitecustomize.py").write_text(payload, encoding="utf-8")
    env = {
        "PATH": str(Path(sys.executable).parent),
        "PYTHONPATH": "",
        "PYTHONSTARTUP": "",
        "PYTHONINSPECT": "",
        "PYTHONUSERBASE": "",
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
    }

    completed = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS / "loop_controller.py"), "--help"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert not marker.exists()


def test_gate_retry_cannot_reuse_stale_pass_when_subprocess_writes_no_report(
    tmp_path, monkeypatch
):
    project_root = tmp_path / "project"
    evidence = tmp_path / "evidence"
    gate_dir = evidence / "unit"
    gate_dir.mkdir(parents=True)
    stale_pass = {
        "gate": "unit",
        "status": "pass",
        "duration_s": 1.0,
        "summary": "old pass",
        "failures": [],
        "tools": [],
    }
    (gate_dir / "report.json").write_text(json.dumps(stale_pass))
    monkeypatch.setattr(
        lc,
        "run_subprocess",
        lambda *_args, **_kwargs: (1, "", "simulated gate crash"),
    )

    result = lc.run_gate("unit", project_root, evidence)

    assert result["status"] == "error"
    assert result["controller_exit_code"] == 1
    assert result["summary"] == "gate script did not produce report.json"
    assert not (gate_dir / "report.json").exists()
    assert json.loads((gate_dir / "report.previous.json").read_text()) == stale_pass


def test_gate_retry_rejects_new_pass_report_from_failing_subprocess(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    evidence = tmp_path / "evidence"
    report_path = evidence / "unit" / "report.json"

    def failing_subprocess(*_args, **_kwargs):
        report_path.parent.mkdir(parents=True)
        report_path.write_text(json.dumps({
            "gate": "unit",
            "status": "pass",
            "duration_s": 0.1,
            "summary": "incoherent pass",
            "failures": [],
            "tools": [],
        }))
        return 1, "", "failed after writing"

    monkeypatch.setattr(lc, "run_subprocess", failing_subprocess)

    result = lc.run_gate("unit", project_root, evidence)

    assert result["status"] == "error"
    assert result["controller_exit_code"] == 1
    assert result["reported_result"]["status"] == "pass"
    assert result["failures"][-1]["signature"] == "unit:subprocess-report-mismatch"


@pytest.mark.parametrize("child_exit", [0, 1, 124])
def test_run_gate_revalidates_frozen_contract_before_reading_child_report(
    tmp_path, monkeypatch, child_exit
):
    project_root = tmp_path / "project"
    evidence = project_root / "tests" / "_evidence" / "post-child-freeze"
    aggregate = {"run_id": "post-child-freeze"}
    _, contract = _bind_classification(
        aggregate, evidence, project_root, level_name="medium"
    )
    report_path = evidence / "unit" / "report.json"
    contract_path = evidence / "level-contract.json"

    def tampering_subprocess(*_args, **_kwargs):
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps({
            "gate": "unit",
            "status": "fail",
            "duration_s": 0.1,
            "summary": "must remain unconsumed",
            "failures": [{"signature": "unit:child"}],
            "tools": [],
        }))
        contract_path.write_bytes(contract_path.read_bytes() + b"\n")
        return child_exit, "", ""

    monkeypatch.setattr(lc, "run_subprocess", tampering_subprocess)
    monkeypatch.setattr(
        lc,
        "read_json",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("child report must not be read after classifier tampering")
        ),
    )

    with pytest.raises(
        lc.PostGateClassificationError, match="classification identity changed"
    ):
        lc.run_gate(
            "unit",
            project_root,
            evidence,
            contract,
            aggregate["classification_identity"],
        )
    assert report_path.is_file()


def test_visual_accept_promotes_every_actual_path_before_cascade(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    evidence = project_root / "tests" / "_evidence" / "visual-review"
    actual = evidence / "visual" / "diffs" / "attempt-2" / "calendar-actual.png"
    actual.parent.mkdir(parents=True)
    actual.write_bytes(b"approved pixels")
    agg = {
        "status": "awaiting-human",
        "gates": {
            "visual": {
                "final_status": "awaiting-human",
                "attempts": [
                    {
                        "attempt_n": 2,
                        "result": {
                            "extra": {
                                "diffs": [
                                    {
                                        "baseline_name": "calendar.png",
                                        "actual_path": str(actual),
                                    }
                                ]
                            },
                            "failures": [],
                        },
                    }
                ],
                "fix_history": [],
            }
        },
    }
    args = type(
        "Args",
        (),
        {"accept_baseline": True, "fix_anyway": False, "no_tag": True},
    )()
    cascaded: list[bool] = []

    def fake_cascade(*_args):
        cascaded.append(True)
        return lc.EXIT_PASS

    monkeypatch.setattr(lc, "cascade_remaining", fake_cascade)
    _arm_visual_human_review(agg, evidence, project_root)

    code = lc._resolve_visual_human_review(args, agg, evidence, project_root)

    destination = project_root / "tests" / "visual" / "__snapshots__" / "calendar.png"
    history = agg["gates"]["visual"]["fix_history"][-1]
    assert code == lc.EXIT_PASS
    assert cascaded == [True]
    assert destination.read_bytes() == b"approved pixels"
    assert agg["gates"]["visual"]["final_status"] is None
    assert agg["confirmation_sweep"]["required"] is True
    assert agg["gates"]["visual"]["human_review_resolution"] == history
    assert history["status"] == "pass"
    assert history["diff_count"] == history["promoted_count"] == 1
    assert history["skipped_count"] == 0
    assert history["rolled_back_count"] == 0
    assert len(history["promotions"]) == 1
    assert history["promotions"][0]["actual_sha256"] == history["promotions"][0]["baseline_sha256"]


def test_visual_accept_refuses_empty_diff_set_without_cascade(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    evidence = project_root / "tests" / "_evidence" / "visual-review"
    agg = {
        "status": "awaiting-human",
        "gates": {
            "visual": {
                "final_status": "awaiting-human",
                "attempts": [
                    {"attempt_n": 2, "result": {"extra": {"diffs": []}, "failures": []}}
                ],
                "fix_history": [],
            }
        },
    }
    args = type(
        "Args",
        (),
        {"accept_baseline": True, "fix_anyway": False, "no_tag": True},
    )()

    def forbidden_cascade(*_args):
        raise AssertionError("empty visual approval must not cascade")

    monkeypatch.setattr(lc, "cascade_remaining", forbidden_cascade)
    monkeypatch.setattr(lc, "write_summary", lambda _evidence: None)
    _arm_visual_human_review(agg, evidence, project_root)
    before = copy.deepcopy(agg)

    code = lc._resolve_visual_human_review(args, agg, evidence, project_root)

    assert code == 2
    assert agg == before
    assert agg["gates"]["visual"]["final_status"] == "awaiting-human"
    assert agg["gates"]["visual"]["fix_history"] == []


def test_visual_accept_refuses_missing_actual_path_without_cascade(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    evidence = project_root / "tests" / "_evidence" / "visual-review"
    agg = {
        "status": "awaiting-human",
        "gates": {
            "visual": {
                "final_status": "awaiting-human",
                "attempts": [
                    {
                        "attempt_n": 2,
                        "result": {
                            "extra": {"diffs": [{"baseline_name": "calendar.png"}]},
                            "failures": [],
                        },
                    }
                ],
                "fix_history": [],
            }
        },
    }
    args = type(
        "Args",
        (),
        {"accept_baseline": True, "fix_anyway": False, "no_tag": True},
    )()

    def forbidden_cascade(*_args):
        raise AssertionError("partial visual approval must not cascade")

    monkeypatch.setattr(lc, "cascade_remaining", forbidden_cascade)
    monkeypatch.setattr(lc, "write_summary", lambda _evidence: None)
    _arm_visual_human_review(agg, evidence, project_root)
    before = copy.deepcopy(agg)

    code = lc._resolve_visual_human_review(args, agg, evidence, project_root)

    assert code == 2
    assert agg == before
    assert agg["gates"]["visual"]["fix_history"] == []


def test_visual_accept_second_stage_copy_failure_changes_no_baseline(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    evidence = project_root / "tests" / "_evidence" / "visual-review"
    diffs_dir = evidence / "visual" / "diffs" / "attempt-1"
    baselines = project_root / "tests" / "visual" / "__snapshots__"
    diffs_dir.mkdir(parents=True)
    baselines.mkdir(parents=True)
    actual_one = diffs_dir / "one-actual.png"
    actual_two = diffs_dir / "two-actual.png"
    baseline_one = baselines / "one.png"
    baseline_two = baselines / "two.png"
    actual_one.write_bytes(b"new one")
    actual_two.write_bytes(b"new two")
    baseline_one.write_bytes(b"old one")
    baseline_two.write_bytes(b"old two")
    agg = {
        "status": "awaiting-human",
        "ended_at": "old-pause-timestamp",
        "gates": {
            "visual": {
                "final_status": "awaiting-human",
                "attempts": [
                    {
                        "attempt_n": 1,
                        "result": {
                            "extra": {
                                "diffs": [
                                    {"baseline_name": "one.png", "actual_path": str(actual_one)},
                                    {"baseline_name": "two.png", "actual_path": str(actual_two)},
                                ]
                            },
                            "failures": [],
                        },
                    }
                ],
                "fix_history": [],
            }
        },
    }
    args = type(
        "Args",
        (),
        {"accept_baseline": True, "fix_anyway": False, "no_tag": True},
    )()
    real_copyfile = lc.shutil.copyfile

    def fail_second_stage_copy(source, destination):
        if Path(source) == actual_two:
            raise OSError("simulated second stage copy failure")
        return real_copyfile(source, destination)

    monkeypatch.setattr(lc.shutil, "copyfile", fail_second_stage_copy)
    monkeypatch.setattr(lc, "write_summary", lambda _evidence: None)

    def forbidden_cascade(*_args):
        raise AssertionError("partial visual promotion must not cascade")

    monkeypatch.setattr(lc, "cascade_remaining", forbidden_cascade)
    _arm_visual_human_review(agg, evidence, project_root)

    code = lc._resolve_visual_human_review(args, agg, evidence, project_root)

    history = agg["gates"]["visual"]["fix_history"][-1]
    assert code == lc.EXIT_FAIL
    assert baseline_one.read_bytes() == b"old one"
    assert baseline_two.read_bytes() == b"old two"
    assert history["diff_count"] == 2
    assert history["promoted_count"] == 0
    assert history["skipped_count"] == 1
    assert "second stage copy failure" in history["skipped_promotions"][0]["reason"]
    assert agg["status"] == "fail"
    assert agg["ended_at"] != "old-pause-timestamp"
    assert agg["gates"]["visual"]["final_status"] == "error"
    assert agg["gates"]["visual"]["attempts"][-1]["result"]["status"] == "error"
    history_count = len(agg["gates"]["visual"]["fix_history"])
    assert lc._resolve_visual_human_review(args, agg, evidence, project_root) == 2
    assert len(agg["gates"]["visual"]["fix_history"]) == history_count


def test_generated_gate_specs_are_removed_or_restored_after_invocation(
    tmp_path, monkeypatch
):
    project_root = tmp_path / "project"
    evidence = tmp_path / "evidence"
    tests_dir = project_root / "tests"
    gate_dir = evidence / "a11y"
    tests_dir.mkdir(parents=True)
    gate_dir.mkdir(parents=True)
    existing = tests_dir / "_a11y-scanner.py"
    created = tests_dir / "_a11y-scanner.spec.ts"
    existing.write_bytes(b"authored bytes")

    def fake_gate_process(*_args, **_kwargs):
        existing.write_bytes(b"generated replacement")
        created.write_bytes(b"generated new spec")
        (gate_dir / "report.json").write_text(
            json.dumps(
                {
                    "gate": "a11y",
                    "status": "skip",
                    "duration_s": 0.0,
                    "summary": "change_class skip",
                    "skip_reason": "change_class=backend-only",
                    "failures": [],
                    "tools": [],
                }
            ),
            encoding="utf-8",
        )
        return 0, "", ""

    monkeypatch.setattr(lc, "run_subprocess", fake_gate_process)

    result = lc.run_gate("a11y", project_root, evidence)

    assert result["status"] == "skip"
    assert existing.read_bytes() == b"authored bytes"
    assert not created.exists()


def test_visual_runner_emits_canonical_failure_then_controller_requests_human_review(
    tmp_path, monkeypatch
):
    project_root = tmp_path / "project"
    visual_dir = project_root / "tests" / "visual"
    visual_dir.mkdir(parents=True)
    (visual_dir / "test_calendar.py").write_text(
        "def test_calendar(page):\n    stabilize(page)\n",
        encoding="utf-8",
    )
    run_id = "visual-runner-human-review"
    evidence = project_root / "tests" / "_evidence" / run_id
    evidence.mkdir(parents=True)
    (evidence / "plan.json").write_text(
        json.dumps({"change_class": "frontend-only", "baseline": "phase2-base"}),
        encoding="utf-8",
    )
    (evidence / "report.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "gates": {"visual": {"attempts": [], "signatures_seen": []}},
            }
        ),
        encoding="utf-8",
    )
    baseline = visual_dir / "__snapshots__" / "calendar.png"
    baseline.parent.mkdir(parents=True)
    baseline.write_bytes(b"baseline")
    stale_source = visual_dir / "_diffs"
    stale_source.mkdir()
    for suffix in ("actual", "expected", "diff"):
        (stale_source / f"stale-{suffix}.png").write_bytes(b"stale")
    gate_dir = evidence / "visual"
    (gate_dir / "playwright-output").mkdir(parents=True)
    (gate_dir / "playwright-output" / "stale-diff.png").write_bytes(b"stale")
    (gate_dir / "diffs" / "attempt-99").mkdir(parents=True)
    preserved_prior = gate_dir / "diffs" / "attempt-99" / "prior-actual.png"
    preserved_prior.write_bytes(b"prior evidence")
    (gate_dir / "visual.json").write_text(
        json.dumps({"tests": [{"outcome": "passed"}]}), encoding="utf-8"
    )

    monkeypatch.setattr(rv, "_detect_runner", lambda _root: "py")
    invocations = 0

    def fake_visual_pytest(args, **_kwargs):
        nonlocal invocations
        invocations += 1
        assert "--json-report" in args
        assert not (gate_dir / "playwright-output" / "stale-diff.png").exists()
        assert preserved_prior.read_bytes() == b"prior evidence"
        current_source = visual_dir / "_diffs"
        assert current_source.is_dir()
        assert list(current_source.iterdir()) == []
        (current_source / "calendar-actual.png").write_bytes(b"different-size")
        (current_source / "calendar-expected.png").write_bytes(b"baseline")
        (gate_dir / "visual.json").write_text(
            json.dumps(
                {
                    "tests": [
                        {
                            "nodeid": "tests/visual/test_calendar.py::test_calendar",
                            "outcome": "failed",
                            "call": {
                                "longrepr": (
                                    "AssertionError: visual size change for calendar: "
                                    "baseline (10, 10) vs actual (11, 10)"
                                )
                            },
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        return 1, "1 failed", ""

    monkeypatch.setattr(rv, "run_subprocess", fake_visual_pytest)

    runner_argv = [
        "run_visual.py",
        "--project-root",
        str(project_root),
        "--evidence-dir",
        str(evidence),
    ]
    monkeypatch.setattr(sys, "argv", runner_argv)
    assert rv.main() == 1
    first = json.loads((gate_dir / "report.json").read_text())
    assert first["status"] == "fail"
    assert first["extra"]["human_review_required"] is False
    assert len(first["failures"]) == 1
    assert first["failures"][0]["diff_path"] is None
    assert Path(first["failures"][0]["actual_path"]).is_file()
    assert "size change" in first["failures"][0]["detail"]
    first_signature = first["failures"][0]["signature"]
    (evidence / "report.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "gates": {
                    "visual": {
                        "attempts": [{"attempt_n": 1, "result": first}],
                        "signatures_seen": [first_signature],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    def invoke_real_visual_runner(*_args, **_kwargs):
        monkeypatch.setattr(sys, "argv", runner_argv)
        return rv.main(), "", ""

    monkeypatch.setattr(lc, "run_subprocess", invoke_real_visual_runner)

    result = lc.run_gate("visual", project_root, evidence)
    canonical = json.loads((evidence / "visual" / "report.json").read_text())

    assert canonical["status"] == "fail"
    assert canonical["extra"]["human_review_required"] is True
    assert canonical["extra"]["diffs"][0]["diff_path"] is None
    assert (evidence / "visual" / "human-review.json").is_file()
    human_review = json.loads((evidence / "visual" / "human-review.json").read_text())
    for option in human_review["options"].values():
        parsed = shlex.split(option)
        assert parsed[parsed.index("--project-root") + 1] == str(project_root)
        assert parsed[parsed.index("--base") + 1] == "phase2-base"
        assert "--no-tag" in parsed
    assert result["canonical_status"] == "fail"
    assert result["status"] == "awaiting-human"
    assert result["controller_exit_code"] == 1
    assert invocations == 2
    assert preserved_prior.read_bytes() == b"prior evidence"


def test_visual_accept_preserves_approved_actual_through_confirmation_rerun(
    tmp_path, monkeypatch
):
    project_root = tmp_path / "project"
    evidence = project_root / "tests" / "_evidence" / "visual-confirmation"
    gate_dir = evidence / "visual"
    actual = gate_dir / "diffs" / "attempt-2" / "calendar-actual.png"
    actual.parent.mkdir(parents=True)
    actual.write_bytes(b"approved pixels")
    baseline = (
        project_root / "tests" / "visual" / "__snapshots__" / "calendar.png"
    )
    baseline.parent.mkdir(parents=True)
    baseline.write_bytes(b"old pixels")
    agg = {
        "status": "awaiting-human",
        "gates": {
            "visual": {
                "final_status": "awaiting-human",
                "attempts": [
                    {
                        "attempt_n": 2,
                        "result": {
                            "extra": {
                                "diffs": [
                                    {
                                        "baseline_name": "calendar.png",
                                        "actual_path": str(actual),
                                    }
                                ]
                            },
                            "failures": [],
                        },
                    }
                ],
                "fix_history": [],
            }
        },
    }
    args = type(
        "Args",
        (),
        {"accept_baseline": True, "fix_anyway": False, "no_tag": True},
    )()
    def confirmation_rerun(cascade_agg, cascade_evidence, cascade_root, _args):
        # A confirmation visual invocation clears raw/current runner artifacts,
        # but the approved attempt-N archive is immutable evidence.
        rv._reset_attempt_artifacts(cascade_evidence / "visual")
        assert actual.read_bytes() == b"approved pixels"
        return lc.EXIT_PASS

    monkeypatch.setattr(lc, "cascade_remaining", confirmation_rerun)
    _arm_visual_human_review(agg, evidence, project_root)

    code = lc._resolve_visual_human_review(args, agg, evidence, project_root)

    assert code == lc.EXIT_PASS
    assert actual.read_bytes() == b"approved pixels"
    assert baseline.read_bytes() == b"approved pixels"


def test_visual_reject_selects_and_resumes_fixer_report_retry(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    run_id = "visual-reject-retry"
    evidence = project_root / "tests" / "_evidence" / run_id
    actual = evidence / "visual" / "diffs" / "attempt-2" / "calendar-actual.png"
    actual.parent.mkdir(parents=True)
    actual.write_bytes(b"rejected pixels")
    failure = {
        "name": "calendar.png",
        "detail": "visual mismatch",
        "signature": "visual:calendar",
    }
    agg = {
        "run_id": run_id,
        "status": "awaiting-human",
        "plan": {"change_class": "frontend-only", "files": ["static/calendar.js"]},
        "initial_tree_sha256": "pre-fix-tree",
        "requested_gates": ["visual"],
        "confirmation_sweep": {"required": False, "generation": 0},
        "gates": {
            "visual": {
                "final_status": "awaiting-human",
                "attempts": [
                    {
                        "attempt_n": 1,
                        "result": {
                            "status": "fail",
                            "summary": "visual mismatch",
                            "failures": [copy.deepcopy(failure)],
                        },
                    },
                    {
                        "attempt_n": 2,
                        "result": {
                            "status": "awaiting-human",
                            "summary": "human review required",
                            "extra": {
                                "diffs": [{
                                    "baseline_name": "calendar.png",
                                    "actual_path": str(actual),
                                }]
                            },
                            "failures": [failure],
                        },
                    }
                ],
                "signatures_seen": [failure["signature"]] * 2,
                "fix_history": [],
            }
        },
    }
    reject_args = type(
        "Args",
        (),
        {
            "accept_baseline": False,
            "fix_anyway": True,
            "no_tag": True,
            "run_id": run_id,
        },
    )()
    monkeypatch.setattr(lc, "write_summary", lambda _evidence: None)
    _arm_visual_human_review(agg, evidence, project_root)
    _bind_classification(agg, evidence, project_root, level_name="heavy")

    rejected = lc._resolve_visual_human_review(
        reject_args, agg, evidence, project_root
    )

    visual = agg["gates"]["visual"]
    assert rejected == lc.EXIT_FIX_NEEDED
    assert visual["attempts"][-1]["result"]["status"] == "fail"
    assert visual["attempts"][-1]["result"]["human_review_decision"] == "fix-anyway"
    assert visual["final_status"] is None
    assert lc.pending_failed_gates(agg) == ["visual"]
    assert (evidence / "visual" / "fix-request.json").is_file()

    fixer_report = evidence / "visual" / "fixer-report.md"
    fixer_report.write_text("fixed the visual regression\n")
    visual_receipt = evidence / "visual" / "visual.json"
    visual_receipt.write_text(
        json.dumps({"tests": [{"nodeid": "visual::calendar", "outcome": "passed"}]}),
        encoding="utf-8",
    )
    visual_receipt_hash = hashlib.sha256(visual_receipt.read_bytes()).hexdigest()
    monkeypatch.setattr(lc, "tree_fingerprint", lambda _root: "post-fix-tree")
    monkeypatch.setattr(
        lc,
        "run_gate",
        lambda *_args: {
            "status": "pass",
            "summary": "visual matched",
                "duration_s": 0.1,
                "failures": [],
                "tools": [],
                "extra": {
                    "executed_nodes": 1,
                    "passed": 1,
                    "skipped": 0,
                    "failed": 0,
                    "errors": 0,
                    "nested_receipts": [{
                        "type": "pytest-json-report",
                        "path": str(visual_receipt.resolve()),
                        "sha256": visual_receipt_hash,
                        "records": 1,
                    }],
                },
            },
        )
    cascaded: list[dict] = []

    def fake_cascade(resumed, *_args):
        cascaded.append(resumed)
        return lc.EXIT_PASS

    monkeypatch.setattr(lc, "cascade_remaining", fake_cascade)
    retry_args = type(
        "Args",
        (),
        {
            "run_id": run_id,
            "gate": "visual",
            "project_root": str(project_root),
            "fix_report_file": str(fixer_report),
            "accept_baseline": False,
            "fix_anyway": False,
            "no_tag": True,
        },
    )()

    resumed = lc.mode_retry(retry_args)

    assert resumed == lc.EXIT_PASS
    assert len(cascaded) == 1
    confirmation = cascaded[0]["confirmation_sweep"]
    assert confirmation["required"] is True
    assert confirmation["generation"] == 1
    assert confirmation["gate_receipts"]["visual"]["status"] == "pass"
    assert cascaded[0]["gates"]["visual"]["final_status"] == "pass"


def test_visual_reject_on_third_strike_is_terminal_without_fix_request(
    tmp_path, monkeypatch
):
    project_root = tmp_path / "project"
    run_id = "visual-reject-breaker"
    evidence = project_root / "tests" / "_evidence" / run_id
    actual = evidence / "visual" / "diffs" / "attempt-3" / "calendar-actual.png"
    actual.parent.mkdir(parents=True)
    actual.write_bytes(b"rejected pixels")
    failure = {
        "name": "calendar.png",
        "detail": "visual mismatch",
        "signature": "visual:calendar",
    }
    failed = {
        "status": "fail",
        "summary": "visual mismatch",
        "failures": [copy.deepcopy(failure)],
    }
    aggregate = {
        "run_id": run_id,
        "status": "awaiting-human",
        "plan": {"change_class": "frontend-only", "files": ["static/calendar.js"]},
        "initial_tree_sha256": "tree",
        "requested_gates": ["visual"],
        "confirmation_sweep": {
            "required": False,
            "generation": 0,
            "status": "not-required",
            "required_gates": [],
            "gate_receipts": {},
            "problems": [],
        },
        "gates": {
            "visual": {
                "final_status": "awaiting-human",
                "attempts": [
                    {"attempt_n": 1, "result": copy.deepcopy(failed)},
                    {"attempt_n": 2, "result": copy.deepcopy(failed)},
                    {
                        "attempt_n": 3,
                        "result": {
                            "status": "awaiting-human",
                            "summary": "human review required",
                            "extra": {
                                "diffs": [{
                                    "baseline_name": "calendar.png",
                                    "actual_path": str(actual),
                                }]
                            },
                            "failures": [copy.deepcopy(failure)],
                        },
                    },
                ],
                "signatures_seen": ["visual:calendar"] * 3,
                "fix_history": [],
            }
        },
    }
    args = type("Args", (), {
        "accept_baseline": False,
        "fix_anyway": True,
        "no_tag": True,
        "run_id": run_id,
    })()
    _arm_visual_human_review(aggregate, evidence, project_root)
    _bind_classification(aggregate, evidence, project_root, level_name="heavy")
    monkeypatch.setattr(
        lc,
        "write_fix_request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("third-strike rejection must not write a fix request")
        ),
    )

    assert (
        lc._resolve_visual_human_review(args, aggregate, evidence, project_root)
        == lc.EXIT_FAIL
    )

    visual = aggregate["gates"]["visual"]
    assert visual["attempts"][-1]["result"]["status"] == "fail"
    assert visual["attempts"][-1]["result"]["human_review_decision"] == "fix-anyway"
    assert visual["final_status"] == "circuit-broken"
    assert visual["circuit_broken_signatures"] == ["visual:calendar"]
    assert visual["fix_history"][-1]["resolution"] == "fix-anyway"
    assert aggregate["status"] == "fail"
    persisted = json.loads((evidence / "report.json").read_text(encoding="utf-8"))
    assert persisted["gates"]["visual"]["circuit_broken_signatures"] == [
        "visual:calendar"
    ]
    assert not (evidence / "visual" / "fix-request.json").exists()


def test_retry_preexecution_guard_stops_legacy_third_strike(
    tmp_path, monkeypatch
):
    project_root = tmp_path / "project"
    run_id = "legacy-breaker"
    evidence = project_root / "tests" / "_evidence" / run_id
    failure = {
        "status": "fail",
        "summary": "same failure",
        "failures": [{"signature": "visual:same"}],
        "duration_s": 0,
    }
    aggregate = {
        "run_id": run_id,
        "status": "in-progress",
        "requested_gates": ["visual"],
        "initial_tree_sha256": "tree",
        "confirmation_sweep": {
            "required": False,
            "generation": 0,
            "status": "not-required",
            "required_gates": [],
            "gate_receipts": {},
            "problems": [],
        },
        "gates": {
            "visual": {
                "attempts": [
                    {"attempt_n": attempt_n, "result": copy.deepcopy(failure)}
                    for attempt_n in range(1, 4)
                ],
                "signatures_seen": ["visual:same"] * 3,
                "final_status": None,
                "fix_history": [],
            }
        },
    }
    _bind_classification(aggregate, evidence, project_root, level_name="heavy")
    lc.write_json(evidence / "report.json", aggregate)
    request_path = evidence / "visual" / "fix-request.json"
    lc.write_json(request_path, {
        "run_id": run_id,
        "gate": "visual",
        "attempt_n": 3,
        "project_root": str(project_root.resolve()),
        "evidence_dir": str(evidence),
    })
    original_request = request_path.read_bytes()
    monkeypatch.setattr(
        lc,
        "run_gate",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("legacy third strike must not execute attempt four")
        ),
    )
    monkeypatch.setattr(
        lc,
        "write_fix_request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("legacy third strike must not write attempt-four request")
        ),
    )
    args = type("Args", (), {
        "run_id": run_id,
        "gate": "visual",
        "project_root": str(project_root),
        "accept_baseline": False,
        "fix_anyway": False,
        "fix_report_file": None,
        "no_tag": True,
    })()

    assert lc.mode_retry(args) == lc.EXIT_FAIL

    terminal = json.loads((evidence / "report.json").read_text(encoding="utf-8"))
    assert len(terminal["gates"]["visual"]["attempts"]) == 3
    assert terminal["gates"]["visual"]["final_status"] == "circuit-broken"
    assert terminal["gates"]["visual"]["circuit_broken_signatures"] == [
        "visual:same"
    ]
    assert request_path.read_bytes() == original_request


def test_late_fix_requires_fresh_all_gate_confirmation_before_final_pass(tmp_path, monkeypatch):
    _trust_classification(monkeypatch)
    passed = {
        "status": "pass",
        "duration_s": 0.1,
        "summary": "passed",
        "failures": [],
        "tools": [],
    }
    agg = {
        "run_id": "confirmation-test",
        "status": "in-progress",
        "plan": {},
        "requested_gates": list(lc.ALL_GATES),
        "confirmation_sweep": {"required": False, "generation": 0},
        "gates": {
            gate: {
                "attempts": [{"attempt_n": 1, "result": dict(passed)}],
                "signatures_seen": [],
                "final_status": "pass",
                "fix_history": [],
            }
            for gate in lc.ALL_GATES
        },
    }
    monkeypatch.setattr(lc, "tree_fingerprint", lambda _root: "post-fix-tree")
    monkeypatch.setattr(lc, "write_aggregated", lambda *_args: None)
    monkeypatch.setattr(lc, "write_attestation", lambda *_args: None)
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)

    confirmation = lc.begin_confirmation_sweep(
        agg, tmp_path, reason="late visual fixer changed production"
    )
    assert confirmation["generation"] == 1
    assert all(agg["gates"][gate]["final_status"] is None for gate in lc.ALL_GATES)

    visual_attempt = lc.record_attempt(agg, "visual", dict(passed))
    lc.record_confirmation_receipt(agg, "visual", visual_attempt, passed, tmp_path)
    lc.finalize_gate(agg, "visual", "pass")
    blocked = copy.deepcopy(agg)

    assert lc.finalize_run(
        blocked, tmp_path, tmp_path, no_fix=False, no_tag=True
    ) == lc.EXIT_FAIL
    assert "confirmation gate did not rerun: static" in blocked["confirmation_sweep"]["problems"]

    for gate in lc.ALL_GATES:
        if gate == "visual":
            continue
        attempt_n = lc.record_attempt(agg, gate, dict(passed))
        lc.record_confirmation_receipt(agg, gate, attempt_n, passed, tmp_path)
        lc.finalize_gate(agg, gate, "pass")

    assert lc.finalize_run(
        agg, tmp_path, tmp_path, no_fix=False, no_tag=True
    ) == lc.EXIT_PASS
    assert agg["confirmation_sweep"]["status"] == "pass"
    assert set(agg["confirmation_sweep"]["gate_receipts"]) == set(lc.ALL_GATES)

    restarted = lc.begin_confirmation_sweep(agg, tmp_path, reason="another fixer changed the tree")
    assert restarted["generation"] == 2
    assert restarted["gate_receipts"] == {}


def test_summary_counts_and_renders_security_gate_from_phase_two_shape(tmp_path):
    (tmp_path / "plan.json").write_text(
        json.dumps({"baseline": "base", "files": [], "buckets": {}}),
        encoding="utf-8",
    )
    passed_result = {
        "status": "pass",
        "duration_s": 0.1,
        "summary": "passed",
        "failures": [],
        "tools": [],
    }
    passed_gate = {
        "attempts": [{"attempt_n": 1, "result": passed_result}],
        "final_status": "pass",
        "signatures_seen": [],
        "fix_history": [],
    }
    (tmp_path / "report.json").write_text(
        json.dumps(
            {
                "run_id": "phase-two-test",
                "gates": {gate: passed_gate for gate in lc.ALL_GATES},
            }
        ),
        encoding="utf-8",
    )

    rendered = ws.render(tmp_path)

    assert ws.GATE_ORDER == lc.ALL_GATES
    assert "**Status:** PASS — 8 pass / 0 skip / 0 fail" in rendered
    assert "| security | PASS |" in rendered


def test_classifier_and_late_gate_scopes_are_nul_safe_and_bind_project_repo_head(
    tmp_path, monkeypatch
):
    repo = tmp_path / "repo"
    repo.mkdir()
    base = _init_repo(repo)
    project = repo / "project"
    project.mkdir()
    py_name = "line\nbreak.py"
    js_name = "tab\tname.js"
    (project / py_name).write_text("one = 1\ntwo = 2\n", encoding="utf-8")
    (project / js_name).write_text(
        "const one = 1;\nconst two = 2;\nconst three = 3;\n",
        encoding="utf-8",
    )
    _git(repo, "add", "--", f"project/{py_name}", f"project/{js_name}")
    _git(repo, "commit", "-qm", "add weird source names")
    head = _git(repo, "rev-parse", "HEAD").strip()

    monkeypatch.chdir(tmp_path)
    plan = cd.build_plan(project, tmp_path / "evidence", base=base)
    assert plan["head_commit"] == head
    assert cd.changed_line_count(base, repo, repo) == 5

    narrow = {"baseline": base, "files": plan["files"]}
    assert set(rs._current_project_files(narrow, project, repo)) == {
        py_name,
        js_name,
    }
    assert set(rm._current_project_files(narrow, project, repo)) == {
        py_name,
        js_name,
    }


def test_literal_git_pathspec_cannot_hide_secret_or_level_signal(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    rel = ":(exclude)*.py"
    path = repo / rel
    path.write_text("value = 1\n", encoding="utf-8")
    _git(repo, "--literal-pathspecs", "add", "--", rel)
    _git(repo, "commit", "-qm", "track pathspec-shaped source")
    base = _git(repo, "rev-parse", "HEAD").strip()
    secret = "sk-" + "A" * 24
    path.write_text(f"++ heading\n# {secret}\n", encoding="utf-8")

    files, added, dispositions = rsec._strict_security_scope(base, repo)
    level_added = cd.added_lines_by_file(base, repo, [rel])

    assert rel in files
    assert secret in "\n".join(added[rel])
    assert secret in "\n".join(level_added[rel])
    assert dispositions[rel] == "added-lines-scanned"
    hard, _advisories = rsec._scan_file(rel, added[rel])
    assert [item["signature"] for item in hard] == ["openai-key"]


@pytest.mark.parametrize(
    "line,signature",
    [
        ("# sk-" + "B" * 24, "openai-key"),
        ("// ghp_" + "C" * 24, "github-token"),
        ("* xoxb-" + "D" * 20, "slack-token"),
    ],
)
def test_security_scans_credentials_before_comment_suppression(line, signature):
    hard, _advisories = rsec._scan_file("docs/note.md", [line])
    assert [item["signature"] for item in hard] == [signature]


def test_static_checker_targets_disambiguate_root_leading_dash_names():
    assert rs._tool_targets(["-danger.py", "nested/-okay.js"]) == [
        "./-danger.py",
        "nested/-okay.js",
    ]


def test_tree_fingerprint_binds_index_and_newline_named_untracked_bytes(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    project = repo / "project"
    project.mkdir()
    tracked = project / "test_contract.py"
    tracked.write_text("assert True\n", encoding="utf-8")
    _git(repo, "add", "project/test_contract.py")
    _git(repo, "commit", "-qm", "add tested source")
    clean = lc.tree_fingerprint(project)

    tracked.write_text("assert False\n", encoding="utf-8")
    _git(repo, "add", "project/test_contract.py")
    tracked.write_text("assert True\n", encoding="utf-8")
    assert lc.tree_fingerprint(project) != clean

    _git(repo, "reset", "-q", "HEAD", "--", "project/test_contract.py")
    strange = project / "new\nfixture.txt"
    strange.write_text("first\n", encoding="utf-8")
    first = lc.tree_fingerprint(project)
    strange.write_text("second\n", encoding="utf-8")
    assert lc.tree_fingerprint(project) != first


def test_visual_archive_scrubs_generated_baseline_even_when_diff_collection_fails(
    tmp_path,
):
    visual = tmp_path / "project" / "tests" / "visual"
    baseline = visual / "__snapshots__" / "new.png"
    artifact = tmp_path / "artifacts"
    gate = tmp_path / "evidence" / "visual"
    baseline.parent.mkdir(parents=True)
    baseline.write_bytes(b"unapproved pixels")
    for branch in ("one", "two"):
        path = artifact / branch / "same-actual.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(branch.encode())

    with pytest.raises(RuntimeError, match="ambiguous"):
        rv._archive_attempt_artifacts(visual, gate, artifact, 1, ["new.png"])
    assert not baseline.exists()


def test_visual_structured_receipt_rejects_hollow_and_all_skip_pass(tmp_path):
    receipt = tmp_path / "visual.json"
    receipt.write_text(json.dumps({"tests": []}), encoding="utf-8")
    assert rv._structured_visual_report(receipt, "py")[3]
    receipt.write_text(
        json.dumps({"tests": [{"nodeid": "visual::one", "outcome": "skipped"}]}),
        encoding="utf-8",
    )
    _data, counts, nested, problem = rv._structured_visual_report(receipt, "py")
    assert problem is None
    assert counts == {"passed": 0, "skipped": 1, "failed": 0, "errors": 0}
    assert nested["records"] == 1
    ok, why = lc.receipt_ok(
        "visual",
        {"extra": {"executed_nodes": 1, **counts, "nested_receipts": [nested]}},
    )
    assert ok is False
    assert "inconsistent outcome" in why


def test_playwright_fixture_signature_is_owned_by_browser_gate_only(tmp_path):
    project = tmp_path / "project"
    test_file = project / "tests" / "test_new_ui.py"
    e2e = project / "tests" / "e2e"
    e2e.mkdir(parents=True)
    test_file.write_text("def test_new_ui(page):\n    assert page\n", encoding="utf-8")

    assert test_file not in ru.discover_python_unit_tests(project)
    discovered = rp.discover_python_playwright_tests(project)
    assert discovered == [test_file]
    assert rp.browser_test_targets(project, discovered) == [
        "tests/e2e",
        "tests/test_new_ui.py",
    ]


def test_playwright_report_parse_is_atomic_and_nonzero_exit_has_failure(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    spec = project / "tests" / "e2e" / "sample.spec.ts"
    spec.parent.mkdir(parents=True)
    spec.write_text("test('x', async () => {});\n", encoding="utf-8")
    gate = tmp_path / "evidence" / "playwright"
    gate.mkdir(parents=True)
    monkeypatch.setattr(rp, "which", lambda _name: "/test-bin/npx")
    monkeypatch.setattr(rp, "_playwright_env", lambda *_args: {})

    def malformed_late(_args, **kwargs):
        Path(kwargs["env"]["PLAYWRIGHT_JSON_OUTPUT_NAME"]).write_text(
            json.dumps({
                "suites": [
                    {
                        "specs": [{
                            "title": "ok",
                            "tests": [{"results": [{"status": "passed"}]}],
                        }]
                    },
                    {"specs": "not-an-array"},
                ]
            }),
            encoding="utf-8",
        )
        return 0, "", ""

    monkeypatch.setattr(rp, "run_subprocess", malformed_late)
    assert rp.run_npx_playwright(project, gate)["status"] == "error"

    def unexplained_nonzero(_args, **kwargs):
        Path(kwargs["env"]["PLAYWRIGHT_JSON_OUTPUT_NAME"]).write_text(
            json.dumps({
                "suites": [{
                    "specs": [{
                        "title": "ok",
                        "tests": [{"results": [{"status": "passed"}]}],
                    }]
                }]
            }),
            encoding="utf-8",
        )
        return 2, "", "crashed"

    monkeypatch.setattr(rp, "run_subprocess", unexplained_nonzero)
    result = rp.run_npx_playwright(project, gate)
    assert result["status"] == "fail"
    assert any(
        item["name"] == "playwright-js::subprocess-exit"
        for item in result["failures"]
    )


def test_unit_jest_style_receipt_requires_exact_assertion_and_summary_counts():
    coherent = {
        "numTotalTests": 2,
        "numPassedTests": 1,
        "numFailedTests": 0,
        "numPendingTests": 1,
        "numTodoTests": 0,
        "testResults": [{
            "assertionResults": [
                {"status": "passed"},
                {"status": "skipped"},
            ]
        }],
    }
    assert ru._jest_style_counts(coherent, "Vitest") == {
        "executed": 2,
        "passed": 1,
        "failed": 0,
        "errors": 0,
        "skipped": 1,
    }
    incoherent = copy.deepcopy(coherent)
    incoherent["numPassedTests"] = 2
    with pytest.raises(ValueError, match="incoherent|do not match"):
        ru._jest_style_counts(incoherent, "Vitest")


def test_a11y_route_contract_rejects_external_tricks_and_wrong_fragment(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    routes = project / "tests" / "_test-routes.txt"
    routes.parent.mkdir(parents=True)
    routes.write_text("/#/calendar|Calendar\n", encoding="utf-8")
    monkeypatch.delenv("TEST_SIGNIN_PATH", raising=False)
    contract, problems = ra._safe_route_contract(project, "http://localhost")
    assert problems == []
    assert ra._route_receipt_problems(contract, [{
        "route": "/#/calendar",
        "name": "Calendar",
        "final_url": "http://localhost/#/wrong",
        "http_status": 200,
        "violations": [],
    }])
    assert ra._route_receipt_problems(contract, [{
        "route": "/#/calendar",
        "name": "Calendar",
        "final_url": "http://localhost/#/calendar",
        "http_status": 302,
        "violations": [],
    }])

    monkeypatch.setenv("TEST_SIGNIN_PATH", "///evil.example")
    _contract, signin_problems = ra._safe_route_contract(project, "http://localhost")
    assert "TEST_SIGNIN_PATH must be root-relative" in signin_problems
    assert rp._loopback_url_problem("http://evil.example\\@127.0.0.1:8000")


@pytest.mark.parametrize(
    "module,artifact_name",
    [(ra, "violations.json"), (rc, "events.json")],
)
def test_scanner_runners_reject_stale_receipt_after_current_crash(
    tmp_path, monkeypatch, module, artifact_name
):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    (project / "tests").mkdir(parents=True)
    (project / "tests" / "_test-routes.txt").write_text(
        "/#/calendar|Calendar\n", encoding="utf-8"
    )
    evidence.mkdir(parents=True)
    (evidence / "plan.json").write_text(
        json.dumps({"change_class": "frontend-only"}), encoding="utf-8"
    )
    gate = evidence / module.GATE_NAME
    gate.mkdir()
    stale = gate / artifact_name
    stale.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(module, "_detect_runner", lambda _root: "py")
    if module is ra:
        monkeypatch.setattr(
            module,
            "check_tool",
            lambda *_args, **_kwargs: {
                "installed": True,
                "via": "axe-playwright-python",
            },
        )
    monkeypatch.setattr(
        module, "_resolve_base_url", lambda _root: "http://127.0.0.1:8765"
    )
    monkeypatch.setattr(module, "_playwright_env", lambda *_args: {})
    monkeypatch.setattr(
        module, "run_subprocess", lambda *_args, **_kwargs: (2, "", "crash")
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["runner", "--project-root", str(project), "--evidence-dir", str(evidence)],
    )

    assert module.main() == 1
    report = json.loads((gate / "report.json").read_text())
    assert report["status"] == "error"
    assert not stale.exists()


def test_a11y_templates_require_real_axe_array_and_js_serial_execution():
    py_template = (ra.TEMPLATES / "a11y-scanner-spec.py").read_text()
    ts_template = (ra.TEMPLATES / "a11y-scanner-spec.ts").read_text()
    assert "violations" in py_template and "isinstance" in py_template
    assert "Array.isArray(results.violations)" in ts_template
    assert "test.describe.configure({ mode: 'serial' })" in ts_template


def test_mutation_future_stage_skip_ignores_ambient_tool_installation(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    project.mkdir()
    evidence.mkdir()
    plan, contract = _canonical_classification(project, level_name="extreme")
    plan["change_class"] = "mixed"
    contract["signals"]["change_class"] = "mixed"
    lc.write_json(evidence / "plan.json", plan)
    lc.write_json(evidence / "level-contract.json", contract)
    monkeypatch.setattr(
        rm,
        "check_tool",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("future-stage skip must not probe mutation engines")
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_mutation",
            "--project-root",
            str(project),
            "--evidence-dir",
            str(evidence),
        ],
    )

    assert rm.main() == 0
    report = json.loads((evidence / "mutation" / "report.json").read_text())
    assert report["status"] == "skip"
    assert report["extra"]["thresholds"] == {
        "break": 80,
        "low": 60,
        "high": 80,
        "source": "level-contract.json",
        "contract_enforced_now": False,
        "planned_phase": 3,
    }


def test_every_auto_fix_gate_has_one_reachable_prompt_anchor():
    prompt_text = (
        SKILL_DIR / "references/fix-prompts.md"
    ).read_text(encoding="utf-8")
    headings = prompt_text.splitlines()
    auto_fix_gates = {
        gate for gate, mode in lc.FIX_MODE.items()
        if mode == lc.FIX_MODE_AUTO
    }

    assert auto_fix_gates
    for gate in auto_fix_gates:
        assert headings.count(f"## {gate}") == 1


def test_visual_nested_baseline_identity_is_preserved_on_approval(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "visual-review"
    actual = evidence / "visual" / "diffs" / "attempt-1" / "calendar-actual.png"
    actual.parent.mkdir(parents=True)
    actual.write_bytes(b"approved nested pixels")
    aggregate = {
        "status": "awaiting-human",
        "gates": {
            "visual": {
                "final_status": "awaiting-human",
                "attempts": [{
                    "attempt_n": 1,
                    "result": {
                        "extra": {
                            "diffs": [{
                                "baseline_name": "suite/calendar.png",
                                "actual_path": str(actual),
                            }]
                        },
                        "failures": [],
                    },
                }],
                "fix_history": [],
            }
        },
    }
    args = type(
        "Args",
        (),
        {"accept_baseline": True, "fix_anyway": False, "no_tag": True},
    )()
    monkeypatch.setattr(lc, "cascade_remaining", lambda *_args: lc.EXIT_PASS)
    _arm_visual_human_review(aggregate, evidence, project)

    assert lc._resolve_visual_human_review(args, aggregate, evidence, project) == 0
    assert (
        project
        / "tests"
        / "visual"
        / "__snapshots__"
        / "suite"
        / "calendar.png"
    ).read_bytes() == b"approved nested pixels"
    assert not (
        project / "tests" / "visual" / "__snapshots__" / "calendar.png"
    ).exists()


def test_visual_collector_maps_unique_artifact_to_nested_existing_baseline(tmp_path):
    artifact = tmp_path / "raw"
    gate = tmp_path / "evidence" / "visual"
    artifact.mkdir(parents=True)
    (artifact / "calendar-actual.png").write_bytes(b"actual")
    (artifact / "calendar-expected.png").write_bytes(b"expected")

    diffs = rv._collect_diffs(
        artifact,
        gate,
        1,
        existing_baselines={"suite/calendar.png"},
    )

    assert len(diffs) == 1
    assert diffs[0]["baseline_name"] == "suite/calendar.png"


def test_visual_approval_rechecks_staged_copy_against_reviewed_hash(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "visual-review"
    actual = evidence / "visual" / "diffs" / "attempt-1" / "calendar-actual.png"
    actual.parent.mkdir(parents=True)
    actual.write_bytes(b"reviewed pixels")
    aggregate = {
        "status": "awaiting-human",
        "gates": {
            "visual": {
                "final_status": "awaiting-human",
                "attempts": [{
                    "attempt_n": 1,
                    "result": {
                        "extra": {
                            "diffs": [{
                                "baseline_name": "calendar.png",
                                "actual_path": str(actual),
                            }]
                        },
                        "failures": [],
                    },
                }],
                "fix_history": [],
            }
        },
    }
    args = type(
        "Args",
        (),
        {"accept_baseline": True, "fix_anyway": False, "no_tag": True},
    )()
    _arm_visual_human_review(aggregate, evidence, project)
    real_copy = lc.shutil.copyfile

    def mutate_after_review(source, destination):
        if Path(source) == actual:
            actual.write_bytes(b"unreviewed pixels")
        return real_copy(source, destination)

    monkeypatch.setattr(lc.shutil, "copyfile", mutate_after_review)
    monkeypatch.setattr(
        lc,
        "cascade_remaining",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("hash-mismatched approval must not cascade")
        ),
    )
    monkeypatch.setattr(lc, "write_summary", lambda _evidence: None)

    assert lc._resolve_visual_human_review(args, aggregate, evidence, project) == 1
    destination = (
        project / "tests" / "visual" / "__snapshots__" / "calendar.png"
    )
    assert not destination.exists()
    history = aggregate["gates"]["visual"]["fix_history"][-1]
    assert history["status"] == "fail"
    assert "approved receipt hash" in history["skipped_promotions"][0]["reason"]


def test_visual_main_clean_run_reaches_generated_partition_without_name_error(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    spec = project / "tests" / "visual" / "test_calendar.py"
    spec.parent.mkdir(parents=True)
    spec.write_text(
        "def test_calendar(page):\n    stabilize(page)\n",
        encoding="utf-8",
    )
    evidence.mkdir()
    (evidence / "plan.json").write_text(
        json.dumps({"change_class": "frontend-only"}), encoding="utf-8"
    )
    monkeypatch.setattr(rv, "_detect_runner", lambda _root: "py")
    monkeypatch.setattr(rv, "which", lambda _name: "/test-bin/pytest")

    def clean_run(_args, **_kwargs):
        (evidence / "visual" / "visual.json").write_text(
            json.dumps({
                "tests": [{"nodeid": "visual::calendar", "outcome": "passed"}]
            }),
            encoding="utf-8",
        )
        return 0, "1 passed", ""

    monkeypatch.setattr(rv, "run_subprocess", clean_run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_visual", "--project-root", str(project), "--evidence-dir", str(evidence)],
    )

    assert rv.main() == 0
    report = json.loads((evidence / "visual" / "report.json").read_text())
    assert report["status"] == "pass"
    assert report["extra"].get("diffs", []) == []


@pytest.mark.parametrize(
    "runner,returncode,stdout",
    [
        ("ruff", 124, "timeout"),
        ("pyright", 2, "not-json"),
        ("eslint", 0, "{}"),
    ],
)
def test_static_structured_checkers_reject_timeout_or_malformed_output(
    tmp_path, monkeypatch, runner, returncode, stdout
):
    (tmp_path / "eslint.config.js").write_text("export default []\n", encoding="utf-8")
    monkeypatch.setattr(rs, "which", lambda _name: "/test-bin/tool")
    monkeypatch.setattr(
        rs,
        "run_subprocess",
        lambda *_args, **_kwargs: (returncode, stdout, "tool failed"),
    )

    result = {
        "ruff": rs.run_ruff,
        "pyright": rs.run_pyright,
        "eslint": rs.run_eslint,
    }[runner](["app.py" if runner != "eslint" else "app.js"], tmp_path)

    assert result["status"] == "error"
    assert result["raw_returncode"] == returncode


def test_static_mixed_language_cannot_hide_missing_js_checker(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    project.mkdir()
    evidence.mkdir()
    (project / "app.py").write_text("value = 1\n", encoding="utf-8")
    (project / "app.js").write_text("const value = 1;\n", encoding="utf-8")
    (evidence / "plan.json").write_text(json.dumps({
        "baseline": "HEAD",
        "repo_root": str(project),
        "gate_applicability": {"static": {"run": True, "skip_reason": None}},
        "stack": {"has_ts": False},
    }), encoding="utf-8")
    monkeypatch.setattr(
        rs, "_current_project_files", lambda *_args: ["app.py", "app.js"]
    )
    monkeypatch.setattr(
        rs,
        "run_pyright",
        lambda *_args: {
            "name": "pyright",
            "status": "pass",
            "summary": "0 type errors",
            "failures": [],
        },
    )
    monkeypatch.setattr(rs, "run_ruff", lambda *_args: None)
    monkeypatch.setattr(rs, "run_eslint", lambda *_args: None)
    monkeypatch.setattr(rs, "run_node_check", lambda *_args: None)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_static", "--project-root", str(project), "--evidence-dir", str(evidence)],
    )

    assert rs.main() == 1
    report = json.loads((evidence / "static" / "report.json").read_text())
    assert report["status"] == "error"
    assert "changed language(s): js" in report["summary"]


def test_security_git_scope_failure_is_terminal_and_incomplete(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    project.mkdir()
    evidence.mkdir()
    (evidence / "plan.json").write_text(
        json.dumps({"baseline": "HEAD", "files": ["app.py"]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(rsec.cd, "git_root", lambda **_kwargs: project)
    monkeypatch.setattr(
        rsec,
        "run_subprocess",
        lambda *_args, **_kwargs: (128, "", "fatal: scope unavailable"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_security", "--project-root", str(project), "--evidence-dir", str(evidence)],
    )

    assert rsec.main() == 1
    report = json.loads((evidence / "security" / "report.json").read_text())
    assert report["status"] == "error"
    assert report["extra"]["scope_complete"] is False
    assert "scope reconstruction failed" in report["summary"]


def test_mutation_rejects_stale_receipt_and_noncanonical_activation(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    gate = evidence / "mutation"
    project.mkdir()
    gate.mkdir(parents=True)
    stale = gate / "stryker.json"
    stale.write_text(json.dumps({
        "files": {"app.js": {"mutants": [{"status": "Killed"}]}}
    }), encoding="utf-8")
    monkeypatch.setattr(rm, "which", lambda _name: "/test-bin/npx")
    monkeypatch.setattr(
        rm,
        "run_subprocess",
        lambda *_args, **_kwargs: (2, "", "current invocation crashed"),
    )
    stale_result = rm._run_stryker(["app.js"], project, gate, 70)
    assert stale_result["status"] == "error"
    assert not stale.exists()

    (project / "app.py").write_text("value = 1\n", encoding="utf-8")
    plan, contract = _canonical_classification(project, level_name="heavy")
    mutation_stage = next(
        stage for stage in contract["required_stages"]
        if stage["stage"] == "mutation"
    )
    mutation_stage["enforced_now"] = True
    mutation_stage["planned_phase"] = None
    lc.write_json(evidence / "plan.json", plan)
    lc.write_json(evidence / "level-contract.json", contract)
    unit_dir = evidence / "unit"
    unit_dir.mkdir()
    (unit_dir / "report.json").write_text(
        json.dumps({"status": "pass"}), encoding="utf-8"
    )
    monkeypatch.setattr(rm, "_current_project_files", lambda *_args: ["app.py"])
    monkeypatch.setattr(
        rm, "check_tool", lambda *_args, **_kwargs: {"installed": True}
    )
    monkeypatch.setattr(
        rm,
        "_run_mutmut",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("noncanonical activation must not launch mutmut")
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_mutation", "--project-root", str(project), "--evidence-dir", str(evidence)],
    )

    assert rm.main() == 1
    report = json.loads((gate / "report.json").read_text())
    assert report["status"] == "error"
    assert "non-canonical required stage set" in report["summary"]


def test_configless_js_playwright_suite_runs_from_main(tmp_path, monkeypatch):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    spec = project / "tests" / "calendar.spec.ts"
    spec.parent.mkdir(parents=True)
    spec.write_text("test('calendar', async () => {});\n", encoding="utf-8")
    evidence.mkdir()
    (evidence / "plan.json").write_text(json.dumps({
        "gate_applicability": {"playwright": {"run": True, "skip_reason": None}},
    }), encoding="utf-8")
    monkeypatch.setenv("BASE_URL", "")
    monkeypatch.setattr(rp, "which", lambda name: "/test-bin/npx" if name == "npx" else None)

    def run_js(_args, **kwargs):
        Path(kwargs["env"]["PLAYWRIGHT_JSON_OUTPUT_NAME"]).write_text(json.dumps({
            "suites": [{
                "specs": [{
                    "title": "calendar",
                    "tests": [{"results": [{"status": "passed"}]}],
                }]
            }]
        }), encoding="utf-8")
        return 0, "", ""

    monkeypatch.setattr(rp, "run_subprocess", run_js)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_playwright", "--project-root", str(project), "--evidence-dir", str(evidence)],
    )

    assert rp.main() == 0
    report = json.loads((evidence / "playwright" / "report.json").read_text())
    assert report["status"] == "pass"
    assert report["extra"]["executed_nodes"] == 1


def test_mixed_playwright_stack_blocks_when_detected_js_runner_is_missing(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    e2e = project / "tests" / "e2e"
    e2e.mkdir(parents=True)
    (e2e / "browser.spec.ts").write_text(
        "test('browser', async () => {});\n", encoding="utf-8"
    )
    (e2e / "test_browser.py").write_text(
        "from playwright.sync_api import Page\ndef test_browser(page): assert page\n",
        encoding="utf-8",
    )
    evidence.mkdir()
    (evidence / "plan.json").write_text(json.dumps({
        "gate_applicability": {"playwright": {"run": True, "skip_reason": None}},
    }), encoding="utf-8")
    monkeypatch.setenv("BASE_URL", "")
    monkeypatch.setattr(rp, "has_pytest_playwright_config", lambda _root: True)
    monkeypatch.setattr(
        rp, "which", lambda name: None if name == "npx" else "/test-bin/pytest"
    )

    def run_python(args, **_kwargs):
        output = next(
            str(arg).split("=", 1)[1]
            for arg in args
            if str(arg).startswith("--json-report-file=")
        )
        Path(output).write_text(json.dumps({
            "tests": [{"nodeid": "test_browser.py::test_browser", "outcome": "passed"}],
        }), encoding="utf-8")
        return 0, "1 passed", ""

    monkeypatch.setattr(rp, "run_subprocess", run_python)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_playwright", "--project-root", str(project), "--evidence-dir", str(evidence)],
    )

    assert rp.main() == 1
    report = json.loads((evidence / "playwright" / "report.json").read_text())
    assert report["status"] == "error"
    assert "npx is not on PATH" in report["summary"]


def test_mixed_unit_stack_blocks_detected_js_tests_without_runner(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    tests = project / "tests"
    tests.mkdir(parents=True)
    (tests / "test_python.py").write_text("def test_python(): assert True\n", encoding="utf-8")
    (tests / "math.test.js").write_text("test('math', () => {});\n", encoding="utf-8")
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    evidence.mkdir()
    (evidence / "plan.json").write_text(json.dumps({
        "gate_applicability": {"unit": {"run": True, "skip_reason": None}},
        "stack": {"has_python": True, "has_js": True, "has_ts": False},
    }), encoding="utf-8")
    monkeypatch.setattr(
        ru,
        "run_pytest",
        lambda *_args: {
            "name": "pytest",
            "status": "pass",
            "summary": "1 passed, 0 failed",
            "failures": [],
            "executed": 1,
            "passed": 1,
            "failed": 0,
            "errors": 0,
            "skipped": 0,
        },
    )
    monkeypatch.setattr(ru, "detect_js_runner", lambda _root: None)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_unit", "--project-root", str(project), "--evidence-dir", str(evidence)],
    )

    assert ru.main() == 1
    report = json.loads((evidence / "unit" / "report.json").read_text())
    assert report["status"] == "error"
    assert "JS unit test files were detected" in report["summary"]


def test_visual_post_replace_verification_exception_rolls_back_baseline(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "visual-review"
    actual = evidence / "visual" / "diffs" / "attempt-1" / "calendar-actual.png"
    destination = project / "tests" / "visual" / "__snapshots__" / "calendar.png"
    actual.parent.mkdir(parents=True)
    destination.parent.mkdir(parents=True)
    actual.write_bytes(b"approved")
    destination.write_bytes(b"original")
    aggregate = {
        "status": "awaiting-human",
        "gates": {
            "visual": {
                "final_status": "awaiting-human",
                "attempts": [{
                    "attempt_n": 1,
                    "result": {
                        "extra": {"diffs": [{
                            "baseline_name": "calendar.png",
                            "actual_path": str(actual),
                        }]},
                        "failures": [],
                    },
                }],
                "fix_history": [],
            }
        },
    }
    args = type(
        "Args", (), {"accept_baseline": True, "fix_anyway": False, "no_tag": True}
    )()
    _arm_visual_human_review(aggregate, evidence, project)
    real_hash = lc._file_sha256
    actual_reads = 0

    def fail_second_actual_read(path):
        nonlocal actual_reads
        if Path(path) == actual:
            actual_reads += 1
            if actual_reads >= 2:
                raise OSError("approved artifact disappeared after replace")
        return real_hash(path)

    monkeypatch.setattr(lc, "_file_sha256", fail_second_actual_read)
    monkeypatch.setattr(lc, "write_summary", lambda _evidence: None)
    monkeypatch.setattr(
        lc,
        "cascade_remaining",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("verification failure must not cascade")
        ),
    )

    assert lc._resolve_visual_human_review(args, aggregate, evidence, project) == 1
    assert destination.read_bytes() == b"original"
    history = aggregate["gates"]["visual"]["fix_history"][-1]
    assert history["status"] == "fail"
    assert history["rolled_back_count"] == 1


def test_visual_baseline_destination_rejects_symlinked_snapshot_parent(tmp_path):
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    outside.mkdir()
    (project / "tests").mkdir(parents=True)
    (project / "tests" / "visual").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="root component is unsafe"):
        lc.visual_baseline_destination(project, "calendar.png")


def test_repeated_visual_failure_without_archived_pixels_stays_fixable(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    spec = project / "tests" / "visual" / "test_layout.py"
    spec.parent.mkdir(parents=True)
    spec.write_text(
        "def test_layout(page):\n    stabilize(page)\n",
        encoding="utf-8",
    )
    evidence.mkdir()
    (evidence / "plan.json").write_text(
        json.dumps({"change_class": "frontend-only"}), encoding="utf-8"
    )
    monkeypatch.setattr(rv, "_detect_runner", lambda _root: "py")
    monkeypatch.setattr(rv, "which", lambda _name: "/test-bin/pytest")

    def fail_without_png(_args, **_kwargs):
        (evidence / "visual" / "visual.json").write_text(json.dumps({
            "tests": [{
                "nodeid": "visual::layout",
                "outcome": "failed",
                "call": {"longrepr": "assert control_width >= 44"},
            }]
        }), encoding="utf-8")
        return 1, "1 failed", ""

    monkeypatch.setattr(rv, "run_subprocess", fail_without_png)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_visual", "--project-root", str(project), "--evidence-dir", str(evidence)],
    )
    assert rv.main() == 1
    first = json.loads((evidence / "visual" / "report.json").read_text())
    signature = first["failures"][0]["signature"]
    (evidence / "report.json").write_text(json.dumps({
        "run_id": evidence.name,
        "gates": {"visual": {
            "signatures_seen": [signature],
            "attempts": [{"attempt_n": 1, "result": first}],
        }},
    }), encoding="utf-8")

    assert rv.main() == 1
    second = json.loads((evidence / "visual" / "report.json").read_text())
    assert second["status"] == "fail"
    assert second["extra"]["human_review_required"] is False
    assert second["extra"]["diffs"] == []
    assert not (evidence / "visual" / "human-review.json").exists()


def test_visual_approval_rejects_existing_destination_symlink_without_touching_target(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "visual-review"
    actual = evidence / "visual" / "diffs" / "attempt-1" / "calendar-actual.png"
    actual.parent.mkdir(parents=True)
    actual.write_bytes(b"approved")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"must remain")
    destination = project / "tests" / "visual" / "__snapshots__" / "calendar.png"
    destination.parent.mkdir(parents=True)
    destination.symlink_to(outside)
    aggregate = {
        "status": "awaiting-human",
        "gates": {"visual": {
            "final_status": "awaiting-human",
            "attempts": [{
                "attempt_n": 1,
                "result": {
                    "extra": {"diffs": [{
                        "baseline_name": "calendar.png",
                        "actual_path": str(actual),
                    }]},
                    "failures": [],
                },
            }],
            "fix_history": [],
        }},
    }
    args = type(
        "Args", (), {"accept_baseline": True, "fix_anyway": False, "no_tag": True}
    )()
    _arm_visual_human_review(aggregate, evidence, project)
    monkeypatch.setattr(lc, "write_summary", lambda _evidence: None)
    monkeypatch.setattr(
        lc,
        "cascade_remaining",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("unsafe destination must not cascade")
        ),
    )

    assert lc._resolve_visual_human_review(args, aggregate, evidence, project) == 1
    assert destination.is_symlink()
    assert outside.read_bytes() == b"must remain"


def test_full_pass_stops_on_first_gate_error_without_later_fix_request(
    tmp_path, monkeypatch
):
    _trust_classification(monkeypatch)
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "terminal-error"
    project.mkdir()
    evidence.mkdir(parents=True)
    (evidence / "plan.json").write_text(json.dumps({
        "change_class": "mixed",
        "files": ["source.py"],
    }), encoding="utf-8")
    calls: list[str] = []

    def gate_result(gate, *_args):
        calls.append(gate)
        if gate == "static":
            return {
                "status": "error", "summary": "checker crashed",
                "failures": [], "duration_s": 0,
            }
        return {
            "status": "fail", "summary": "ordinary failure",
            "failures": [{"signature": "unit:later"}], "duration_s": 0,
        }

    monkeypatch.setattr(lc, "run_subprocess", lambda *_args, **_kwargs: (0, "", ""))
    monkeypatch.setattr(lc, "load_enforced_set", lambda _evidence: set())
    monkeypatch.setattr(lc, "_load_contract", lambda _evidence: {})
    monkeypatch.setattr(lc, "tree_fingerprint", lambda _root: "tree")
    monkeypatch.setattr(lc, "run_gate", gate_result)
    monkeypatch.setattr(lc, "write_aggregated", lambda *_args: None)
    monkeypatch.setattr(lc, "write_attestation", lambda *_args: None)
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(lc, "confirmation_sweep_ok", lambda *_args: (True, []))
    monkeypatch.setattr(
        lc,
        "write_fix_request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("a later failure must not mask a prior gate error")
        ),
    )
    args = type("Args", (), {
        "project_root": str(project),
        "gates": "static,unit",
        "run_id": "terminal-error",
        "no_fix": False,
        "base": None,
        "no_tag": True,
    })()

    assert lc.mode_full_pass(args) == lc.EXIT_FAIL
    assert calls == ["static"]


def test_cascade_stops_on_first_gate_error_without_later_fix_request(
    tmp_path, monkeypatch
):
    _trust_classification(monkeypatch)
    calls: list[str] = []
    gates = {
        gate: {
            "attempts": [], "signatures_seen": [],
            "final_status": "pass", "fix_history": [],
        }
        for gate in lc.ALL_GATES
    }
    gates["unit"]["final_status"] = None
    gates["security"]["final_status"] = None
    aggregate = {
        "run_id": "cascade-error",
        "status": "in-progress",
        "plan": {},
        "initial_tree_sha256": "tree",
        "confirmation_sweep": {
            "required": False, "generation": 0, "status": "not-required",
            "required_gates": [], "gate_receipts": {}, "problems": [],
        },
        "gates": gates,
    }

    def gate_result(gate, *_args):
        calls.append(gate)
        if gate == "unit":
            return {
                "status": "error", "summary": "runner error",
                "failures": [], "duration_s": 0,
            }
        return {
            "status": "fail", "summary": "later failure",
            "failures": [{"signature": "security:later"}], "duration_s": 0,
        }

    monkeypatch.setattr(lc, "load_enforced_set", lambda _evidence: set())
    monkeypatch.setattr(lc, "enforce", lambda _gate, result, _enforced: result)
    monkeypatch.setattr(lc, "run_gate", gate_result)
    monkeypatch.setattr(lc, "record_confirmation_receipt", lambda *_args: None)
    monkeypatch.setattr(lc, "write_aggregated", lambda *_args: None)
    monkeypatch.setattr(lc, "write_attestation", lambda *_args: None)
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(lc, "confirmation_sweep_ok", lambda *_args: (True, []))
    monkeypatch.setattr(
        lc,
        "write_fix_request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("cascade must not reach a later fixer after an error")
        ),
    )
    args = type("Args", (), {"no_tag": True})()

    assert lc.cascade_remaining(aggregate, tmp_path, tmp_path, args) == lc.EXIT_FAIL
    assert calls == ["unit"]
    assert aggregate["gates"]["unit"]["final_status"] == "error"
    assert aggregate["gates"]["security"]["final_status"] is None


def test_retry_circuit_breaker_is_terminal_before_any_later_gate_or_fixer(
    tmp_path, monkeypatch
):
    _trust_classification(monkeypatch)
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "breaker-run"
    evidence.mkdir(parents=True)
    failure = {
        "status": "fail", "summary": "same failure",
        "failures": [{"signature": "unit:same"}], "duration_s": 0,
    }
    aggregate = {
        "run_id": "breaker-run",
        "project_root": str(project.resolve()),
        "evidence_dir": str(evidence),
        "status": "in-progress",
        "plan": {},
        "initial_tree_sha256": "tree",
        "confirmation_sweep": {
            "required": False, "generation": 0, "status": "not-required",
            "required_gates": [], "gate_receipts": {}, "problems": [],
        },
        "gates": {
            "unit": {
                "attempts": [
                    {"attempt_n": 1, "result": copy.deepcopy(failure)},
                    {"attempt_n": 2, "result": copy.deepcopy(failure)},
                ],
                "signatures_seen": ["unit:same", "unit:same"],
                "final_status": None,
                "fix_history": [],
            },
            "security": {
                "attempts": [], "signatures_seen": [],
                "final_status": None, "fix_history": [],
            },
        },
    }
    (evidence / "report.json").write_text(
        json.dumps(aggregate), encoding="utf-8"
    )
    request_dir = evidence / "unit"
    request_dir.mkdir()
    (request_dir / "fix-request.json").write_text(
        json.dumps({
            "run_id": "breaker-run",
            "gate": "unit",
            "attempt_n": 2,
            "project_root": str(project.resolve()),
            "evidence_dir": str(evidence),
        }),
        encoding="utf-8",
    )
    calls: list[str] = []

    def third_failure(gate, *_args):
        calls.append(gate)
        return copy.deepcopy(failure)

    monkeypatch.setattr(lc, "tree_fingerprint", lambda _root: "tree")
    monkeypatch.setattr(lc, "load_enforced_set", lambda _evidence: set())
    monkeypatch.setattr(lc, "run_gate", third_failure)
    monkeypatch.setattr(lc, "record_confirmation_receipt", lambda *_args: None)
    monkeypatch.setattr(lc, "write_aggregated", lambda *_args: None)
    monkeypatch.setattr(lc, "write_attestation", lambda *_args: None)
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(lc, "confirmation_sweep_ok", lambda *_args: (True, []))
    monkeypatch.setattr(
        lc,
        "cascade_remaining",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("a circuit breaker must never cascade")
        ),
    )
    monkeypatch.setattr(
        lc,
        "write_fix_request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("a circuit breaker must never write another fixer request")
        ),
    )
    args = type("Args", (), {
        "run_id": "breaker-run",
        "gate": "unit",
        "project_root": str(project),
        "accept_baseline": False,
        "fix_anyway": False,
        "fix_report_file": None,
        "no_tag": True,
    })()

    assert lc.mode_retry(args) == lc.EXIT_FAIL
    assert calls == ["unit"]


def test_breaker_counts_distinct_attempts_and_only_current_signatures():
    aggregate = {"gates": {}}
    duplicate = {
        "status": "fail",
        "failures": [
            {"signature": "unit:same"},
            {"signature": "unit:same"},
        ],
    }

    lc.record_attempt(aggregate, "unit", copy.deepcopy(duplicate))
    assert aggregate["gates"]["unit"]["signatures_seen"] == ["unit:same"]
    assert lc.signature_counts(aggregate, "unit") == {"unit:same": 1}
    assert lc.breaker_signatures(aggregate, "unit", duplicate) == []

    lc.record_attempt(aggregate, "unit", {
        "status": "fail", "failures": [{"signature": "unit:same"}],
    })
    lc.record_attempt(aggregate, "unit", {
        "status": "fail", "failures": [{"signature": "unit:same"}],
    })
    assert lc.signature_counts(aggregate, "unit") == {"unit:same": 3}
    assert lc.breaker_signatures(
        aggregate,
        "unit",
        {"status": "fail", "failures": [{"signature": "unit:new"}]},
    ) == []
    assert lc.breaker_signatures(aggregate, "unit", duplicate) == ["unit:same"]


def test_fix_request_history_deduplicates_current_attempt_signatures(
    tmp_path, monkeypatch
):
    duplicate = {
        "status": "fail",
        "failures": [
            {"signature": "unit:same"},
            {"signature": "unit:same"},
        ],
    }
    aggregate = {
        "run_id": "history-run",
        "plan": {"change_class": "backend-only", "files": ["app.py"]},
        "gates": {},
    }
    lc.record_attempt(aggregate, "unit", copy.deepcopy(duplicate))
    lc.record_attempt(aggregate, "unit", copy.deepcopy(duplicate))
    captured: dict = {}

    def fake_request(**kwargs):
        captured.update(kwargs)
        return kwargs

    monkeypatch.setattr(lc, "build_fix_request", fake_request)
    path = lc.write_fix_request(
        aggregate,
        gate="unit",
        project_root=tmp_path,
        evidence=tmp_path,
        attempt_n=2,
        failures=duplicate["failures"],
    )

    assert path.is_file()
    assert captured["previous_attempt_signatures"] == ["unit:same"]


def test_confirmation_cascade_third_strike_is_immediately_terminal(
    tmp_path, monkeypatch
):
    _trust_classification(monkeypatch)
    failure = {
        "status": "fail", "summary": "same failure", "duration_s": 0,
        "failures": [{"signature": "static:same"}],
    }
    aggregate = {
        "run_id": "cascade-breaker",
        "status": "in-progress",
        "plan": {},
        "requested_gates": ["static", "unit"],
        "initial_tree_sha256": "tree",
        "confirmation_sweep": {
            "required": True,
            "generation": 2,
            "status": "in-progress",
            "tree_sha256": "tree",
            "required_gates": ["static", "unit"],
            "gate_receipts": {},
            "problems": [],
        },
        "gates": {
            "static": {
                "attempts": [
                    {"attempt_n": 1, "result": copy.deepcopy(failure)},
                    {"attempt_n": 2, "result": copy.deepcopy(failure)},
                ],
                "signatures_seen": ["static:same", "static:same"],
                "final_status": None,
                "fix_history": [],
            },
            "unit": {
                "attempts": [], "signatures_seen": [],
                "final_status": None, "fix_history": [],
            },
        },
    }
    calls: list[str] = []

    def gate_result(gate, *_args):
        calls.append(gate)
        return copy.deepcopy(failure)

    monkeypatch.setattr(lc, "load_enforced_set", lambda _evidence: set())
    monkeypatch.setattr(lc, "run_gate", gate_result)
    monkeypatch.setattr(lc, "record_confirmation_receipt", lambda *_args: None)
    monkeypatch.setattr(lc, "write_aggregated", lambda *_args: None)
    monkeypatch.setattr(lc, "write_attestation", lambda *_args: None)
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(lc, "confirmation_sweep_ok", lambda *_args: (True, []))
    monkeypatch.setattr(
        lc,
        "write_fix_request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("third cascade strike must not write a fixer request")
        ),
    )

    args = type("Args", (), {"no_tag": True})()
    assert lc.cascade_remaining(aggregate, tmp_path, tmp_path, args) == lc.EXIT_FAIL
    assert calls == ["static"]
    assert aggregate["gates"]["static"]["final_status"] == "circuit-broken"


def test_cascade_preserves_persisted_requested_subset_and_order(
    tmp_path, monkeypatch
):
    _trust_classification(monkeypatch)
    aggregate = {
        "run_id": "subset",
        "status": "in-progress",
        "plan": {},
        "requested_gates": ["unit", "static"],
        "initial_tree_sha256": "tree",
        "confirmation_sweep": {
            "required": False, "generation": 0, "status": "not-required",
            "required_gates": [], "gate_receipts": {}, "problems": [],
        },
        "gates": {
            "unit": {
                "attempts": [], "signatures_seen": [],
                "final_status": "pass", "fix_history": [],
            },
            "static": {
                "attempts": [], "signatures_seen": [],
                "final_status": None, "fix_history": [],
            },
            "security": {
                "attempts": [], "signatures_seen": [],
                "final_status": None, "fix_history": [],
            },
        },
    }
    calls: list[str] = []

    def gate_result(gate, *_args):
        calls.append(gate)
        return {
            "status": "pass", "summary": "ok", "duration_s": 0,
            "failures": [],
        }

    monkeypatch.setattr(lc, "load_enforced_set", lambda _evidence: set())
    monkeypatch.setattr(lc, "enforce", lambda _gate, result, _enforced: result)
    monkeypatch.setattr(lc, "run_gate", gate_result)
    monkeypatch.setattr(lc, "record_confirmation_receipt", lambda *_args: None)
    monkeypatch.setattr(lc, "write_aggregated", lambda *_args: None)
    monkeypatch.setattr(lc, "write_attestation", lambda *_args: None)
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(lc, "confirmation_sweep_ok", lambda *_args: (True, []))

    args = type("Args", (), {"no_tag": True})()
    assert lc.cascade_remaining(aggregate, tmp_path, tmp_path, args) == lc.EXIT_PASS
    assert calls == ["static"]
    assert aggregate["gates"]["security"]["final_status"] is None


@pytest.mark.parametrize(
    ("status", "final_status", "latest_status"),
    [
        ("pass", "pass", "pass"),
        ("fail", "error", "error"),
        ("fail", "circuit-broken", "fail"),
        ("failed-requires-independent-reauthoring", "fail", "fail"),
        ("awaiting-human", "awaiting-human", "awaiting-human"),
    ],
)
def test_ordinary_retry_refuses_terminal_state_without_mutation(
    tmp_path, monkeypatch, status, final_status, latest_status
):
    _trust_classification(monkeypatch)
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "terminal"
    request_dir = evidence / "unit"
    request_dir.mkdir(parents=True)
    aggregate = {
        "run_id": "terminal",
        "status": status,
        "requested_gates": ["unit"],
        "gates": {"unit": {
            "attempts": [{
                "attempt_n": 1,
                "result": {
                    "status": latest_status,
                    "failures": [{"signature": "unit:x"}],
                },
            }],
            "signatures_seen": ["unit:x"],
            "final_status": final_status,
            "fix_history": [],
        }},
    }
    report = evidence / "report.json"
    report.write_text(json.dumps(aggregate, sort_keys=True), encoding="utf-8")
    (request_dir / "fix-request.json").write_text(json.dumps({
        "run_id": "terminal", "gate": "unit", "attempt_n": 1,
    }), encoding="utf-8")
    original = report.read_bytes()
    monkeypatch.setattr(
        lc,
        "run_gate",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("terminal aggregate must not execute a gate")
        ),
    )
    args = type("Args", (), {
        "run_id": "terminal", "gate": "unit",
        "project_root": str(project), "accept_baseline": False,
        "fix_anyway": False, "fix_report_file": None, "no_tag": True,
    })()

    assert lc.mode_retry(args) == 2
    assert report.read_bytes() == original


@pytest.mark.parametrize(
    "requested",
    [[], ["unit", "unit"], ["not-a-gate"], ["static"]],
)
def test_retry_refuses_invalid_or_out_of_scope_persisted_gate_set(
    tmp_path, monkeypatch, requested
):
    _trust_classification(monkeypatch)
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "bad-scope"
    request_dir = evidence / "unit"
    request_dir.mkdir(parents=True)
    aggregate = {
        "run_id": "bad-scope",
        "status": "in-progress",
        "requested_gates": requested,
        "gates": {"unit": {
            "attempts": [{
                "attempt_n": 1,
                "result": {
                    "status": "fail",
                    "failures": [{"signature": "unit:x"}],
                },
            }],
            "signatures_seen": ["unit:x"],
            "final_status": None,
            "fix_history": [],
        }},
    }
    (evidence / "report.json").write_text(json.dumps(aggregate), encoding="utf-8")
    (request_dir / "fix-request.json").write_text(json.dumps({
        "run_id": "bad-scope", "gate": "unit", "attempt_n": 1,
    }), encoding="utf-8")
    monkeypatch.setattr(
        lc,
        "run_gate",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("invalid persisted scope must fail before execution")
        ),
    )
    args = type("Args", (), {
        "run_id": "bad-scope", "gate": "unit",
        "project_root": str(project), "accept_baseline": False,
        "fix_anyway": False, "fix_report_file": None, "no_tag": True,
    })()

    assert lc.mode_retry(args) == 2


def test_no_fix_visual_human_review_is_noninteractive_exit_one(
    tmp_path, monkeypatch
):
    _trust_classification(monkeypatch)
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "ci-visual"
    evidence.mkdir(parents=True)
    (evidence / "plan.json").write_text(json.dumps({
        "change_class": "frontend-only", "files": ["app.js"],
    }), encoding="utf-8")
    writes: list[dict] = []
    monkeypatch.setattr(lc, "make_evidence_dir", lambda *_args: evidence)
    monkeypatch.setattr(lc, "run_subprocess", lambda *_args, **_kwargs: (0, "", ""))
    monkeypatch.setattr(lc, "load_enforced_set", lambda _evidence: set())
    monkeypatch.setattr(lc, "_load_contract", lambda _evidence: {})
    monkeypatch.setattr(lc, "tree_fingerprint", lambda _root: "tree")
    monkeypatch.setattr(lc, "run_gate", lambda *_args: {
        "status": "awaiting-human", "canonical_status": "fail",
        "summary": "new baseline needs review", "duration_s": 0,
        "failures": [{"signature": "visual:new"}],
    })
    monkeypatch.setattr(lc, "write_aggregated", lambda agg, *_args: writes.append(copy.deepcopy(agg)))
    monkeypatch.setattr(lc, "write_attestation", lambda *_args: None)
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(lc, "confirmation_sweep_ok", lambda *_args: (True, []))
    monkeypatch.setattr(
        lc,
        "write_fix_request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("--no-fix must not write a fixer request")
        ),
    )
    args = type("Args", (), {
        "project_root": str(project), "gates": "visual",
        "run_id": "ci-visual", "no_fix": True,
        "base": None, "no_tag": True,
    })()

    assert lc.mode_full_pass(args) == lc.EXIT_FAIL
    assert writes[-1]["status"] == "fail"
    assert writes[-1]["gates"]["visual"]["final_status"] == "awaiting-human"


@pytest.mark.parametrize("gate_arg", ["", "unit,unit"])
def test_full_pass_rejects_empty_or_duplicate_gate_request(
    tmp_path, gate_arg
):
    args = type("Args", (), {
        "project_root": str(tmp_path), "gates": gate_arg,
        "run_id": None, "no_fix": False, "base": None, "no_tag": True,
    })()
    assert lc.mode_full_pass(args) == 2


def test_quick_contract_without_mutation_stage_is_legitimate_skip(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    project.mkdir()
    evidence.mkdir()
    plan, contract = _canonical_classification(project, level_name="quick")
    plan.update({"change_class": "backend-only", "files": ["tiny.py"]})
    contract["signals"].update({
        "change_class": "backend-only", "n_files": 1, "n_lines": 1,
    })
    lc.write_json(evidence / "plan.json", plan)
    lc.write_json(evidence / "level-contract.json", contract)
    monkeypatch.setattr(
        rm,
        "check_tool",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("quick not-required mutation must not probe engines")
        ),
    )
    monkeypatch.setattr(sys, "argv", [
        "run_mutation", "--project-root", str(project),
        "--evidence-dir", str(evidence),
    ])

    assert rm.main() == 0
    report = json.loads((evidence / "mutation" / "report.json").read_text())
    assert report["status"] == "skip"
    assert report["extra"]["thresholds"]["source"] == "level-contract.json:not-required"


def test_applicable_medium_contract_missing_mutation_stage_is_error(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    project.mkdir()
    evidence.mkdir()
    plan, contract = _canonical_classification(project, level_name="medium")
    contract["required_stages"] = [
        stage for stage in contract["required_stages"]
        if stage["stage"] != "mutation"
    ]
    lc.write_json(evidence / "plan.json", plan)
    lc.write_json(evidence / "level-contract.json", contract)
    monkeypatch.setattr(sys, "argv", [
        "run_mutation", "--project-root", str(project),
        "--evidence-dir", str(evidence),
    ])

    assert rm.main() == 1
    report = json.loads((evidence / "mutation" / "report.json").read_text())
    assert report["status"] == "error"
    assert "non-canonical required stage set" in report["summary"]


def test_mutation_runner_rejects_missing_contract(tmp_path, monkeypatch):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    project.mkdir()
    evidence.mkdir()
    lc.write_json(
        evidence / "plan.json",
        {"change_class": "backend-only", "files": ["app.py"]},
    )
    monkeypatch.setattr(sys, "argv", [
        "run_mutation", "--project-root", str(project),
        "--evidence-dir", str(evidence),
    ])

    assert rm.main() == 1
    report = json.loads((evidence / "mutation" / "report.json").read_text())
    assert report["status"] == "error"
    assert "level contract is missing" in report["summary"]


@pytest.mark.parametrize("mutation", ["threshold", "stage-shape", "planned-phase"])
def test_mutation_runner_rejects_noncanonical_medium_contract(
    tmp_path, monkeypatch, mutation
):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    project.mkdir()
    evidence.mkdir()
    plan, contract = _canonical_classification(project, level_name="medium")
    mutation_stage = next(
        stage for stage in contract["required_stages"]
        if stage["stage"] == "mutation"
    )
    if mutation == "threshold":
        mutation_stage["threshold"] = 1
    elif mutation == "stage-shape":
        mutation_stage["unexpected"] = True
    else:
        mutation_stage["planned_phase"] = 99
    lc.write_json(evidence / "plan.json", plan)
    lc.write_json(evidence / "level-contract.json", contract)
    monkeypatch.setattr(sys, "argv", [
        "run_mutation", "--project-root", str(project),
        "--evidence-dir", str(evidence),
    ])

    assert rm.main() == 1
    report = json.loads((evidence / "mutation" / "report.json").read_text())
    assert report["status"] == "error"
    assert "non-canonical required stage set" in report["summary"]


@pytest.mark.parametrize(
    "mutation",
    [
        "boolean-version",
        "reason-level",
        "danger-key",
        "danger-paths",
        "unsorted-derived-paths",
        "change-class",
        "required-stage",
        "budget",
        "seal",
        "linkage",
    ],
)
def test_level_contract_validator_rejects_noncanonical_shape(
    tmp_path, mutation
):
    plan, contract = _canonical_classification(tmp_path, level_name="medium")
    if mutation == "boolean-version":
        contract["version"] = True
    elif mutation == "reason-level":
        contract["reasons"] = [{"level": "quick", "why": "forged floor"}]
        contract["floor_reason"] = "forged floor"
    elif mutation == "danger-key":
        contract["signals"]["danger_evidence"] = {"unknown": ["app.py"]}
        contract["signals"]["danger_classes"] = ["unknown"]
    elif mutation == "danger-paths":
        contract["signals"]["danger_evidence"] = {
            "security": ["z.py", "z.py"]
        }
        contract["signals"]["danger_classes"] = ["security"]
    elif mutation == "unsorted-derived-paths":
        contract["signals"]["extreme_dirs"] = ["z.py", "a.py"]
    elif mutation == "change-class":
        contract["signals"]["change_class"] = "invented"
    elif mutation == "required-stage":
        contract["required_stages"][0]["enforced_now"] = False
    elif mutation == "budget":
        contract["budget"] = {"wall_clock_s": 1, "max_cycles": 1}
    elif mutation == "seal":
        contract["seal"] = "0" * 64
    else:
        contract["baseline"] = "another-base"

    with pytest.raises(ValueError):
        lc.validate_level_contract(contract, plan)


@pytest.mark.parametrize("artifact", ["plan", "contract"])
def test_bound_classification_rejects_post_init_byte_tamper(tmp_path, artifact):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    project.mkdir()
    aggregate: dict = {}
    _bind_classification(aggregate, evidence, project, level_name="medium")

    assert lc.validate_bound_classification(aggregate, evidence, project)["level"] == "medium"
    path = evidence / ("plan.json" if artifact == "plan" else "level-contract.json")
    path.write_bytes(path.read_bytes() + b"\n")

    with pytest.raises(ValueError, match="hash changed|identity changed"):
        lc.validate_bound_classification(aggregate, evidence, project)


def test_retry_contract_tamper_is_terminal_before_request_or_gate(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "contract-tamper"
    aggregate = {
        "run_id": "contract-tamper",
        "status": "in-progress",
        "requested_gates": ["unit"],
        "gates": {"unit": {
            "attempts": [{
                "attempt_n": 1,
                "result": {
                    "status": "fail",
                    "failures": [{"signature": "unit:x"}],
                },
            }],
            "signatures_seen": ["unit:x"],
            "final_status": None,
            "fix_history": [],
        }},
    }
    _bind_classification(aggregate, evidence, project, level_name="medium")
    lc.write_json(evidence / "report.json", aggregate)
    (evidence / "level-contract.json").write_bytes(
        (evidence / "level-contract.json").read_bytes() + b"\n"
    )
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(
        lc,
        "run_gate",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("tampered classification must stop before gate execution")
        ),
    )
    args = type("Args", (), {
        "run_id": "contract-tamper", "gate": "unit",
        "project_root": str(project), "accept_baseline": False,
        "fix_anyway": False, "fix_report_file": None, "no_tag": True,
    })()

    assert lc.mode_retry(args) == lc.EXIT_FAIL
    terminal = json.loads((evidence / "report.json").read_text())
    assert terminal["status"] == "fail"
    assert terminal["terminal_failure"]["gate"] == "controller"
    assert "classification contract invalid" in terminal["terminal_failure"]["reason"]
    assert not (evidence / "unit" / "fix-request.json").exists()


def test_cascade_and_finalization_reject_classification_tamper_before_work(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    project.mkdir()
    aggregate = {
        "run_id": "bound",
        "status": "in-progress",
        "requested_gates": ["unit"],
        "initial_tree_sha256": "tree",
        "confirmation_sweep": {
            "required": False, "generation": 0, "status": "not-required",
            "required_gates": [], "gate_receipts": {}, "problems": [],
        },
        "gates": {"unit": {
            "attempts": [], "signatures_seen": [],
            "final_status": None, "fix_history": [],
        }},
    }
    _bind_classification(aggregate, evidence, project, level_name="medium")
    (evidence / "plan.json").write_bytes(
        (evidence / "plan.json").read_bytes() + b"\n"
    )
    monkeypatch.setattr(lc, "write_aggregated", lambda *_args: None)
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(
        lc,
        "run_gate",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("cascade must not launch with a tampered plan")
        ),
    )
    monkeypatch.setattr(
        lc,
        "maybe_move_tag",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("finalization must not tag with a tampered plan")
        ),
    )
    args = type("Args", (), {"no_tag": False})()

    assert lc.cascade_remaining(aggregate, evidence, project, args) == lc.EXIT_FAIL
    aggregate["status"] = "in-progress"
    assert lc.finalize_run(
        aggregate, evidence, project, no_fix=False, no_tag=False
    ) == lc.EXIT_FAIL


@pytest.mark.parametrize("request_case", ["missing", "mismatched", "symlink"])
def test_pending_retry_refuses_invalid_fix_request_without_mutation(
    tmp_path, monkeypatch, request_case
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "request-guard"
    aggregate = {
        "run_id": "request-guard",
        "status": "in-progress",
        "requested_gates": ["unit"],
        "gates": {"unit": {
            "attempts": [{
                "attempt_n": 1,
                "result": {
                    "status": "fail",
                    "failures": [{"signature": "unit:x"}],
                },
            }],
            "signatures_seen": ["unit:x"],
            "final_status": None,
            "fix_history": [],
        }},
    }
    _bind_classification(aggregate, evidence, project, level_name="medium")
    report = evidence / "report.json"
    lc.write_json(report, aggregate)
    request = evidence / "unit" / "fix-request.json"
    request.parent.mkdir(parents=True)
    if request_case == "mismatched":
        lc.write_json(request, {
            "run_id": "another-run", "gate": "unit", "attempt_n": 99,
        })
    elif request_case == "symlink":
        target = tmp_path / "outside-request.json"
        lc.write_json(target, {
            "run_id": "request-guard", "gate": "unit", "attempt_n": 1,
        })
        request.symlink_to(target)
    original = report.read_bytes()
    monkeypatch.setattr(
        lc,
        "run_gate",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("invalid request must stop before gate execution")
        ),
    )
    args = type("Args", (), {
        "run_id": "request-guard", "gate": "unit",
        "project_root": str(project), "accept_baseline": False,
        "fix_anyway": False, "fix_report_file": None, "no_tag": True,
    })()

    assert lc.mode_retry(args) == 2
    assert report.read_bytes() == original


def test_visual_resolution_flag_combinations_are_refused_before_state_access(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        lc,
        "read_json",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("invalid visual flags must not read run state")
        ),
    )
    both = type("Args", (), {
        "run_id": "run", "gate": "visual", "project_root": str(tmp_path),
        "accept_baseline": True, "fix_anyway": True,
        "fix_report_file": None, "no_tag": True,
    })()
    wrong_gate = type("Args", (), {
        "run_id": "run", "gate": "unit", "project_root": str(tmp_path),
        "accept_baseline": True, "fix_anyway": False,
        "fix_report_file": None, "no_tag": True,
    })()

    assert lc.mode_retry(both) == 2
    assert lc.mode_retry(wrong_gate) == 2


def test_main_refuses_visual_resolution_flag_without_gate_before_dispatch(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(sys, "argv", [
        "loop_controller", "--project-root", str(tmp_path),
        "--accept-baseline",
    ])
    monkeypatch.setattr(
        lc,
        "mode_full_pass",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("invalid visual flags must not dispatch a full pass")
        ),
    )

    assert lc.main() == 2


def test_bound_plan_hash_is_enforced_inside_gate_subprocess_reads(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "bound-plan"
    evidence.mkdir(parents=True)
    plan_path = evidence / "plan.json"
    lc.write_json(plan_path, {"baseline": "HEAD"})
    expected = hashlib.sha256(plan_path.read_bytes()).hexdigest()
    monkeypatch.setenv("PHASE2_CLASSIFICATION_EVIDENCE_DIR", str(evidence))
    monkeypatch.setenv("PHASE2_PLAN_SHA256", expected)
    assert lc.read_json(plan_path)["baseline"] == "HEAD"
    plan_path.write_bytes(plan_path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="changed before gate use"):
        lc.read_json(plan_path)


def test_bound_classification_readers_reject_symlinks_before_reading_target(
    tmp_path, monkeypatch
):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": true}', encoding="utf-8")
    plan_link = evidence / "plan.json"
    contract_link = evidence / "level-contract.json"
    plan_link.symlink_to(outside)
    contract_link.symlink_to(outside)
    monkeypatch.setenv("PHASE2_CLASSIFICATION_EVIDENCE_DIR", str(evidence))
    monkeypatch.setenv("PHASE2_PLAN_SHA256", "0" * 64)

    real_read_bytes = Path.read_bytes

    def refuse_target_read(path):
        if path in {plan_link, contract_link, outside}:
            raise AssertionError("rejected classification symlink target was read")
        return real_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", refuse_target_read)
    with pytest.raises(ValueError, match="not canonical"):
        lc.read_json(plan_link)
    with pytest.raises(ValueError, match="not a regular file"):
        rm._contract_threshold(evidence)


@pytest.mark.parametrize(
    "bad_run_id",
    [
        "", ".", "..", ".hidden", "run.name", "/absolute", "a/b",
        r"a\b", "é", "a" * 81,
    ],
)
def test_controller_rejects_noncanonical_run_ids_before_dispatch(
    tmp_path, monkeypatch, bad_run_id
):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(
        lc,
        "run_subprocess",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("invalid run-id must fail before external dispatch")
        ),
    )
    args = type("Args", (), {
        "project_root": str(project), "gates": "unit",
        "run_id": bad_run_id, "no_fix": False, "base": None,
        "no_tag": True,
    })()

    assert lc.mode_full_pass(args) == 2


@pytest.mark.parametrize("unsafe_component", ["tests", "evidence", "run", "dangling-run"])
def test_full_pass_rejects_symlinked_evidence_components_without_touching_target(
    tmp_path, monkeypatch, unsafe_component
):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_text("unchanged\n", encoding="utf-8")
    rid = "safe-run"
    if unsafe_component == "tests":
        (project / "tests").symlink_to(outside, target_is_directory=True)
    else:
        tests = project / "tests"
        tests.mkdir()
        if unsafe_component == "evidence":
            (tests / "_evidence").symlink_to(outside, target_is_directory=True)
        else:
            evidence_root = tests / "_evidence"
            evidence_root.mkdir()
            target = outside if unsafe_component == "run" else tmp_path / "missing"
            (evidence_root / rid).symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(
        lc,
        "run_subprocess",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("unsafe evidence ancestry must fail before classification")
        ),
    )
    args = type("Args", (), {
        "project_root": str(project), "gates": "unit", "run_id": rid,
        "no_fix": False, "base": None, "no_tag": True,
    })()

    assert lc.mode_full_pass(args) == 2
    assert sentinel.read_text(encoding="utf-8") == "unchanged\n"


def test_retry_rejects_symlinked_evidence_root_before_reading_external_report(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    tests = project / "tests"
    outside = tmp_path / "outside"
    tests.mkdir(parents=True)
    (outside / "safe-run").mkdir(parents=True)
    outside_report = outside / "safe-run" / "report.json"
    outside_report.write_text('{"secret":"unchanged"}', encoding="utf-8")
    (tests / "_evidence").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(
        lc,
        "validate_bound_classification",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("unsafe resume must fail before reading state")
        ),
    )
    args = type("Args", (), {
        "run_id": "safe-run", "gate": "unit", "project_root": str(project),
        "accept_baseline": False, "fix_anyway": False,
        "fix_report_file": None, "no_tag": True,
    })()

    assert lc.mode_retry(args) == 2
    assert outside_report.read_text(encoding="utf-8") == '{"secret":"unchanged"}'


@pytest.mark.parametrize("field", ["run_id", "project_root", "evidence_dir"])
def test_retry_binds_aggregate_identity_before_classification_or_mutation(
    tmp_path, monkeypatch, field
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "bound-run"
    evidence.mkdir(parents=True)
    aggregate = {
        "run_id": "bound-run",
        "project_root": str(project.resolve()),
        "evidence_dir": str(evidence),
        "status": "in-progress",
    }
    aggregate[field] = {
        "run_id": "other-run",
        "project_root": str(tmp_path / "other-project"),
        "evidence_dir": str(tmp_path / "outside-evidence"),
    }[field]
    report = evidence / "report.json"
    report.write_text(json.dumps(aggregate), encoding="utf-8")
    original = report.read_bytes()
    monkeypatch.setattr(
        lc,
        "validate_bound_classification",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("mismatched aggregate must fail before classification reads")
        ),
    )
    args = type("Args", (), {
        "run_id": "bound-run", "gate": "unit", "project_root": str(project),
        "accept_baseline": False, "fix_anyway": False,
        "fix_report_file": None, "no_tag": True,
    })()

    assert lc.mode_retry(args) == 2
    assert report.read_bytes() == original


@pytest.mark.parametrize("entry_name,entry_kind", [
    ("report.json", "regular"),
    ("report.json", "symlink"),
    (lc.CONTROLLER_CLAIM_NAME, "regular"),
    (lc.CONTROLLER_CLAIM_NAME, "symlink"),
])
def test_full_pass_refuses_existing_controller_state_and_preserves_external_target(
    tmp_path, monkeypatch, entry_name, entry_kind
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "claimed-run"
    evidence.mkdir(parents=True)
    outside = tmp_path / "outside-state"
    outside.write_text("unchanged\n", encoding="utf-8")
    entry = evidence / entry_name
    if entry_kind == "regular":
        entry.write_text("existing\n", encoding="utf-8")
    else:
        entry.symlink_to(outside)
    monkeypatch.setattr(
        lc,
        "run_subprocess",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("reused controller state must fail before classification")
        ),
    )
    args = type("Args", (), {
        "project_root": str(project), "gates": "unit", "run_id": "claimed-run",
        "no_fix": False, "base": None, "no_tag": True,
    })()

    assert lc.mode_full_pass(args) == 2
    assert outside.read_text(encoding="utf-8") == "unchanged\n"


def test_full_pass_atomically_claims_real_preauthor_directory_and_cannot_restart(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "preauthored-run"
    (evidence / "test-smith" / ".baseline").mkdir(parents=True)
    (evidence / "test-smith" / ".baseline" / "manifest.json").write_text(
        "{}", encoding="utf-8"
    )
    plan, contract = _canonical_classification(project, level_name="quick")
    lc.write_json(evidence / "plan.json", plan)
    lc.write_json(evidence / "level-contract.json", contract)
    dispatches: list[list[str]] = []

    def no_op_classifier(_handle, classifier, root, **_kwargs):
        dispatches.append([str(classifier), str(root)])
        return 0, "", ""

    monkeypatch.setattr(lc, "run_bound_classifier", no_op_classifier)
    monkeypatch.setattr(lc, "tree_fingerprint", lambda _root: "tree")
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(lc, "run_gate", lambda *_args: {
        "status": "error", "summary": "stop after claim", "duration_s": 0,
        "failures": [], "tools": [],
    })
    args = type("Args", (), {
        "project_root": str(project), "gates": "unit",
        "run_id": "preauthored-run", "no_fix": False, "base": None,
        "no_tag": True,
    })()

    assert lc.mode_full_pass(args) == lc.EXIT_FAIL
    assert (evidence / lc.CONTROLLER_CLAIM_NAME).is_file()
    assert (evidence / "report.json").is_file()
    assert (evidence / "test-smith" / ".baseline" / "manifest.json").is_file()
    assert len(dispatches) == 1
    assert lc.mode_full_pass(args) == 2
    assert len(dispatches) == 1


def _visual_fault_fixture(tmp_path: Path) -> tuple[Path, Path, Path, dict, object]:
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "visual-fault"
    actual = evidence / "visual" / "diffs" / "attempt-1" / "calendar-actual.png"
    baseline = project / "tests" / "visual" / "__snapshots__" / "calendar.png"
    actual.parent.mkdir(parents=True)
    baseline.parent.mkdir(parents=True)
    actual.write_bytes(b"approved pixels")
    baseline.write_bytes(b"original pixels")
    aggregate = {
        "run_id": "visual-fault",
        "status": "awaiting-human",
        "gates": {"visual": {
            "final_status": "awaiting-human",
            "attempts": [{
                "attempt_n": 1,
                "result": {
                    "extra": {"diffs": [{
                        "baseline_name": "calendar.png",
                        "actual_path": str(actual),
                    }]},
                    "failures": [{"signature": "visual:calendar"}],
                },
            }],
            "fix_history": [],
        }},
    }
    _arm_visual_human_review(aggregate, evidence, project)
    _bind_classification(aggregate, evidence, project, level_name="heavy")
    args = type("Args", (), {
        "accept_baseline": True, "fix_anyway": False, "no_tag": True,
    })()
    return project, evidence, baseline, aggregate, args


@pytest.mark.parametrize(
    "fault", ["setup", "confirmation", "classification", "publication", "cleanup"]
)
def test_visual_approval_faults_are_durable_terminal_and_never_cascade(
    tmp_path, monkeypatch, fault
):
    project, evidence, baseline, aggregate, args = _visual_fault_fixture(tmp_path)
    cascades: list[bool] = []
    monkeypatch.setattr(
        lc, "cascade_remaining",
        lambda *_args: cascades.append(True) or lc.EXIT_PASS,
    )
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    original = baseline.read_bytes()
    if fault == "setup":
        monkeypatch.setattr(
            lc,
            "_DeferredTemporaryDirectory",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                OSError("staging setup fault")
            ),
        )
    elif fault == "confirmation":
        monkeypatch.setattr(
            lc,
            "begin_confirmation_sweep",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                OSError("confirmation fault")
            ),
        )
    elif fault == "classification":
        real_begin = lc.begin_confirmation_sweep

        def tamper_after_confirmation(*call_args, **call_kwargs):
            real_begin(*call_args, **call_kwargs)
            contract = evidence / "level-contract.json"
            contract.write_bytes(contract.read_bytes() + b"\n")

        monkeypatch.setattr(
            lc, "begin_confirmation_sweep", tamper_after_confirmation
        )
    elif fault == "publication":
        real_write = lc.write_aggregated
        publications = 0

        def fail_first_publication(*call_args):
            nonlocal publications
            publications += 1
            if publications == 1:
                raise OSError("publication fault")
            return real_write(*call_args)

        monkeypatch.setattr(lc, "write_aggregated", fail_first_publication)
    else:
        real_cleanup = lc._DeferredTemporaryDirectory.cleanup

        def cleanup_then_fail(owner):
            real_cleanup(owner)
            raise OSError("cleanup fault")

        monkeypatch.setattr(
            lc._DeferredTemporaryDirectory, "cleanup", cleanup_then_fail
        )

    assert lc._resolve_visual_human_review(
        args, aggregate, evidence, project
    ) == lc.EXIT_FAIL
    assert cascades == []
    assert aggregate["status"] == "fail"
    assert aggregate["gates"]["visual"]["final_status"] == "error"
    assert aggregate["gates"]["visual"]["attempts"][-1]["result"]["status"] == "error"
    durable = json.loads((evidence / "report.json").read_text(encoding="utf-8"))
    assert durable["status"] == "fail"
    if fault == "cleanup":
        assert baseline.read_bytes() == b"approved pixels"
    else:
        assert baseline.read_bytes() == original
    history_count = len(aggregate["gates"]["visual"]["fix_history"])
    assert lc._resolve_visual_human_review(args, aggregate, evidence, project) == 2
    assert len(aggregate["gates"]["visual"]["fix_history"]) == history_count


@pytest.mark.parametrize("gate,status", [
    ("unit", "fail"),
    ("mutation", "fail"),
    ("visual", "awaiting-human"),
    ("unit", "pass"),
])
def test_full_pass_revalidates_contract_after_child_before_any_result_use(
    tmp_path, monkeypatch, gate, status
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "child-tamper"
    evidence.mkdir(parents=True)
    plan, contract = _canonical_classification(project, level_name="medium")
    lc.write_json(evidence / "plan.json", plan)
    contract_path = evidence / "level-contract.json"
    lc.write_json(contract_path, contract)
    monkeypatch.setattr(
        lc, "run_bound_classifier", lambda *_args, **_kwargs: (0, "", "")
    )
    monkeypatch.setattr(lc, "tree_fingerprint", lambda _root: "tree")
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)

    def tampering_gate(*_args):
        contract_path.write_bytes(contract_path.read_bytes() + b"\n")
        return {
            "status": status, "summary": "untrusted child result",
            "duration_s": 0, "failures": [{"signature": f"{gate}:x"}],
            "tools": [],
        }

    monkeypatch.setattr(lc, "run_gate", tampering_gate)
    monkeypatch.setattr(
        lc,
        "enforce",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("tampered child result must not be enforced")
        ),
    )
    args = type("Args", (), {
        "project_root": str(project), "gates": gate,
        "run_id": "child-tamper", "no_fix": False, "base": None,
        "no_tag": True,
    })()

    assert lc.mode_full_pass(args) == lc.EXIT_FAIL
    terminal = json.loads((evidence / "report.json").read_text(encoding="utf-8"))
    assert terminal["terminal_failure"]["gate"] == "controller"
    assert terminal["gates"] == {}


def test_retry_revalidates_contract_after_child_before_record_or_handoff(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "retry-child-tamper"
    aggregate = {
        "run_id": "retry-child-tamper", "status": "in-progress",
        "requested_gates": ["unit"], "initial_tree_sha256": "tree",
        "confirmation_sweep": {
            "required": False, "generation": 0, "status": "not-required",
            "required_gates": [], "gate_receipts": {}, "problems": [],
        },
        "gates": {"unit": {
            "attempts": [{"attempt_n": 1, "result": {
                "status": "fail", "failures": [{"signature": "unit:x"}],
            }}],
            "signatures_seen": ["unit:x"], "final_status": None,
            "fix_history": [],
        }},
    }
    _bind_classification(aggregate, evidence, project, level_name="medium")
    lc.write_json(evidence / "report.json", aggregate)
    lc.write_json(evidence / "unit" / "fix-request.json", {
        "run_id": "retry-child-tamper", "gate": "unit", "attempt_n": 1,
        "project_root": str(project.resolve()), "evidence_dir": str(evidence),
    })
    contract_path = evidence / "level-contract.json"
    monkeypatch.setattr(lc, "tree_fingerprint", lambda _root: "tree")
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)

    def tampering_gate(*_args):
        contract_path.write_bytes(contract_path.read_bytes() + b"\n")
        return {
            "status": "fail", "summary": "would request another fix",
            "duration_s": 0, "failures": [{"signature": "unit:y"}],
        }

    monkeypatch.setattr(lc, "run_gate", tampering_gate)
    monkeypatch.setattr(
        lc,
        "enforce",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("tampered retry result must not be enforced")
        ),
    )
    args = type("Args", (), {
        "run_id": "retry-child-tamper", "gate": "unit",
        "project_root": str(project), "accept_baseline": False,
        "fix_anyway": False, "fix_report_file": None, "no_tag": True,
    })()

    assert lc.mode_retry(args) == lc.EXIT_FAIL
    terminal = json.loads((evidence / "report.json").read_text(encoding="utf-8"))
    assert len(terminal["gates"]["unit"]["attempts"]) == 1
    assert terminal["terminal_failure"]["gate"] == "controller"


def test_cascade_revalidates_contract_after_child_before_record_or_handoff(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "cascade-child-tamper"
    aggregate = {
        "run_id": "cascade-child-tamper", "status": "in-progress",
        "requested_gates": ["unit"], "initial_tree_sha256": "tree",
        "confirmation_sweep": {
            "required": False, "generation": 0, "status": "not-required",
            "required_gates": [], "gate_receipts": {}, "problems": [],
        },
        "gates": {"unit": {
            "attempts": [], "signatures_seen": [], "final_status": None,
            "fix_history": [],
        }},
    }
    _bind_classification(aggregate, evidence, project, level_name="medium")
    contract_path = evidence / "level-contract.json"
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)

    def tampering_gate(*_args):
        contract_path.write_bytes(contract_path.read_bytes() + b"\n")
        return {
            "status": "awaiting-human", "summary": "would pause",
            "duration_s": 0, "failures": [{"signature": "unit:x"}],
        }

    monkeypatch.setattr(lc, "run_gate", tampering_gate)
    monkeypatch.setattr(
        lc,
        "enforce",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("tampered cascade result must not be enforced")
        ),
    )
    args = type("Args", (), {"no_tag": True})()

    assert lc.cascade_remaining(
        aggregate, evidence, project, args
    ) == lc.EXIT_FAIL
    terminal = json.loads((evidence / "report.json").read_text(encoding="utf-8"))
    assert terminal["gates"]["unit"]["attempts"] == []
    assert terminal["terminal_failure"]["gate"] == "controller"


def test_aggregate_publisher_revalidates_evidence_ancestry_before_replace(tmp_path):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "publish-guard"
    evidence.mkdir(parents=True)
    aggregate = {
        "run_id": "publish-guard", "project_root": str(project.resolve()),
        "evidence_dir": str(evidence), "status": "in-progress", "gates": {},
    }
    evidence_root = project / "tests" / "_evidence"
    saved = tmp_path / "saved-evidence"
    evidence_root.rename(saved)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_report = outside / "report.json"
    outside_report.write_text("unchanged\n", encoding="utf-8")
    evidence_root.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="symlink"):
        lc.write_aggregated(aggregate, evidence)
    assert outside_report.read_text(encoding="utf-8") == "unchanged\n"


@pytest.mark.parametrize("missing_field", ["run_id", "project_root", "evidence_dir"])
def test_aggregate_publisher_requires_every_binding_before_replace(
    tmp_path, missing_field
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "complete-binding"
    evidence.mkdir(parents=True)
    report = evidence / "report.json"
    report.write_bytes(b"existing aggregate\n")
    aggregate = {
        "run_id": "complete-binding",
        "project_root": str(project.resolve()),
        "evidence_dir": str(evidence),
        "status": "in-progress",
        "gates": {},
    }
    del aggregate[missing_field]

    with pytest.raises(ValueError, match="missing required binding"):
        lc.write_aggregated(aggregate, evidence)
    assert report.read_bytes() == b"existing aggregate\n"


def test_evidence_handle_supports_exclusive_nested_and_root_state_io(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    with common.open_evidence_dir(
        project, "handle-api", create=True, exclusive_run=True
    ) as evidence:
        evidence.ensure_directory("unit/artifacts", exclusive=True)
        evidence.create_exclusive_bytes(
            "unit/artifacts/result.bin",
            b"first",
            label="result",
        )
        assert evidence.read_regular_bytes(
            "unit/artifacts/result.bin", "result"
        ) == b"first"
        evidence.atomic_replace_bytes(
            "unit/artifacts/result.bin",
            b"second",
            label="result",
        )
        assert evidence.read_regular_bytes(
            "unit/artifacts/result.bin", "result"
        ) == b"second"
        evidence.create_exclusive_root_state_bytes(
            ".phase-02-run-id", b"handle-api\n", label="run pointer"
        )
        assert evidence.read_root_state_bytes(
            ".phase-02-run-id", "run pointer"
        ) == b"handle-api\n"
        evidence.remove("unit/artifacts/result.bin")
        evidence.remove("unit/artifacts")

    with pytest.raises(ValueError, match="already exists"):
        common.open_evidence_dir(
            project, "handle-api", create=True, exclusive_run=True
        )
    with common.open_evidence_root(project) as evidence_root:
        assert evidence_root.read_root_state_bytes(
            ".phase-02-run-id", "run pointer"
        ) == b"handle-api\n"
        evidence_root.remove_root_state(".phase-02-run-id")


def test_bound_classifier_forwards_driving_plan_and_fd_publishes_outputs(
    tmp_path,
):
    project = tmp_path / "project"
    project.mkdir()
    driving_plan = tmp_path / "PLAN.md"
    driving_plan.write_text("# driving plan\n", encoding="utf-8")
    captured: dict[str, object] = {}

    def classifier_runner(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        staging = Path(command[command.index("--evidence-dir") + 1])
        (staging / "plan.json").write_text('{"baseline":"HEAD"}')
        (staging / "level-contract.json").write_text('{"level":"quick"}')
        (staging / "plan.md").write_text("staged plan\n")
        return 0, "classified", ""

    with common.open_evidence_dir(
        project, "bound-classifier", create=True, exclusive_run=True
    ) as evidence:
        code, stdout, stderr = common.run_bound_classifier(
            evidence,
            SCRIPTS / "classify_diff.py",
            project,
            base="base-ref",
            plan=driving_plan,
            subprocess_runner=classifier_runner,
        )
        assert code == 0
        assert stdout == "classified"
        assert stderr == ""
        command = captured["command"]
        assert command[command.index("--base") + 1] == "base-ref"
        assert Path(command[command.index("--plan") + 1]) == driving_plan
        assert json.loads(evidence.read_regular_bytes("plan.json", "plan")) == {
            "baseline": "HEAD"
        }
        assert evidence.read_regular_bytes("plan.md", "plan markdown") == b"staged plan\n"


def test_full_pass_forwards_plan_to_bound_classifier(tmp_path, monkeypatch):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "plan-forward"
    evidence.mkdir(parents=True)
    plan, contract = _canonical_classification(project)
    lc.write_json(evidence / "plan.json", plan)
    lc.write_json(evidence / "level-contract.json", contract)
    driving_plan = tmp_path / "PLAN.md"
    driving_plan.write_text("# spec\n", encoding="utf-8")
    observed: dict[str, object] = {}

    def bound_classifier(_handle, _classifier, _project, **kwargs):
        observed.update(kwargs)
        return 0, "", ""

    monkeypatch.setattr(lc, "run_bound_classifier", bound_classifier)
    monkeypatch.setattr(lc, "tree_fingerprint", lambda _root: "tree")
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(lc, "run_gate", lambda *_args: {
        "status": "error",
        "summary": "stop after classification",
        "duration_s": 0,
        "failures": [],
        "tools": [],
    })
    args = type("Args", (), {
        "project_root": str(project),
        "gates": "unit",
        "run_id": "plan-forward",
        "no_fix": False,
        "base": "base-ref",
        "plan": str(driving_plan),
        "no_tag": True,
    })()

    assert lc.mode_full_pass(args) == lc.EXIT_FAIL
    assert observed["base"] == "base-ref"
    assert observed["plan"] == driving_plan.resolve()


def test_retry_rejects_plan_before_any_evidence_access(tmp_path, monkeypatch):
    monkeypatch.setattr(
        lc,
        "resolve_evidence_dir",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("retry --plan must stop before evidence access")
        ),
    )
    args = type("Args", (), {
        "run_id": "retry-plan",
        "gate": "unit",
        "project_root": str(tmp_path),
        "plan": str(tmp_path / "PLAN.md"),
        "accept_baseline": False,
        "fix_anyway": False,
        "fix_report_file": None,
        "no_tag": True,
    })()

    assert lc.mode_retry(args) == 2


def test_classification_failure_survives_every_generated_spec_cleanup_error(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "cleanup-precedence"
    aggregate = {"run_id": "cleanup-precedence"}
    _, contract = _bind_classification(
        aggregate, evidence, project, level_name="heavy"
    )
    contract_path = evidence / "level-contract.json"
    generated = [project / relative for relative in lc._GENERATED_GATE_SPECS["a11y"]]

    def tampering_child(*_args, **_kwargs):
        for path in generated:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("generated\n", encoding="utf-8")
        lc.write_json(evidence / "a11y" / "report.json", {
            "gate": "a11y",
            "status": "fail",
            "duration_s": 0,
            "summary": "must not be consumed",
            "failures": [],
            "tools": [],
        })
        contract_path.write_bytes(contract_path.read_bytes() + b"\n")
        return 1, "", ""

    attempted: list[Path] = []
    real_unlink = Path.unlink

    def faulting_unlink(path, *args, **kwargs):
        candidate = Path(path)
        if candidate in generated:
            attempted.append(candidate)
            if candidate == generated[0]:
                raise OSError("first cleanup fault")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(lc, "run_subprocess", tampering_child)
    monkeypatch.setattr(Path, "unlink", faulting_unlink)
    monkeypatch.setattr(
        lc,
        "read_json",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("classification failure must precede report consumption")
        ),
    )

    with pytest.raises(lc.PostGateClassificationError) as raised:
        lc.run_gate(
            "a11y",
            project,
            evidence,
            contract,
            aggregate["classification_identity"],
        )
    assert "classification identity changed" in str(raised.value)
    assert "first cleanup fault" in str(raised.value)
    assert attempted == generated
    assert generated[0].is_file()
    assert not generated[1].exists()


def test_root_claim_is_released_once_a_run_ends(tmp_path):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "run-ended"
    evidence.mkdir(parents=True)
    lc.claim_controller_evidence(project, "run-ended", evidence)
    root_claim = evidence.parent / lc.controller_root_claim_name("run-ended")
    assert root_claim.is_file()
    lc.release_root_claim(project, "run-ended")
    assert not root_claim.exists()
    assert (evidence / lc.CONTROLLER_CLAIM_NAME).is_file()
    # Idempotent and silent when there's nothing left to release, or the id is junk.
    lc.release_root_claim(project, "run-ended")
    lc.release_root_claim(project, "../escape")


def test_controller_root_claim_blocks_restart_after_run_directory_swap(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "run-swap-claim"
    evidence.mkdir(parents=True)
    evidence_root = evidence.parent
    saved_run = evidence_root / "saved-run"
    swapped = False
    real_open = common.os.open
    real_rename = common.os.rename
    evidence_root_fd: int | None = None

    def swap_before_run_marker(path, flags, *args, **kwargs):
        nonlocal evidence_root_fd, swapped
        if path == "run-swap-claim" and kwargs.get("dir_fd") is not None:
            evidence_root_fd = kwargs["dir_fd"]
        if (
            not swapped
            and path == lc.CONTROLLER_CLAIM_NAME
            and kwargs.get("dir_fd") is not None
        ):
            swapped = True
            assert evidence_root_fd is not None
            real_rename(
                "run-swap-claim",
                "saved-run",
                src_dir_fd=evidence_root_fd,
                dst_dir_fd=evidence_root_fd,
            )
            common.os.mkdir("run-swap-claim", 0o700, dir_fd=evidence_root_fd)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(common.os, "open", swap_before_run_marker)
    with pytest.raises(ValueError, match="identity changed"):
        lc.claim_controller_evidence(project, "run-swap-claim", evidence)
    monkeypatch.setattr(common.os, "open", real_open)

    assert (evidence_root / lc.controller_root_claim_name("run-swap-claim")).is_file()
    assert (saved_run / lc.CONTROLLER_CLAIM_NAME).is_file()
    with pytest.raises(ValueError, match="root claim already exists"):
        lc.claim_controller_evidence(project, "run-swap-claim", evidence)


def test_claim_ancestor_swap_cannot_create_external_marker(tmp_path, monkeypatch):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "claim-ancestor"
    evidence.mkdir(parents=True)
    evidence_root = evidence.parent
    saved = tmp_path / "saved-evidence"
    outside = tmp_path / "outside"
    (outside / "claim-ancestor").mkdir(parents=True)
    real_open = common.os.open
    real_rename = common.os.rename
    swapped = False

    def swap_on_run_marker(path, flags, *args, **kwargs):
        nonlocal swapped
        if (
            not swapped
            and path == lc.CONTROLLER_CLAIM_NAME
            and kwargs.get("dir_fd") is not None
        ):
            swapped = True
            real_rename(evidence_root, saved)
            common.os.symlink(outside, evidence_root, target_is_directory=True)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(common.os, "open", swap_on_run_marker)
    with pytest.raises(ValueError, match="symlink"):
        lc.claim_controller_evidence(project, "claim-ancestor", evidence)

    assert not (outside / "claim-ancestor" / lc.CONTROLLER_CLAIM_NAME).exists()
    assert (saved / "claim-ancestor" / lc.CONTROLLER_CLAIM_NAME).is_file()


def test_aggregate_ancestor_swap_writes_only_held_directory(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "aggregate-race"
    evidence.mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "aggregate-race").mkdir(parents=True)
    outside_report = outside / "aggregate-race" / "report.json"
    outside_report.write_bytes(b"outside unchanged\n")
    evidence_root = evidence.parent
    saved = tmp_path / "saved-evidence"
    aggregate = {
        "run_id": "aggregate-race",
        "project_root": str(project.resolve()),
        "evidence_dir": str(evidence),
        "status": "in-progress",
        "gates": {},
    }
    real_rename = common.os.rename
    swapped = False

    def swap_at_publish(source, destination, *args, **kwargs):
        nonlocal swapped
        if (
            not swapped
            and destination == "report.json"
            and kwargs.get("dst_dir_fd") is not None
        ):
            swapped = True
            real_rename(evidence_root, saved)
            common.os.symlink(outside, evidence_root, target_is_directory=True)
        return real_rename(source, destination, *args, **kwargs)

    monkeypatch.setattr(common.os, "rename", swap_at_publish)
    with pytest.raises(ValueError, match="symlink"):
        lc.write_aggregated(aggregate, evidence)

    assert outside_report.read_bytes() == b"outside unchanged\n"
    published = json.loads((saved / "aggregate-race" / "report.json").read_text())
    assert published["run_id"] == "aggregate-race"


def test_canonical_nested_json_writer_cannot_follow_swapped_evidence_ancestor(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "nested-writer"
    (evidence / "unit").mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "nested-writer" / "unit").mkdir(parents=True)
    outside_report = outside / "nested-writer" / "unit" / "report.json"
    outside_report.write_bytes(b"outside unchanged\n")
    evidence_root = evidence.parent
    saved = tmp_path / "saved-evidence"
    real_rename = common.os.rename
    swapped = False

    def swap_at_nested_publish(source, destination, *args, **kwargs):
        nonlocal swapped
        if (
            not swapped
            and destination == "report.json"
            and kwargs.get("dst_dir_fd") is not None
        ):
            swapped = True
            real_rename(evidence_root, saved)
            common.os.symlink(outside, evidence_root, target_is_directory=True)
        return real_rename(source, destination, *args, **kwargs)

    monkeypatch.setattr(common.os, "rename", swap_at_nested_publish)
    with pytest.raises(ValueError, match="symlink"):
        common.write_json(evidence / "unit" / "report.json", {"safe": True})

    assert outside_report.read_bytes() == b"outside unchanged\n"
    assert json.loads(
        (saved / "nested-writer" / "unit" / "report.json").read_text()
    ) == {"safe": True}


def test_inherited_evidence_binding_rejects_replaced_real_run_before_write(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "bound-child"
    evidence.mkdir(parents=True)
    with common.open_evidence_dir(project, "bound-child") as held:
        binding = held.subprocess_identity_env()

    saved = evidence.parent / "saved-bound-child"
    evidence.rename(saved)
    evidence.mkdir()
    for name, value in binding.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(ValueError, match="inherited binding"):
        common.write_json(evidence / "unit" / "report.json", {"unsafe": True})

    assert not (evidence / "unit").exists()
    assert not (saved / "unit").exists()


def test_canonical_json_reader_keeps_held_inode_during_ancestor_swap(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "reader-race"
    evidence.mkdir(parents=True)
    plan_path = evidence / "plan.json"
    plan_path.write_text('{"source":"held"}')
    held_inode = plan_path.stat().st_ino
    outside = tmp_path / "outside"
    (outside / "reader-race").mkdir(parents=True)
    outside_plan = outside / "reader-race" / "plan.json"
    outside_plan.write_text('{"source":"external-secret"}')
    outside_inode = outside_plan.stat().st_ino
    evidence_root = evidence.parent
    saved = tmp_path / "saved-evidence"
    real_open = common.os.open
    real_rename = common.os.rename
    opened_inode: int | None = None
    swapped = False

    def swap_at_leaf_open(path, flags, *args, **kwargs):
        nonlocal opened_inode, swapped
        if (
            not swapped
            and path == "plan.json"
            and kwargs.get("dir_fd") is not None
        ):
            swapped = True
            real_rename(evidence_root, saved)
            common.os.symlink(outside, evidence_root, target_is_directory=True)
        descriptor = real_open(path, flags, *args, **kwargs)
        if path == "plan.json" and kwargs.get("dir_fd") is not None:
            opened_inode = common.os.fstat(descriptor).st_ino
        return descriptor

    monkeypatch.setattr(common.os, "open", swap_at_leaf_open)
    with pytest.raises(ValueError, match="symlink"):
        common.read_json(plan_path)

    assert opened_inode == held_inode
    assert opened_inode != outside_inode
    assert outside_plan.read_text() == '{"source":"external-secret"}'


def test_atomic_publisher_detects_leaf_replacement_after_rename(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "leaf-race"
    evidence.mkdir(parents=True)
    aggregate = {
        "run_id": "leaf-race",
        "project_root": str(project.resolve()),
        "evidence_dir": str(evidence),
        "status": "in-progress",
        "gates": {},
    }
    real_rename = common.os.rename
    replaced = False

    def replace_leaf_after_publish(source, destination, *args, **kwargs):
        nonlocal replaced
        result = real_rename(source, destination, *args, **kwargs)
        if (
            not replaced
            and destination == "report.json"
            and kwargs.get("dst_dir_fd") is not None
        ):
            replaced = True
            parent_fd = kwargs["dst_dir_fd"]
            common.os.unlink(destination, dir_fd=parent_fd)
            descriptor = common.os.open(
                destination,
                common.os.O_WRONLY | common.os.O_CREAT | common.os.O_EXCL,
                0o600,
                dir_fd=parent_fd,
            )
            try:
                common.os.write(descriptor, b"attacker replacement\n")
            finally:
                common.os.close(descriptor)
        return result

    monkeypatch.setattr(common.os, "rename", replace_leaf_after_publish)
    with pytest.raises(ValueError, match="published file identity changed"):
        lc.write_aggregated(aggregate, evidence)
    assert (evidence / "report.json").read_bytes() == b"attacker replacement\n"


def test_integrity_checker_holds_evidence_identity_through_report_publication(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    current = project / "tests" / "test_sample.py"
    current.parent.mkdir(parents=True)
    current.write_text("def test_sample():\n    assert True\n")
    evidence = project / "tests" / "_evidence" / "integrity-race"
    baseline = evidence / "test-smith" / ".baseline" / "tests" / "test_sample.py"
    baseline.parent.mkdir(parents=True)
    baseline.write_bytes(current.read_bytes())
    outside = tmp_path / "outside"
    outside_run = outside / "integrity-race" / "test-integrity"
    outside_run.mkdir(parents=True)
    outside_report = outside_run / "report.json"
    outside_report.write_bytes(b"outside unchanged\n")
    evidence_root = evidence.parent
    saved = tmp_path / "saved-evidence"
    real_rename = common.os.rename
    swapped = False

    def swap_at_integrity_publish(source, destination, *args, **kwargs):
        nonlocal swapped
        if (
            not swapped
            and destination == "report.json"
            and kwargs.get("dst_dir_fd") is not None
        ):
            swapped = True
            real_rename(evidence_root, saved)
            common.os.symlink(outside, evidence_root, target_is_directory=True)
        return real_rename(source, destination, *args, **kwargs)

    monkeypatch.setattr(common.os, "rename", swap_at_integrity_publish)
    monkeypatch.setattr(sys, "argv", [
        "check_test_integrity",
        "--project-root", str(project),
        "--run-id", "integrity-race",
    ])

    assert cti.main() == 2
    assert outside_report.read_bytes() == b"outside unchanged\n"
    held_report = json.loads(
        (saved / "integrity-race" / "test-integrity" / "report.json").read_text()
    )
    assert held_report["status"] == "pass"


@pytest.mark.parametrize("symlink_kind", ["ancestor", "leaf"])
def test_integrity_cli_rejects_symlinked_live_test_components(
    tmp_path, monkeypatch, symlink_kind
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "integrity-live-link"
    baseline = (
        evidence
        / "test-smith"
        / ".baseline"
        / "tests"
        / "suite"
        / "test_sample.py"
    )
    baseline.parent.mkdir(parents=True)
    authored = b"def test_sample():\n    assert True\n"
    baseline.write_bytes(authored)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "test_sample.py"
    outside_file.write_bytes(authored)
    live_suite = project / "tests" / "suite"
    live_suite.parent.mkdir(parents=True, exist_ok=True)
    if symlink_kind == "ancestor":
        live_suite.symlink_to(outside, target_is_directory=True)
    else:
        live_suite.mkdir()
        (live_suite / "test_sample.py").symlink_to(outside_file)
    monkeypatch.setattr(sys, "argv", [
        "check_test_integrity",
        "--project-root", str(project),
        "--run-id", "integrity-live-link",
    ])

    assert cti.main() == 1
    report = json.loads(
        (evidence / "test-integrity" / "report.json").read_text()
    )
    assert report["status"] == "fail"
    assert report["findings"][0]["kind"] == "unreadable"
    assert outside_file.read_bytes() == authored


def test_integrity_live_reader_detects_ancestor_swap_after_leaf_open(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    live = project / "tests" / "suite" / "test_sample.py"
    live.parent.mkdir(parents=True)
    authored = b"def test_sample():\n    assert True\n"
    live.write_bytes(authored)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "test_sample.py"
    outside_file.write_bytes(authored)
    saved = project / "tests" / "saved-suite"
    root_fd = cti._open_absolute_directory_no_follow(project, "project root")
    real_open = cti.os.open
    swapped = False

    def swap_ancestor_at_leaf_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if (
            not swapped
            and path == "test_sample.py"
            and kwargs.get("dir_fd") is not None
        ):
            swapped = True
            live.parent.rename(saved)
            live.parent.symlink_to(outside, target_is_directory=True)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(cti.os, "open", swap_ancestor_at_leaf_open)
    try:
        findings = cti.compare_bound(
            {Path("tests/suite/test_sample.py"): authored}, root_fd
        )
    finally:
        cti.os.close(root_fd)

    assert swapped is True
    assert findings[0]["kind"] == "unreadable"
    assert outside_file.read_bytes() == authored


def test_integrity_final_sweep_detects_persistent_swap_at_third_leaf_stat(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    live = project / "tests" / "suite" / "test_sample.py"
    live.parent.mkdir(parents=True)
    authored = b"def test_sample():\n    assert True\n"
    weakened = b"def test_sample():\n    pass\n"
    live.write_bytes(authored)
    saved = project / "tests" / "saved-suite"
    root_fd = cti._open_absolute_directory_no_follow(project, "project root")
    real_stat = cti.os.stat
    leaf_stats = 0

    def swap_at_final_old_parent_stat(path, *args, **kwargs):
        nonlocal leaf_stats
        if path == "test_sample.py" and kwargs.get("dir_fd") is not None:
            leaf_stats += 1
            if leaf_stats == 3:
                live.parent.rename(saved)
                live.parent.mkdir()
                (live.parent / live.name).write_bytes(weakened)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(cti.os, "stat", swap_at_final_old_parent_stat)
    try:
        findings = cti.compare_bound(
            {Path("tests/suite/test_sample.py"): authored}, root_fd
        )
    finally:
        cti.os.close(root_fd)

    assert leaf_stats >= 3
    assert findings
    assert findings[-1]["kind"] == "unreadable"
    assert "final integrity snapshot" in findings[-1]["detail"]


def test_integrity_final_sweep_detects_earlier_file_mutated_during_later_read(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    first = project / "tests" / "a_test.py"
    second = project / "tests" / "b_test.py"
    first.parent.mkdir(parents=True)
    first_raw = b"def test_a():\n    assert True\n"
    second_raw = b"def test_b():\n    assert True\n"
    first.write_bytes(first_raw)
    second.write_bytes(second_raw)
    root_fd = cti._open_absolute_directory_no_follow(project, "project root")
    real_observe = cti._read_project_observation
    observations = 0

    def mutate_first_during_second(root_descriptor, relative):
        nonlocal observations
        result = real_observe(root_descriptor, relative)
        observations += 1
        if observations == 2:
            first.write_bytes(b"def test_a():\n    pass\n")
        return result

    monkeypatch.setattr(
        cti, "_read_project_observation", mutate_first_during_second
    )
    try:
        findings = cti.compare_bound(
            {
                Path("tests/a_test.py"): first_raw,
                Path("tests/b_test.py"): second_raw,
            },
            root_fd,
        )
    finally:
        cti.os.close(root_fd)

    assert observations >= 4
    assert any(
        finding["file"] == "tests/a_test.py"
        and finding["kind"] == "unreadable"
        for finding in findings
    )


def test_integrity_live_reader_rejects_same_inode_mutation_between_reads(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    live = project / "tests" / "test_sample.py"
    live.parent.mkdir(parents=True)
    authored = b"def test_sample():\n    assert True\n"
    live.write_bytes(authored)
    original_inode = live.stat().st_ino
    root_fd = cti._open_absolute_directory_no_follow(project, "project root")
    real_read_all = cti._read_all
    reads = 0

    def mutate_after_first_read(descriptor):
        nonlocal reads
        raw = real_read_all(descriptor)
        reads += 1
        if reads == 1:
            live.write_bytes(b"def test_sample():\n    assert None\n")
            assert live.stat().st_ino == original_inode
        return raw

    monkeypatch.setattr(cti, "_read_all", mutate_after_first_read)
    try:
        findings = cti.compare_bound(
            {Path("tests/test_sample.py"): authored}, root_fd
        )
    finally:
        cti.os.close(root_fd)

    assert reads == 2
    assert findings[0]["kind"] == "unreadable"
    assert "bytes changed" in findings[0]["detail"]


def test_integrity_legacy_compare_rejects_symlinked_live_ancestor(tmp_path):
    project = tmp_path / "project"
    baseline = tmp_path / "baseline"
    authored = b"def test_sample():\n    assert True\n"
    baseline_file = baseline / "tests" / "suite" / "test_sample.py"
    baseline_file.parent.mkdir(parents=True)
    baseline_file.write_bytes(authored)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "test_sample.py"
    outside_file.write_bytes(authored)
    suite = project / "tests" / "suite"
    suite.parent.mkdir(parents=True)
    suite.symlink_to(outside, target_is_directory=True)

    findings = cti.compare(baseline, project)

    assert findings
    assert findings[0]["kind"] == "unreadable"
    assert outside_file.read_bytes() == authored


def test_integrity_legacy_compare_rejects_project_root_replacement(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    live = project / "tests" / "test_sample.py"
    live.parent.mkdir(parents=True)
    authored = b"def test_sample():\n    assert True\n"
    live.write_bytes(authored)
    baseline = tmp_path / "baseline"
    baseline_file = baseline / "tests" / "test_sample.py"
    baseline_file.parent.mkdir(parents=True)
    baseline_file.write_bytes(authored)
    saved = tmp_path / "saved-project"
    real_read = cti._read_project_observation
    replaced = False

    def replace_root_after_read(root_fd, relative):
        nonlocal replaced
        raw = real_read(root_fd, relative)
        if not replaced:
            replaced = True
            project.rename(saved)
            project.mkdir()
        return raw

    monkeypatch.setattr(
        cti, "_read_project_observation", replace_root_after_read
    )

    with pytest.raises(ValueError, match="project root identity changed"):
        cti.compare(baseline, project)
    assert replaced is True


def test_integrity_legacy_compare_accepts_canonicalized_tempfile_roots():
    authored = b"def test_sample():\n    assert True\n"
    with tempfile.TemporaryDirectory(prefix="integrity-legacy-") as raw_root:
        root = Path(raw_root)
        baseline = root / "baseline"
        project = root / "project"
        baseline_file = baseline / "tests" / "test_sample.py"
        live = project / "tests" / "test_sample.py"
        baseline_file.parent.mkdir(parents=True)
        live.parent.mkdir(parents=True)
        baseline_file.write_bytes(authored)
        live.write_bytes(authored)

        assert cti.compare(baseline, project) == []


def _two_visual_baseline_fixture(tmp_path: Path):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "visual-transaction"
    attempt = evidence / "visual" / "diffs" / "attempt-1"
    baselines = project / "tests" / "visual" / "__snapshots__"
    attempt.mkdir(parents=True)
    baselines.mkdir(parents=True)
    actual_one = attempt / "one-actual.png"
    actual_two = attempt / "two-actual.png"
    baseline_one = baselines / "one.png"
    baseline_two = baselines / "two.png"
    actual_one.write_bytes(b"approved one")
    actual_two.write_bytes(b"approved two")
    baseline_one.write_bytes(b"original one")
    baseline_two.write_bytes(b"original two")
    aggregate = {
        "run_id": "visual-transaction",
        "status": "awaiting-human",
        "gates": {"visual": {
            "final_status": "awaiting-human",
            "attempts": [{
                "attempt_n": 1,
                "result": {
                    "extra": {"diffs": [
                        {"baseline_name": "one.png", "actual_path": str(actual_one)},
                        {"baseline_name": "two.png", "actual_path": str(actual_two)},
                    ]},
                    "failures": [],
                },
            }],
            "fix_history": [],
        }},
    }
    _arm_visual_human_review(aggregate, evidence, project)
    args = type("Args", (), {
        "accept_baseline": True,
        "fix_anyway": False,
        "no_tag": True,
    })()
    return (
        project,
        evidence,
        actual_one,
        actual_two,
        baseline_one,
        baseline_two,
        aggregate,
        args,
    )


def test_visual_rollback_failure_preserves_backup_and_reports_unresolved_state(
    tmp_path, monkeypatch
):
    (
        project,
        evidence,
        _actual_one,
        _actual_two,
        baseline_one,
        baseline_two,
        aggregate,
        args,
    ) = _two_visual_baseline_fixture(tmp_path)
    real_replace = lc._replace_visual_destination

    def fail_second_replace(*call_args, **call_kwargs):
        if Path(call_args[2]) == baseline_two:
            raise OSError("second promotion fault")
        return real_replace(*call_args, **call_kwargs)

    real_exchange = lc._atomic_visual_exchange
    exchange_calls = 0

    def fail_rollback_exchange(*call_args, **call_kwargs):
        nonlocal exchange_calls
        exchange_calls += 1
        if exchange_calls == 2:
            raise OSError("rollback replace fault")
        return real_exchange(*call_args, **call_kwargs)

    monkeypatch.setattr(lc, "_replace_visual_destination", fail_second_replace)
    monkeypatch.setattr(lc, "_atomic_visual_exchange", fail_rollback_exchange)
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(
        lc,
        "cascade_remaining",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("unresolved rollback must never cascade")
        ),
    )

    assert lc._resolve_visual_human_review(
        args, aggregate, evidence, project
    ) == lc.EXIT_FAIL
    assert baseline_one.read_bytes() == b"approved one"
    assert baseline_two.read_bytes() == b"original two"
    resolution = aggregate["gates"]["visual"]["human_review_resolution"]
    recovery = resolution["rollback_recovery"]
    assert resolution["unresolved_rollback_count"] == 1
    assert recovery["status"] == "unresolved"
    assert Path(recovery["transaction_dir"]).is_dir()
    entry = recovery["destinations"][0]
    assert entry["destination"] == str(baseline_one)
    assert entry["backup_sha256"] == hashlib.sha256(b"original one").hexdigest()
    assert Path(entry["backup_path"]).read_bytes() == b"original one"
    assert entry["swap_sha256"] == hashlib.sha256(b"original one").hexdigest()
    assert Path(entry["swap_path"]).read_bytes() == b"original one"
    durable = json.loads((evidence / "report.json").read_text())
    assert durable["terminal_failure"]["rollback_recovery"] == recovery


def test_visual_post_rename_fsync_fault_is_journaled_and_rolled_back(
    tmp_path, monkeypatch
):
    project, evidence, baseline, aggregate, args = _visual_fault_fixture(tmp_path)
    real_exchange = lc._atomic_visual_exchange
    real_fsync = lc.os.fsync
    renamed = False
    injected = False

    def observe_promotion(*call_args, **call_kwargs):
        nonlocal renamed
        result = real_exchange(*call_args, **call_kwargs)
        renamed = True
        return result

    def fail_first_post_rename_fsync(descriptor):
        nonlocal injected
        if renamed and not injected and stat.S_ISDIR(lc.os.fstat(descriptor).st_mode):
            injected = True
            raise OSError("post-rename fsync fault")
        return real_fsync(descriptor)

    monkeypatch.setattr(lc, "_atomic_visual_exchange", observe_promotion)
    monkeypatch.setattr(lc.os, "fsync", fail_first_post_rename_fsync)
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(
        lc,
        "cascade_remaining",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("post-rename fault must not cascade")
        ),
    )

    assert lc._resolve_visual_human_review(
        args, aggregate, evidence, project
    ) == lc.EXIT_FAIL
    assert injected is True
    assert baseline.read_bytes() == b"original pixels"
    resolution = aggregate["gates"]["visual"]["human_review_resolution"]
    assert resolution["rolled_back_count"] == 1
    assert "rollback_recovery" not in resolution


def test_visual_atomic_exchange_preserves_final_instruction_promotion_writer(
    tmp_path, monkeypatch
):
    project, evidence, baseline, aggregate, args = _visual_fault_fixture(tmp_path)
    real_exchange = lc._atomic_visual_exchange
    injected = False
    durable_transaction: dict | None = None

    def race_at_exchange(source_fd, source, destination_fd, destination):
        nonlocal injected, durable_transaction
        if not injected:
            injected = True
            report = json.loads((evidence / "report.json").read_text())
            durable_transaction = report.get("visual_resolution_transaction")
            raced = ".concurrent-promotion"
            descriptor = lc.os.open(
                raced,
                lc.os.O_WRONLY | lc.os.O_CREAT | lc.os.O_EXCL,
                0o600,
                dir_fd=destination_fd,
            )
            try:
                lc.os.write(descriptor, b"concurrent promotion bytes")
                lc.os.fsync(descriptor)
            finally:
                lc.os.close(descriptor)
            lc.os.rename(
                raced,
                destination,
                src_dir_fd=destination_fd,
                dst_dir_fd=destination_fd,
            )
        return real_exchange(source_fd, source, destination_fd, destination)

    monkeypatch.setattr(lc, "_atomic_visual_exchange", race_at_exchange)
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(
        lc,
        "cascade_remaining",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("raced promotion must not cascade")
        ),
    )

    assert lc._resolve_visual_human_review(
        args, aggregate, evidence, project
    ) == lc.EXIT_FAIL
    assert injected is True
    assert baseline.read_bytes() == b"concurrent promotion bytes"
    assert durable_transaction is not None
    transaction_entry = durable_transaction["destinations"][0]
    assert transaction_entry["destination"] == str(baseline)
    assert transaction_entry["publication_mode"] == "exchange"
    assert transaction_entry["staged_state"]["sha256"] == hashlib.sha256(
        b"approved pixels"
    ).hexdigest()
    assert transaction_entry["destination_parent_state"]["device"] > 0


def test_visual_rollback_exchange_retains_writer_racing_after_final_check(
    tmp_path, monkeypatch
):
    (
        project,
        evidence,
        _actual_one,
        _actual_two,
        baseline_one,
        baseline_two,
        aggregate,
        args,
    ) = _two_visual_baseline_fixture(tmp_path)
    real_replace = lc._replace_visual_destination

    def fail_second_replace(*call_args, **call_kwargs):
        if Path(call_args[2]) == baseline_two:
            raise OSError("force rollback")
        return real_replace(*call_args, **call_kwargs)

    real_exchange = lc._atomic_visual_exchange
    exchange_calls = 0

    def race_at_rollback(source_fd, source, destination_fd, destination):
        nonlocal exchange_calls
        exchange_calls += 1
        if exchange_calls == 2:
            raced = ".concurrent-rollback"
            descriptor = lc.os.open(
                raced,
                lc.os.O_WRONLY | lc.os.O_CREAT | lc.os.O_EXCL,
                0o600,
                dir_fd=source_fd,
            )
            try:
                lc.os.write(descriptor, b"concurrent rollback bytes")
                lc.os.fsync(descriptor)
            finally:
                lc.os.close(descriptor)
            lc.os.rename(
                raced,
                source,
                src_dir_fd=source_fd,
                dst_dir_fd=source_fd,
            )
        return real_exchange(source_fd, source, destination_fd, destination)

    monkeypatch.setattr(lc, "_replace_visual_destination", fail_second_replace)
    monkeypatch.setattr(lc, "_atomic_visual_exchange", race_at_rollback)
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)

    assert lc._resolve_visual_human_review(
        args, aggregate, evidence, project
    ) == lc.EXIT_FAIL
    assert baseline_one.read_bytes() == b"concurrent rollback bytes"
    assert baseline_two.read_bytes() == b"original two"
    recovery = aggregate["gates"]["visual"]["human_review_resolution"][
        "rollback_recovery"
    ]
    entry = recovery["destinations"][0]
    assert entry["destination_state"]["sha256"] == hashlib.sha256(
        b"concurrent rollback bytes"
    ).hexdigest()
    assert entry["swap_sha256"] == hashlib.sha256(b"original one").hexdigest()
    assert Path(entry["swap_path"]).read_bytes() == b"original one"


def test_visual_missing_rollback_no_replace_preserves_racing_writer(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "visual-missing-race"
    actual = evidence / "visual" / "diffs" / "attempt-1" / "new-actual.png"
    actual.parent.mkdir(parents=True)
    actual.write_bytes(b"approved new baseline")
    baseline = project / "tests" / "visual" / "__snapshots__" / "new.png"
    aggregate = {
        "run_id": "visual-missing-race",
        "status": "awaiting-human",
        "gates": {"visual": {
            "final_status": "awaiting-human",
            "attempts": [{
                "attempt_n": 1,
                "result": {
                    "extra": {"diffs": [{
                        "baseline_name": "new.png",
                        "actual_path": str(actual),
                    }]},
                    "failures": [],
                },
            }],
            "fix_history": [],
        }},
    }
    _arm_visual_human_review(aggregate, evidence, project)
    args = type("Args", (), {
        "accept_baseline": True, "fix_anyway": False, "no_tag": True,
    })()
    real_move = lc._atomic_visual_move_no_replace
    move_calls = 0

    def race_at_rollback(source_fd, source, destination_fd, destination):
        nonlocal move_calls
        move_calls += 1
        if move_calls == 2:
            raced = ".concurrent-missing-rollback"
            descriptor = lc.os.open(
                raced,
                lc.os.O_WRONLY | lc.os.O_CREAT | lc.os.O_EXCL,
                0o600,
                dir_fd=source_fd,
            )
            try:
                lc.os.write(descriptor, b"concurrent missing bytes")
                lc.os.fsync(descriptor)
            finally:
                lc.os.close(descriptor)
            lc.os.rename(
                raced,
                source,
                src_dir_fd=source_fd,
                dst_dir_fd=source_fd,
            )
        return real_move(source_fd, source, destination_fd, destination)

    monkeypatch.setattr(lc, "_atomic_visual_move_no_replace", race_at_rollback)
    monkeypatch.setattr(
        lc,
        "begin_confirmation_sweep",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("force missing rollback")
        ),
    )
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)

    assert lc._resolve_visual_human_review(
        args, aggregate, evidence, project
    ) == lc.EXIT_FAIL
    assert baseline.read_bytes() == b"concurrent missing bytes"
    recovery = aggregate["gates"]["visual"]["human_review_resolution"][
        "rollback_recovery"
    ]
    entry = recovery["destinations"][0]
    assert entry["destination_state"]["sha256"] == hashlib.sha256(
        b"concurrent missing bytes"
    ).hexdigest()
    assert entry["swap_problem"] == "swap slot is missing"


def test_visual_preflight_rejects_cross_device_before_atomic_mutation(
    tmp_path, monkeypatch
):
    project, evidence, baseline, aggregate, args = _visual_fault_fixture(tmp_path)
    monkeypatch.setattr(
        lc,
        "_preflight_visual_transaction_entry",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ValueError("different filesystems")
        ),
    )
    monkeypatch.setattr(
        lc,
        "_atomic_visual_exchange",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("cross-device preflight must precede mutation")
        ),
    )
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)

    assert lc._resolve_visual_human_review(
        args, aggregate, evidence, project
    ) == lc.EXIT_FAIL
    assert baseline.read_bytes() == b"original pixels"


def test_visual_unsupported_atomic_exchange_fails_closed_without_overwrite(
    tmp_path, monkeypatch
):
    project, evidence, baseline, aggregate, args = _visual_fault_fixture(tmp_path)
    monkeypatch.setattr(
        lc,
        "_atomic_visual_exchange",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("atomic primitive unsupported")
        ),
    )
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)

    assert lc._resolve_visual_human_review(
        args, aggregate, evidence, project
    ) == lc.EXIT_FAIL
    assert baseline.read_bytes() == b"original pixels"
    assert not aggregate["gates"]["visual"]["human_review_resolution"].get(
        "rollback_recovery"
    )


def test_visual_atomic_success_followed_by_exception_is_inferred_and_rolled_back(
    tmp_path, monkeypatch
):
    project, evidence, baseline, aggregate, args = _visual_fault_fixture(tmp_path)
    real_exchange = lc._atomic_visual_exchange
    calls = 0

    def succeed_then_raise(*call_args, **call_kwargs):
        nonlocal calls
        calls += 1
        result = real_exchange(*call_args, **call_kwargs)
        if calls == 1:
            raise OSError("exception after successful atomic exchange")
        return result

    monkeypatch.setattr(lc, "_atomic_visual_exchange", succeed_then_raise)
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)

    assert lc._resolve_visual_human_review(
        args, aggregate, evidence, project
    ) == lc.EXIT_FAIL
    assert calls == 2
    assert baseline.read_bytes() == b"original pixels"
    resolution = aggregate["gates"]["visual"]["human_review_resolution"]
    assert resolution["rolled_back_count"] == 1
    assert "rollback_recovery" not in resolution


@pytest.mark.parametrize("reviewed_present", [True, False])
def test_visual_approval_rejects_live_prestate_drift_before_first_replace(
    tmp_path, monkeypatch, reviewed_present
):
    project = tmp_path / "project"
    evidence = project / "tests" / "_evidence" / "visual-prestate"
    actual = evidence / "visual" / "diffs" / "attempt-1" / "calendar-actual.png"
    actual.parent.mkdir(parents=True)
    actual.write_bytes(b"approved")
    baseline = project / "tests" / "visual" / "__snapshots__" / "calendar.png"
    if reviewed_present:
        baseline.parent.mkdir(parents=True)
        baseline.write_bytes(b"reviewed original")
    aggregate = {
        "status": "awaiting-human",
        "gates": {"visual": {
            "final_status": "awaiting-human",
            "attempts": [{
                "attempt_n": 1,
                "result": {
                    "extra": {"diffs": [{
                        "baseline_name": "calendar.png",
                        "actual_path": str(actual),
                    }]},
                    "failures": [],
                },
            }],
            "fix_history": [],
        }},
    }
    _arm_visual_human_review(aggregate, evidence, project)
    baseline.parent.mkdir(parents=True, exist_ok=True)
    drift = b"concurrent replacement" if reviewed_present else b"concurrent creation"
    baseline.write_bytes(drift)
    args = type("Args", (), {
        "accept_baseline": True, "fix_anyway": False, "no_tag": True,
    })()
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(
        lc,
        "cascade_remaining",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("drifted baseline must not cascade")
        ),
    )

    assert lc._resolve_visual_human_review(
        args, aggregate, evidence, project
    ) == lc.EXIT_FAIL
    assert baseline.read_bytes() == drift
    resolution = aggregate["gates"]["visual"]["human_review_resolution"]
    assert resolution["promoted_count"] == 0
    assert "human-reviewed pre-state" in resolution["skipped_promotions"][0]["reason"]


def test_visual_rechecks_each_destination_immediately_before_replace(
    tmp_path, monkeypatch
):
    (
        project,
        evidence,
        _actual_one,
        _actual_two,
        baseline_one,
        baseline_two,
        aggregate,
        args,
    ) = _two_visual_baseline_fixture(tmp_path)
    real_replace = lc._replace_visual_destination

    def drift_second_at_last_check(*call_args, **call_kwargs):
        destination = Path(call_args[2])
        if destination == baseline_two:
            destination.write_bytes(b"concurrent second")
        return real_replace(*call_args, **call_kwargs)

    monkeypatch.setattr(
        lc, "_replace_visual_destination", drift_second_at_last_check
    )
    monkeypatch.setattr(lc, "write_summary", lambda *_args: None)
    monkeypatch.setattr(
        lc,
        "cascade_remaining",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("last-check drift must not cascade")
        ),
    )

    assert lc._resolve_visual_human_review(
        args, aggregate, evidence, project
    ) == lc.EXIT_FAIL
    assert baseline_one.read_bytes() == b"original one"
    assert baseline_two.read_bytes() == b"concurrent second"
    resolution = aggregate["gates"]["visual"]["human_review_resolution"]
    assert resolution["rolled_back_count"] == 1
    assert resolution["unresolved_rollback_count"] == 1
    assert resolution["rollback_recovery"]["destinations"][0][
        "destination"
    ] == str(baseline_two)


def test_skill_docs_match_controller_terminal_and_visual_contracts():
    skill = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    loop = (
        SKILL_DIR / "references/loop-protocol.md"
    ).read_text(encoding="utf-8")
    gates = (
        SKILL_DIR / "references/gates.md"
    ).read_text(encoding="utf-8")
    smith = (
        SKILL_DIR / "references/test-smith.md"
    ).read_text(encoding="utf-8")
    prompts = (
        SKILL_DIR / "references/fix-prompts.md"
    ).read_text(encoding="utf-8")
    order = "[" + ", ".join(lc.ALL_GATES) + "]"

    assert "Clear any stale locks" not in skill
    assert "Lets other gates continue" not in skill
    assert "3 gates × 3 attempts" not in skill
    assert "8 × 3" not in skill
    assert "there is no absolute global call ceiling" in " ".join(skill.split())
    assert order in loop
    for stale in (
        "move to next gate",
        "skip to next un-run gate",
        "Other gates may still run",
        "circuit-breaks AND no other gate is auto-fixable",
    ):
        assert stale not in loop
    assert "## Security gate" in gates
    assert "Never edits test files unless" not in gates
    assert "New baselines auto-created on first run count as a pass" not in gates
    assert "First run auto-creates the baselines (that's a pass)" not in smith
    assert "attempt {attempt_n} of 3 before circuit-breaker" not in prompts
    assert "suppression is genuinely needed" not in prompts
    assert "with no contract (no git, or an old run)" not in skill
    assert "cascade remaining gates" not in loop
    assert "The breaker is the only escape valve" not in loop
    assert "Phase 1 reserves four directory slots for future gates" not in gates
    assert "wire `mutmut`/Stryker" not in skill
    assert "mutation, visual, a11y, console — Phase 3" not in prompts

    visual_header = (
        SKILL_DIR / "scripts/run_visual.py"
    ).read_text(encoding="utf-8").split('"""', 2)[1]
    assert "Auto-creates missing baselines" not in visual_header
    assert "a generated baseline can enter" in visual_header




# ---------------------------------------------------------------------------
# Build 0.5.0: mutation, a11y and console run when the project has their tools
# ---------------------------------------------------------------------------

def _free_port() -> int:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _js_project(root: Path, config: str) -> Path:
    (root / "node_modules" / "@playwright" / "test").mkdir(parents=True)
    (root / "package.json").write_text("{}", encoding="utf-8")
    (root / "playwright.config.ts").write_text(config, encoding="utf-8")
    return root


def _webserver_config(url: str) -> str:
    return (
        "import { defineConfig } from '@playwright/test';\n"
        f"export default defineConfig({{ use: {{ baseURL: '{url}' }},\n"
        f"  webServer: {{ command: 'node server.js', url: '{url}' }} }});\n"
    )


def test_scanner_target_is_the_playwright_webserver_on_a_free_loopback_port(tmp_path):
    url = f"http://127.0.0.1:{_free_port()}"
    project = _js_project(tmp_path / "project", _webserver_config(url))
    assert ra.self_started_target(project, "js") == ("webserver", url, "")


def test_scanner_target_refuses_an_origin_something_already_listens_on(tmp_path):
    import socket

    with socket.socket() as squatter:
        squatter.bind(("127.0.0.1", 0))
        squatter.listen()
        url = f"http://127.0.0.1:{squatter.getsockname()[1]}"
        project = _js_project(tmp_path / "project", _webserver_config(url))
        mode, base_url, reason = ra.self_started_target(project, "js")
    assert (mode, base_url) == ("", None)
    assert "already listening" in reason and url in reason


@pytest.mark.parametrize(
    "config,local_runner,expected",
    [
        (_webserver_config("http://127.0.0.1:4317"), False, "@playwright/test isn't installed"),
        ("export default { use: { baseURL: 'http://127.0.0.1:4317' } };\n", True, "webServer"),
        (_webserver_config("https://staging.example.com"), True, "no loopback"),
        (_webserver_config("http://127.0.0.1:4317/app"), True, "no loopback"),
    ],
)
def test_scanner_target_js_needs_a_local_runner_and_a_loopback_webserver(
    tmp_path, config, local_runner, expected
):
    project = _js_project(tmp_path / "project", config)
    if not local_runner:
        import shutil

        shutil.rmtree(project / "node_modules")
    mode, base_url, reason = ra.self_started_target(project, "js")
    assert (mode, base_url) == ("", None)
    assert expected in reason
    assert "\n" not in reason


def _server_fixture_source(name: str) -> str:
    return (
        "import pytest\n\n\n@pytest.fixture(scope=\"session\")\n"
        f"def {name}(_throwaway_db):\n    yield \"http://127.0.0.1:1\"\n"
    )


def test_scanner_target_python_is_the_project_server_fixture(tmp_path):
    project = tmp_path / "project"
    tests = project / "tests"
    (tests / "_evidence" / "run").mkdir(parents=True)
    # A conftest inside an evidence bundle is not the project's.
    (tests / "_evidence" / "run" / "conftest.py").write_text(
        _server_fixture_source("base_url"), encoding="utf-8"
    )
    mode, _url, reason = ra.self_started_target(project, "py")
    assert mode == "" and "live_server fixture" in reason
    assert ra.server_fixture(project) is None

    # pytest never shows tests/_a11y-scanner.py a fixture from a deeper folder.
    (tests / "e2e").mkdir()
    (tests / "e2e" / "conftest.py").write_text(
        _server_fixture_source("live_server"), encoding="utf-8"
    )
    assert ra.server_fixture(project) is None

    # The Test-Smith scaffolds live_server; pytest-playwright's name wins when both exist.
    (tests / "conftest.py").write_text(_server_fixture_source("live_server"), encoding="utf-8")
    assert ra.self_started_target(project, "py") == ("fixture", None, "")
    assert ra.server_fixture(project) == "live_server"
    (project / "conftest.py").write_text(_server_fixture_source("base_url"), encoding="utf-8")
    assert ra.server_fixture(project) == "base_url"


def _scanner_project(tmp_path, monkeypatch, module, *, fixture: bool):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    (project / "tests").mkdir(parents=True)
    (project / "tests" / "_test-routes.txt").write_text("/ | home\n", encoding="utf-8")
    if fixture:
        (project / "tests" / "conftest.py").write_text(
            "import pytest\n\n@pytest.fixture(scope='session')\n"
            "def base_url():\n    yield 'http://127.0.0.1:1'\n",
            encoding="utf-8",
        )
    evidence.mkdir()
    (evidence / "plan.json").write_text(
        json.dumps({"change_class": "frontend-only"}), encoding="utf-8"
    )
    monkeypatch.setenv("BASE_URL", "")
    monkeypatch.delenv("TEST_SIGNIN_PATH", raising=False)
    monkeypatch.setattr(module, "_detect_runner", lambda _root: "py")
    if module is ra:
        monkeypatch.setattr(
            module, "check_tool",
            lambda *_a, **_k: {"installed": True, "via": "axe-playwright-python"},
        )
    monkeypatch.setattr(
        sys, "argv",
        ["runner", "--project-root", str(project), "--evidence-dir", str(evidence)],
    )
    return project, evidence / module.GATE_NAME


@pytest.mark.parametrize("module", [ra, rc])
def test_scanner_without_a_server_its_tests_start_skips_in_one_line(
    tmp_path, monkeypatch, module
):
    _project, gate = _scanner_project(tmp_path, monkeypatch, module, fixture=False)
    monkeypatch.setattr(
        module, "run_subprocess",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not scan")),
    )
    assert module.main() == 0
    report = json.loads((gate / "report.json").read_text())
    assert report["status"] == "skip"
    assert report["summary"].startswith("skipped: no server the tests start themselves")
    assert "\n" not in report["summary"]


def _write_scanner_receipt(module, gate: Path, base_url: str) -> None:
    route = {"route": "/", "name": "home", "final_url": base_url + "/", "http_status": 200}
    if module is ra:
        (gate / "violations.json").write_text(
            json.dumps([{**route, "violations": []}]), encoding="utf-8"
        )
    else:
        (gate / "events.json").write_text(
            json.dumps({"version": 1, "routes": [{**route, "error": None}], "events": []}),
            encoding="utf-8",
        )


@pytest.mark.parametrize("module", [ra, rc])
def test_scanner_fixture_mode_runs_pytest_and_binds_the_reported_address(
    tmp_path, monkeypatch, module
):
    project, gate = _scanner_project(tmp_path, monkeypatch, module, fixture=True)
    seen = {}

    def run(cmd, **kwargs):
        seen["cmd"], seen["env"] = cmd, kwargs["env"]
        (gate / "base-url.txt").write_text("http://127.0.0.1:5123", encoding="utf-8")
        _write_scanner_receipt(module, gate, "http://127.0.0.1:5123")
        return 0, "1 passed", ""

    monkeypatch.setattr(module, "run_subprocess", run)
    assert module.main() == 0
    report = json.loads((gate / "report.json").read_text())
    assert report["status"] == "pass", report["summary"]
    assert seen["cmd"][1:3] == ["-m", "pytest"]
    assert seen["cmd"][-1].endswith(("_a11y-scanner.py", "_console-capture.py"))
    assert seen["env"]["BASE_URL"] == ""
    assert seen["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
    assert seen["env"]["SCANNER_FIXTURE"] == "base_url"
    assert report["extra"]["server"] == "fixture"
    assert report["extra"]["base_url"] == "http://127.0.0.1:5123"
    assert report["extra"]["routes_expected"] == 1
    ok, why = lc.receipt_ok(module.GATE_NAME, report)
    assert ok, why
    assert not (project / "tests" / "_a11y-scanner.py").exists()
    assert not (project / "tests" / "_console-capture.py").exists()


def test_scanner_fixture_mode_errors_when_the_fixture_reports_no_address(
    tmp_path, monkeypatch
):
    _project, gate = _scanner_project(tmp_path, monkeypatch, ra, fixture=True)

    def run(_cmd, **_kwargs):
        _write_scanner_receipt(ra, gate, "http://127.0.0.1:1")
        return 0, "", ""

    monkeypatch.setattr(ra, "run_subprocess", run)
    assert ra.main() == 1
    report = json.loads((gate / "report.json").read_text())
    assert report["status"] == "error"
    assert "server fixture" in report["summary"]


@pytest.mark.parametrize("module", [ra, rc])
def test_scanner_fixture_mode_skips_a_non_loopback_address(tmp_path, monkeypatch, module):
    _project, gate = _scanner_project(tmp_path, monkeypatch, module, fixture=True)

    def run(_cmd, **_kwargs):
        # The template reports the address and declines to scan it.
        (gate / "base-url.txt").write_text("https://live.example.com", encoding="utf-8")
        return 0, "1 passed", ""

    monkeypatch.setattr(module, "run_subprocess", run)
    assert module.main() == 0
    report = json.loads((gate / "report.json").read_text())
    assert report["status"] == "skip"
    assert "https://live.example.com" in report["summary"]
    assert "loopback" in report["summary"] and "\n" not in report["summary"]


def test_a11y_webserver_mode_imports_the_project_config_and_scans_its_origin(
    tmp_path, monkeypatch
):
    url = f"http://127.0.0.1:{_free_port()}"
    project = _js_project(tmp_path / "project", _webserver_config(url))
    evidence = tmp_path / "evidence"
    (project / "tests").mkdir()
    (project / "tests" / "_test-routes.txt").write_text("/ | home\n", encoding="utf-8")
    evidence.mkdir()
    (evidence / "plan.json").write_text(
        json.dumps({"change_class": "frontend-only"}), encoding="utf-8"
    )
    gate = evidence / "a11y"
    monkeypatch.setenv("BASE_URL", "")
    monkeypatch.setattr(ra, "_detect_runner", lambda _root: "js")
    monkeypatch.setattr(
        ra, "check_tool",
        lambda *_a, **_k: {"installed": True, "via": "node_modules/@axe-core/playwright"},
    )
    monkeypatch.setattr(ra, "which", lambda _name: "/test-bin/npx")
    seen = {}

    def run(cmd, **kwargs):
        config = Path(next(arg for arg in cmd if str(arg).startswith("--config="))[9:])
        seen["config_name"], seen["config"] = config.name, config.read_text()
        seen["env"] = kwargs["env"]
        _write_scanner_receipt(ra, gate, url)
        return 0, "", ""

    monkeypatch.setattr(ra, "run_subprocess", run)
    monkeypatch.setattr(
        sys, "argv",
        ["run_a11y", "--project-root", str(project), "--evidence-dir", str(evidence)],
    )
    assert ra.main() == 0
    report = json.loads((gate / "report.json").read_text())
    assert report["status"] == "pass", report["summary"]
    assert report["extra"]["server"] == "webserver"
    assert seen["env"]["BASE_URL"] == url
    assert seen["config_name"] == "a11y-scanner.playwright.config.ts"
    config_path = json.dumps((project / "playwright.config.ts").resolve().as_posix())
    assert f"import projectConfig from {config_path};" in seen["config"]
    assert "webServer:" in seen["config"] and "cwd:" in seen["config"]
    assert not (gate / "a11y-scanner.playwright.config.ts").exists()


@pytest.mark.parametrize(
    "template,entry",
    [("a11y-scanner-spec.py", "test_a11y_scan"),
     ("console-capture-spec.py", "test_console_capture")],
)
def test_python_scanner_templates_never_scan_a_non_loopback_fixture_address(
    tmp_path, monkeypatch, template, entry
):
    import importlib.util

    spec = importlib.util.spec_from_file_location("scanner_template", ra.TEMPLATES / template)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("A11Y_OUT_DIR", str(tmp_path))
    monkeypatch.setenv("CONSOLE_OUT_DIR", str(tmp_path))
    monkeypatch.setenv("SCANNER_FIXTURE", "live_server")
    monkeypatch.setattr(
        module, "main", lambda: (_ for _ in ()).throw(AssertionError("must not scan"))
    )

    class Request:
        def __init__(self, address):
            self.address, self.asked = address, []

        def getfixturevalue(self, name):
            self.asked.append(name)
            return self.address

    request = Request("https://live.example.com")
    getattr(module, entry)(request)  # reports the address, never scans it
    assert request.asked == ["live_server"]
    assert (tmp_path / "base-url.txt").read_text() == "https://live.example.com"

    monkeypatch.setattr(module, "main", lambda: 0)
    getattr(module, entry)(Request("http://127.0.0.1:5123"))
    assert (tmp_path / "base-url.txt").read_text() == "http://127.0.0.1:5123"


def _mutation_project(tmp_path, level_name: str):
    project = tmp_path / "project"
    evidence = tmp_path / "evidence"
    project.mkdir()
    evidence.mkdir()
    plan, contract = _canonical_classification(project, level_name=level_name)
    if level_name == "quick":
        plan.update({"change_class": "backend-only", "files": ["tiny.py"]})
        contract["signals"].update({
            "change_class": "backend-only", "n_files": 1, "n_lines": 1,
        })
    lc.write_json(evidence / "plan.json", plan)
    lc.write_json(evidence / "level-contract.json", contract)
    (evidence / "unit").mkdir()
    (evidence / "unit" / "report.json").write_text(
        json.dumps({"status": "pass"}), encoding="utf-8"
    )
    return project, evidence


def _install_project_mutmut(project: Path) -> Path:
    binary = project / ".venv" / "bin" / "mutmut"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    return binary


def test_mutation_unenforced_stage_runs_with_the_project_installed_engine(
    tmp_path, monkeypatch
):
    project, evidence = _mutation_project(tmp_path, "medium")
    binary = _install_project_mutmut(project)
    monkeypatch.setattr(rm, "_current_project_files", lambda *_a: ["app.py"])
    monkeypatch.setattr(
        rm, "check_tool",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("an opted-in run must not probe global engines")
        ),
    )
    seen = {}

    def fake_mutmut(files, _root, _gate, threshold, engine=None):
        seen.update(files=files, threshold=threshold, engine=engine)
        return {"name": "mutmut", "status": "pass", "summary": "score=100.0%",
                "failures": [], "raw_stdout": "", "raw_stderr": ""}

    monkeypatch.setattr(rm, "_run_mutmut", fake_mutmut)
    monkeypatch.setattr(sys, "argv", [
        "run_mutation", "--project-root", str(project), "--evidence-dir", str(evidence),
    ])
    assert rm.main() == 0
    report = json.loads((evidence / "mutation" / "report.json").read_text())
    assert report["status"] == "pass"
    assert seen == {"files": ["app.py"], "threshold": 60, "engine": binary}
    assert report["extra"]["thresholds"]["contract_enforced_now"] is False


def test_mutation_unenforced_stage_without_a_project_engine_skips_in_one_line(
    tmp_path, monkeypatch
):
    project, evidence = _mutation_project(tmp_path, "medium")
    monkeypatch.setattr(sys, "argv", [
        "run_mutation", "--project-root", str(project), "--evidence-dir", str(evidence),
    ])
    assert rm.main() == 0
    report = json.loads((evidence / "mutation" / "report.json").read_text())
    assert report["status"] == "skip"
    assert "no mutation tool of its own" in report["summary"]
    assert "\n" not in report["summary"]


def test_mutation_quick_level_ignores_a_project_engine(tmp_path, monkeypatch):
    project, evidence = _mutation_project(tmp_path, "quick")
    _install_project_mutmut(project)
    monkeypatch.setattr(
        rm, "_run_mutmut",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("quick needs no mutation")),
    )
    monkeypatch.setattr(sys, "argv", [
        "run_mutation", "--project-root", str(project), "--evidence-dir", str(evidence),
    ])
    assert rm.main() == 0
    report = json.loads((evidence / "mutation" / "report.json").read_text())
    assert report["status"] == "skip"
    assert report["summary"] == "skipped: this level doesn't require mutation"


def test_mutmut_isolated_config_copies_whole_source_roots_and_mutates_only_changes(
    tmp_path, monkeypatch
):
    import configparser

    project = tmp_path / "project"
    (project / "app").mkdir(parents=True)
    (project / "app" / "pricing.py").write_text("x = 1\n", encoding="utf-8")
    (project / "app" / "server.py").write_text("y = 2\n", encoding="utf-8")
    (project / "tests").mkdir()
    (project / "tests" / "test_pricing.py").write_text("def test_x(): pass\n", encoding="utf-8")
    binary = _install_project_mutmut(project)
    gate = tmp_path / "gate"
    gate.mkdir()
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1:] == ["run"]:
            parser = configparser.ConfigParser()
            parser.read(Path(kwargs["cwd"]) / "setup.cfg")
            calls.append({
                "source_paths": parser.get("mutmut", "source_paths").split(),
                "only_mutate": parser.get("mutmut", "only_mutate").split(),
                "copied_venv": (Path(kwargs["cwd"]) / ".venv").exists(),
            })
        return 0, "", ""

    monkeypatch.setattr(rm, "run_subprocess", run)
    result = rm._run_mutmut(["app/pricing.py"], project, gate, 60, binary)
    assert result["status"] == "error"  # the fake engine writes no stats receipt
    config = next(call for call in calls if isinstance(call, dict))
    assert config == {
        "source_paths": ["app"], "only_mutate": ["app/pricing.py"], "copied_venv": False,
    }
    assert [str(binary), "results", "--all", "true"] in calls
    assert all(call[0] == str(binary) for call in calls if isinstance(call, list))


def test_stryker_report_moves_from_its_default_path_and_leaves_no_tree_files(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    project.mkdir()
    gate = tmp_path / "gate"
    gate.mkdir()
    monkeypatch.setattr(rm, "which", lambda _name: "/test-bin/npx")
    seen = {}

    def run(args, **_kwargs):
        seen["args"] = args
        report = project / "reports" / "mutation" / "mutation.json"
        report.parent.mkdir(parents=True)
        report.write_text(json.dumps({"files": {"lib/price.js": {"mutants": [
            {"status": "Killed", "mutatorName": "ArithmeticOperator"},
        ]}}}), encoding="utf-8")
        return 0, "", ""

    monkeypatch.setattr(rm, "run_subprocess", run)
    result = rm._run_stryker(["lib/price.js"], project, gate, 70)
    assert result["status"] == "pass", result["summary"]
    assert "--jsonReporter.fileName" not in seen["args"]
    flag = seen["args"].index("--incrementalFile")
    assert seen["args"][flag + 1] == str(gate / "stryker-incremental.json")
    assert (gate / "stryker.json").is_file()
    assert not (project / "reports" / "mutation" / "mutation.json").exists()


# ---------------------------------------------------------------------------
# Build 0.5.0 review: commented-out and conditional webServer, fixture rules,
# the project's pytest config, Stryker's report path, timeout cleanup
# ---------------------------------------------------------------------------

_STOCK_PLAYWRIGHT_CONFIG = """import { defineConfig, devices } from '@playwright/test';

// import dotenv from 'dotenv';
export default defineConfig({
  testDir: './tests',
  use: {
    /* Base URL to use in actions like `await page.goto('/')`. */
    // baseURL: 'http://localhost:3000',
    trace: 'on-first-retry',
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  /* Run your local dev server before starting the tests */
  // webServer: {
  //   command: 'npm run start',
  //   url: 'http://localhost:3000',
  //   reuseExistingServer: !process.env.CI,
  // },
});
"""

_CONDITIONAL_PLAYWRIGHT_CONFIG = """import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './tests',
  use: { baseURL: 'http://127.0.0.1:4317' },
  webServer: process.env.AIOS_NEVER_SET_IN_TESTS ? {
    command: 'node server.js',
    url: 'http://127.0.0.1:4317',
  } : undefined,
});
"""


def test_scanner_target_ignores_a_commented_out_webserver(tmp_path):
    project = _js_project(tmp_path / "project", _STOCK_PLAYWRIGHT_CONFIG)
    mode, base_url, reason = ra.self_started_target(project, "js")
    assert (mode, base_url) == ("", None)
    assert "add a webServer" in reason


def test_strip_js_comments_keeps_urls_and_strings():
    text = "a = 'http://x' // gone\nb = \"/* kept */\" /* gone */ c\n// webServer: {"
    assert common.strip_js_comments(text) == "a = 'http://x' \nb = \"/* kept */\"  c\n"


@pytest.mark.parametrize("module", [ra, rc])
def test_scanner_skips_when_the_webserver_is_undefined_at_runtime(
    tmp_path, monkeypatch, module
):
    url = f"http://127.0.0.1:{_free_port()}"
    project = _js_project(tmp_path / "project", _webserver_config(url))
    _project, gate = _scanner_project(tmp_path, monkeypatch, module, fixture=False)
    monkeypatch.setattr(module, "_detect_runner", lambda _root: "js")
    if module is ra:
        monkeypatch.setattr(
            module, "check_tool",
            lambda *_a, **_k: {"installed": True, "via": "node_modules/@axe-core/playwright"},
        )
    monkeypatch.setattr(sys, "argv", [
        "runner", "--project-root", str(project), "--evidence-dir", str(gate.parent),
    ])

    def run(_cmd, **kwargs):
        assert kwargs["kill_group"] is True
        (gate / ra.NO_WEBSERVER_FILE).write_text("", encoding="utf-8")
        return 1, "", "Error: playwright.config webServer is undefined"

    monkeypatch.setattr(module, "run_subprocess", run)
    assert module.main() == 0
    report = json.loads((gate / "report.json").read_text())
    assert report["status"] == "skip"
    assert "webServer is undefined" in report["summary"]


def _real_playwright_project() -> Path:
    """A project with @playwright/test installed, named by BUILD_TEST_PLAYWRIGHT_PROJECT."""
    import os

    value = os.environ.get("BUILD_TEST_PLAYWRIGHT_PROJECT", "")
    root = Path(value) if value else None
    if not root or not (root / "node_modules" / "@playwright" / "test").is_dir():
        pytest.skip("set BUILD_TEST_PLAYWRIGHT_PROJECT to a project with @playwright/test installed")
    return root


@pytest.mark.parametrize(
    "config", [_STOCK_PLAYWRIGHT_CONFIG, _CONDITIONAL_PLAYWRIGHT_CONFIG],
    ids=["stock-commented-out", "conditional-undefined"],
)
def test_generated_config_under_real_playwright_skips_a_missing_webserver(
    tmp_path, monkeypatch, config
):
    source = _real_playwright_project()
    project = tmp_path / "project"
    (project / "tests").mkdir(parents=True)
    (project / "node_modules").symlink_to(source / "node_modules")
    (project / "package.json").write_text("{}", encoding="utf-8")
    (project / "playwright.config.ts").write_text(config, encoding="utf-8")
    (project / "tests" / "_test-routes.txt").write_text("/ | home\n", encoding="utf-8")
    import shutil

    spec = project / "tests" / "_console-capture.spec.ts"
    shutil.copyfile(rc.TEMPLATES / "console-capture-spec.ts", spec)
    gate = tmp_path / "gate"
    gate.mkdir()

    # The generated config itself, run by real Playwright: it must stop with
    # the marker, never crash on fix(undefined).
    generated = ra._scanner_playwright_config(
        project, gate, "console-capture", project / "playwright.config.ts"
    )
    completed = subprocess.run(
        ["npx", "--no-install", "playwright", "test", str(spec), f"--config={generated}"],
        cwd=project, capture_output=True, text=True, timeout=300,
    )
    output = completed.stdout + completed.stderr
    assert "reading 'cwd'" not in output, output
    assert (gate / ra.NO_WEBSERVER_FILE).exists(), output
    spec.unlink()

    # And the whole console gate, end to end: a skip, never a terminal error.
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "plan.json").write_text(
        json.dumps({"change_class": "frontend-only"}), encoding="utf-8"
    )
    monkeypatch.setenv("BASE_URL", "")
    monkeypatch.setattr(sys, "argv", [
        "run_console", "--project-root", str(project), "--evidence-dir", str(evidence),
    ])
    assert rc.main() == 0
    report = json.loads((evidence / "console" / "report.json").read_text())
    assert report["status"] == "skip", report["summary"]
    assert "webServer" in report["summary"]
    assert not spec.exists()


@pytest.mark.parametrize(
    "fixture_source,expected",
    [
        # pytest-base-url's documented override for a server started by hand.
        ("@pytest.fixture(scope='session')\ndef base_url():\n    return 'http://127.0.0.1:8000'\n",
         None),
        ("@pytest.fixture(scope='session')\ndef base_url():\n    yield 'http://127.0.0.1:8000'\n",
         "base_url"),
        ("@pytest.fixture\ndef live_server():\n    return 'http://127.0.0.1:8000'\n",
         "live_server"),
        ("def live_server():\n    yield 'http://127.0.0.1:8000'\n", None),
    ],
    ids=["base_url-returns", "base_url-yields", "live_server", "not-a-fixture"],
)
def test_server_fixture_rule(tmp_path, fixture_source, expected):
    project = tmp_path / "project"
    (project / "tests").mkdir(parents=True)
    (project / "tests" / "conftest.py").write_text(
        "import pytest\n\n\n" + fixture_source, encoding="utf-8"
    )
    assert ra.server_fixture(project) == expected


def test_fixture_naming_a_listening_address_is_refused(tmp_path):
    import socket

    project = tmp_path / "project"
    (project / "tests").mkdir(parents=True)
    with socket.socket() as squatter:
        squatter.bind(("127.0.0.1", 0))
        squatter.listen()
        port = squatter.getsockname()[1]
        (project / "tests" / "conftest.py").write_text(
            "import pytest\n\n\n@pytest.fixture(scope='session')\ndef live_server():\n"
            f"    yield 'http://127.0.0.1:{port}'\n",
            encoding="utf-8",
        )
        mode, _url, reason = ra.self_started_target(project, "py")
    assert mode == ""
    assert "already listening" in reason and str(port) in reason
    assert ra.self_started_target(project, "py") == ("fixture", None, "")


def test_fixture_mode_pytest_ignores_the_projects_addopts_and_warning_filters(tmp_path):
    project = tmp_path / "project"
    (project / "tests").mkdir(parents=True)
    (project / "pytest.ini").write_text(
        "[pytest]\naddopts = --definitely-not-an-option --cov-fail-under=90\n"
        "filterwarnings = error\n",
        encoding="utf-8",
    )
    spec = project / "tests" / "_a11y-scanner.py"
    spec.write_text(
        "import warnings\n\n\ndef test_scan():\n"
        "    warnings.warn('noisy', DeprecationWarning)\n",
        encoding="utf-8",
    )
    cmd, config = ra.scanner_command("py", "fixture", project, tmp_path, "a11y-scanner", spec)
    assert config is None
    completed = subprocess.run(
        [sys.executable, *cmd[1:]], cwd=project, capture_output=True, text=True, timeout=120,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert not (project / ".pytest_cache").exists()
    assert not (project / ".coverage").exists()


@pytest.mark.parametrize("module", [ra, rc])
def test_fixture_mode_judges_the_scan_by_its_output_not_pytest_exit(
    tmp_path, monkeypatch, module
):
    _project, gate = _scanner_project(tmp_path, monkeypatch, module, fixture=True)

    def run(_cmd, **_kwargs):
        (gate / "base-url.txt").write_text("http://127.0.0.1:5123", encoding="utf-8")
        _write_scanner_receipt(module, gate, "http://127.0.0.1:5123")
        return 1, "1 passed, 1 error (fixture teardown)", ""

    monkeypatch.setattr(module, "run_subprocess", run)
    assert module.main() == 0
    report = json.loads((gate / "report.json").read_text())
    assert report["status"] == "pass", report["summary"]


def _fake_stryker_run(report: Path):
    def run(args, **_kwargs):
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps({"files": {"lib/price.js": {"mutants": [
            {"status": "Killed", "mutatorName": "ArithmeticOperator"},
        ]}}}), encoding="utf-8")
        return 0, "", ""
    return run


def test_stryker_removes_the_report_folders_it_created_and_keeps_existing_ones(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    project.mkdir()
    gate = tmp_path / "gate"
    gate.mkdir()
    monkeypatch.setattr(rm, "which", lambda _name: "/test-bin/npx")
    report = project / "reports" / "mutation" / "mutation.json"
    monkeypatch.setattr(rm, "run_subprocess", _fake_stryker_run(report))
    assert rm._run_stryker(["lib/price.js"], project, gate, 70)["status"] == "pass"
    assert not (project / "reports").exists()

    (project / "reports").mkdir()
    (project / "reports" / "keep.txt").write_text("x", encoding="utf-8")
    assert rm._run_stryker(["lib/price.js"], project, gate, 70)["status"] == "pass"
    assert (project / "reports" / "keep.txt").is_file()
    assert not (project / "reports" / "mutation").exists()


@pytest.mark.parametrize(
    "name,text",
    [
        ("stryker.config.json", '{"testRunner": "command", "jsonReporter": {"fileName": "out/m.json"}}'),
        ("stryker.config.mjs",
         "// jsonReporter: { fileName: 'wrong.json' }\n"
         "export default { jsonReporter: { fileName: 'out/m.json' } };\n"),
    ],
)
def test_stryker_reads_the_report_from_the_projects_configured_path(
    tmp_path, monkeypatch, name, text
):
    project = tmp_path / "project"
    project.mkdir()
    (project / name).write_text(text, encoding="utf-8")
    gate = tmp_path / "gate"
    gate.mkdir()
    monkeypatch.setattr(rm, "which", lambda _name: "/test-bin/npx")
    monkeypatch.setattr(rm, "run_subprocess", _fake_stryker_run(project / "out" / "m.json"))
    result = rm._run_stryker(["lib/price.js"], project, gate, 70)
    assert result["status"] == "pass", result["summary"]
    assert (gate / "stryker.json").is_file()
    assert not (project / "out").exists()


def test_timeout_kills_the_whole_tree_including_a_detached_server(tmp_path):
    import os
    import time

    pidfile = tmp_path / "server.pid"
    # Like Playwright's webServer: a grandchild in a session of its own.
    script = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen(['sleep', '120'], start_new_session=True)\n"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(120)\n"
    )
    started = time.time()
    code, _out, err = common.run_subprocess(
        [sys.executable, "-c", script], timeout=3, kill_group=True
    )
    assert code == 124 and "TIMEOUT" in err
    assert time.time() - started < 30
    pid = int(pidfile.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, 9)
        raise AssertionError("the detached grandchild outlived the timeout")
