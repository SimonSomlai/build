"""
Acceptance tests for the Phase 1 level engine + contract enforcement.

The level engine decides how hard /test tries and the controller FORCES it, so
this logic is load-bearing. Runs standalone (`python test_level_engine.py`) or
under pytest. No network, no live DB, no git state — pure logic over synthetic
inputs.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import classify_diff as cd  # noqa: E402
import level  # noqa: E402
import loop_controller as lc  # noqa: E402
import run_security as rs  # noqa: E402

FAKE_OPENAI_KEY = "sk-" + "abcdefghijklmnopqrstuvwxyz1"  # split so the security gate's self-scan can't match a literal key


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def level_of(files_content: dict) -> str:
    """Build a contract over synthetic new files (all lines counted as added)."""
    d = Path(tempfile.mkdtemp())
    rels = []
    for rel, content in files_content.items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        rels.append(rel)
    buckets: dict[str, list[str]] = {}
    for f in rels:
        buckets.setdefault(cd.classify_file(f), []).append(f)
    plan = {"files": rels, "buckets": buckets,
            "change_class": cd.compute_change_class(buckets),
            "baseline": "x", "head_commit": "abc"}
    added = {rel: content.splitlines() for rel, content in files_content.items()}
    c = level.build_contract(plan=plan, project_root=d,
                             # Mirrors changed_line_count: test files never size the run.
                             n_lines=sum(v.count("\n") for rel, v in files_content.items()
                                         if cd.classify_file(rel) != "test"),
                             added_lines_by_file=added, ui_present=False,
                             server_bootable=False, spec_present=False)
    return c["level"]


# ---------------------------------------------------------------------------
# level selection
# ---------------------------------------------------------------------------

def test_docs_only_is_quick():
    assert level_of({"docs/x.md": "# hi\n"}) == "quick"


def test_tiny_code_is_quick():
    assert level_of({"a.py": "x = 1\n"}) == "quick"


def test_real_backend_change_is_medium():
    body = "".join(f"line_{i} = {i}\n" for i in range(40))
    assert level_of({"app/service.py": body}) == "medium"


def test_security_token_is_heavy_not_extreme():
    # Reserved: a bare security token is heavy, not extreme.
    assert level_of({"scripts/sponsor_inbox/merge_core.py": "def f(x):\n    return authenticate(x)\n"}) == "heavy"


def test_destructive_sql_is_extreme():
    assert level_of({"scripts/m.sql": "DROP TABLE old;\n"}) == "extreme"


def test_exec_sink_is_extreme():
    assert level_of({"scripts/t.py": "import subprocess\nsubprocess.run(['x'])\n"}) == "extreme"


def test_security_directory_is_extreme():
    assert level_of({"app/security/csp.py": "H = {}\n"}) == "extreme"


def test_security_plus_schema_is_extreme():
    assert level_of({
        "app/svc.py": "def f():\n    return authorize()\n",
        "scripts/m.sql": "ALTER TABLE t ADD COLUMN x TEXT;\n",
    }) == "extreme"


def test_large_diff_is_heavy():
    files = {f"app/mod_{i}.py": "x = 1\n" for i in range(10)}
    assert level_of(files) == "heavy"


def test_authored_tests_do_not_size_the_run():
    # Build 0.2.0's live check: Test-Smith's suite pushed a three-helper change to heavy.
    tests = {f"tests/test_mod_{i}.py": "".join(f"def test_{j}():\n    assert {j}\n" for j in range(60))
             for i in range(10)}
    assert level_of({"app/helpers.py": "def a():\n    return 1\n", **tests}) == "quick"


def test_plain_migration_is_heavy_not_extreme():
    assert level_of({"scripts/migrations/010.sql": "ALTER TABLE t ADD COLUMN note TEXT;\n"}) == "heavy"


def test_max_level_and_rank():
    assert level.max_level("quick", "heavy", "medium") == "heavy"
    assert level.rank("extreme") > level.rank("quick")


# ---------------------------------------------------------------------------
# danger-scan precision (added-lines, comment-skip, test exclusion)
# ---------------------------------------------------------------------------

def test_comment_mentioning_danger_is_benign():
    assert level_of({"a.py": "# be careful with DELETE FROM users\nx = 1\n"}) == "quick"


def test_test_file_destructive_does_not_escalate():
    # A fixture wiping a table is scaffolding, not a production destructive op.
    assert level_of({"tests/test_x.py": "def test_wipe():\n    db.execute('DELETE FROM t')\n"}) in ("quick", "medium")


def test_prod_destructive_with_its_test_is_extreme():
    assert level_of({
        "scripts/cleanup.py": "db.execute('DELETE FROM t')\n",
        "tests/test_cleanup.py": "def test():\n    pass\n",
    }) == "extreme"


# ---------------------------------------------------------------------------
# security pre-screen: hard vs advisory
# ---------------------------------------------------------------------------

def test_security_hard_findings():
    for lines, sig in [
        ([f"K='{FAKE_OPENAI_KEY}'"], "openai-key"),
        (["cur.execute(f'SELECT {x}')"], "f-string-sql"),
    ]:
        hard, _ = rs._scan_file("app/x.py", lines)
        assert any(h["signature"] == sig for h in hard), (lines, sig)


def test_security_advisories_not_hard():
    for lines, sig in [
        (["cur.execute('DELETE FROM t')"], "destructive-sql-no-where"),
        (["run(c, shell=True)"], "shell-true"),
    ]:
        hard, adv = rs._scan_file("app/x.py", lines)
        assert not hard, ("should be advisory", lines)
        assert any(a["signature"] == sig for a in adv), (lines, sig)


def test_security_parameterized_and_comment_benign():
    for lines in [["cur.execute('SELECT * FROM t WHERE id=?', (i,))"],
                  ["# cur.execute(f'DELETE FROM t')"]]:
        hard, _ = rs._scan_file("app/x.py", lines)
        assert not hard, lines


def test_secret_flagged_even_in_test_file():
    hard, _ = rs._scan_file("tests/test_x.py", [f"K='{FAKE_OPENAI_KEY}'"])
    assert any(h["signature"] == "openai-key" for h in hard)


# ---------------------------------------------------------------------------
# controller enforcement
# ---------------------------------------------------------------------------

def test_receipt_ok_unit_hollow_fails():
    ok, _ = lc.receipt_ok("unit", {"status": "pass", "extra": {"collected": 0, "passed": 0}})
    assert not ok
    ok, _ = lc.receipt_ok("unit", {"status": "pass", "extra": {"collected": 12, "passed": 12, "failed": 0, "errors": 0}})
    assert ok


def test_receipt_ok_static_needs_a_checker():
    ok, _ = lc.receipt_ok("static", {"status": "pass", "extra": {"checkers_ran": []}})
    assert not ok
    ok, _ = lc.receipt_ok("static", {"status": "pass", "extra": {"checkers_ran": ["ruff"]}})
    assert ok


def test_enforce_required_skip_becomes_fail():
    r = {"status": "skip", "skip_reason": "mutmut not installed", "summary": "no mutation tools"}
    out = lc.enforce("unit", r, {"unit"})
    assert out["status"] == "fail"
    assert out["enforcement"]["signature"] == "unit:required-skip"


def test_enforce_change_class_skip_is_legit():
    r = {"status": "skip", "skip_reason": "change_class=docs-only", "summary": "skipped"}
    out = lc.enforce("static", r, {"static"})
    assert out["status"] == "skip"  # legitimate not-applicable, not a failure


def test_enforce_hollow_pass_becomes_fail():
    r = {"status": "pass", "extra": {"collected": 0}}
    out = lc.enforce("unit", r, {"unit"})
    assert out["status"] == "fail"
    assert out["enforcement"]["signature"] == "unit:hollow-pass"


def test_enforce_noop_for_unenforced_gate():
    r = {"status": "skip", "summary": "mutmut not installed"}
    out = lc.enforce("mutation", r, {"static", "unit", "security"})
    assert out["status"] == "skip"  # not in enforced set -> untouched


def test_enforced_gate_names_from_contract():
    contract = {"required_stages": [
        {"stage": "static", "enforced_now": True},
        {"stage": "unit", "enforced_now": True},
        {"stage": "security", "enforced_now": True},
        {"stage": "mutation", "enforced_now": False},
        {"stage": "playwright", "enforced_now": False, "applicable": False},
        {"stage": "authoring", "enforced_now": False},
    ]}
    assert set(level.enforced_gate_names(contract)) == {"static", "unit", "security"}


# ---------------------------------------------------------------------------
# standalone runner
# ---------------------------------------------------------------------------

def _run() -> int:
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"  PASS {fn.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL {fn.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"  ERROR {fn.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run())
