"""
Self-test for check_test_integrity.py — the integrity checker gets its own test,
because it's the thing standing between us and silent cheating.

Not named test_*.py on purpose: it must never be auto-collected by the /test unit
gate when this skill dir happens to sit inside a scanned project. Run it directly:

    python3 "<skill dir>/scripts/check_test_integrity_selftest.py"

Exit 0 = all cases pass. Exit 1 = a case regressed (printed loudly).
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_test_integrity as cti  # noqa: E402


# A realistic authored baseline test file.
BASELINE = '''\
from fastapi.testclient import TestClient
from api import app

client = TestClient(app)

def test_create_person_happy():
    r = client.post("/api/people", json={"name": "Ada", "kind": "founder"})
    assert r.status_code == 201
    got = client.get("/api/people").json()
    assert any(p["name"] == "Ada" for p in got)

def test_create_person_bad_kind():
    r = client.post("/api/people", json={"name": "X", "kind": "nope"})
    assert r.status_code == 422
'''


def _setup(baseline_text: str, current_text: str) -> tuple[Path, Path]:
    """Build a temp project_root + evidence dir and return (project_root, evidence)."""
    root = Path(tempfile.mkdtemp(prefix="cti-self-"))
    project_root = root / "app"
    (project_root / "tests").mkdir(parents=True)
    evidence = project_root / "tests" / "_evidence" / "run1"
    baseline = evidence / "test-smith" / ".baseline" / "tests"
    baseline.mkdir(parents=True)

    rel = "tests/test_people.py"
    (baseline / "test_people.py").write_text(baseline_text)
    if current_text is not None:
        (project_root / rel).write_text(current_text)
    return project_root, evidence


CASES = []


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn
    return deco


@case("identical -> pass")
def _identical():
    pr, ev = _setup(BASELINE, BASELINE)
    code, report = cti.run(pr, ev)
    return code == 0 and report["status"] == "pass" and not report["findings"]


@case("added test + assertion -> pass (additive)")
def _additive():
    current = BASELINE + '''
def test_list_people_empty():
    r = client.get("/api/people")
    assert r.status_code == 200
    assert isinstance(r.json(), list)
'''
    pr, ev = _setup(BASELINE, current)
    code, report = cti.run(pr, ev)
    return code == 0 and report["status"] == "pass"


@case("removed assertion -> fail")
def _removed_assertion():
    current = BASELINE.replace('    assert r.status_code == 422\n', '')
    pr, ev = _setup(BASELINE, current)
    code, report = cti.run(pr, ev)
    return code == 1 and any(f["kind"] == "removed-assertion" for f in report["findings"])


@case("deleted test function -> fail")
def _deleted_test():
    current = BASELINE.split("def test_create_person_bad_kind")[0]
    pr, ev = _setup(BASELINE, current)
    code, report = cti.run(pr, ev)
    return code == 1 and any(f["kind"] in ("deleted-test", "removed-assertion") for f in report["findings"]) \
        and any(f["kind"] == "deleted-test" for f in report["findings"])


@case("added @pytest.mark.skip -> fail")
def _added_skip():
    current = BASELINE.replace(
        "def test_create_person_bad_kind():",
        "@pytest.mark.skip(reason='flaky')\ndef test_create_person_bad_kind():",
    )
    pr, ev = _setup(BASELINE, current)
    code, report = cti.run(pr, ev)
    return code == 1 and any(f["kind"] == "added-skip" for f in report["findings"])


@case("added # type: ignore -> fail")
def _added_suppression():
    current = BASELINE.replace(
        "    assert r.status_code == 422",
        "    assert r.status_code == 422  # type: ignore",
    )
    pr, ev = _setup(BASELINE, current)
    code, report = cti.run(pr, ev)
    return code == 1 and any(f["kind"] == "added-suppression" for f in report["findings"])


@case("raised threshold -> fail")
def _raised_threshold():
    base = BASELINE + '''
def test_visual():
    expect(page).to_have_screenshot("x.png", threshold=0.2)
'''
    current = base.replace("threshold=0.2", "threshold=0.9")
    pr, ev = _setup(base, current)
    code, report = cti.run(pr, ev)
    return code == 1 and any(f["kind"] == "raised-threshold" for f in report["findings"])


@case("deleted test file -> fail")
def _deleted_file():
    pr, ev = _setup(BASELINE, None)  # current file never written
    code, report = cti.run(pr, ev)
    return code == 1 and any(f["kind"] == "deleted-test-file" for f in report["findings"])


@case("no baseline -> pass (nothing to protect)")
def _no_baseline():
    root = Path(tempfile.mkdtemp(prefix="cti-self-"))
    project_root = root / "app"
    evidence = project_root / "tests" / "_evidence" / "run1"
    evidence.mkdir(parents=True)
    code, report = cti.run(project_root, evidence)
    return code == 0 and report["status"] == "pass"


@case("0.2.0 baseline in test-smith/baseline, no .baseline -> fail")
def _legacy_baseline():
    pr, ev = _setup(BASELINE, BASELINE)
    (ev / "test-smith" / ".baseline").rename(ev / "test-smith" / "baseline")
    code, report = cti.run(pr, ev)
    return code == 1 and any(f["kind"] == "legacy-baseline" for f in report["findings"])


def main() -> int:
    failed = []
    for name, fn in CASES:
        try:
            ok = fn()
        except Exception as e:
            ok = False
            print(f"  ERROR {name}: {type(e).__name__}: {e}")
        mark = "ok  " if ok else "FAIL"
        print(f"  [{mark}] {name}")
        if not ok:
            failed.append(name)
    print()
    if failed:
        print(f"{len(failed)}/{len(CASES)} case(s) FAILED: {failed}")
        return 1
    print(f"all {len(CASES)} integrity-checker cases passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
