"""
Console-error capture gate.

Visits routes in `tests/_test-routes.txt`, captures `console.error` and
`pageerror` events as failures. `console.warn` is info-only (extra.warnings).

Outputs:
  {evidence_dir}/console/report.json
  {evidence_dir}/console/stdout.log
  {evidence_dir}/console/stderr.log
  {evidence_dir}/console/events.json    (raw aggregated events)
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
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
    write_json,
    write_logs,
)
from run_a11y import (  # noqa: E402
    FIXTURE_BASE_URL_FILE,
    NO_WEBSERVER_FILE,
    _route_receipt_problems,
    _safe_route_contract,
    fixture_route_contract,
    post_run_skip_reason,
    scanner_command,
    self_started_target,
    server_fixture,
)
from run_playwright import _playwright_env  # noqa: E402


GATE_NAME = "console"
TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
ROUTES_FILE = "tests/_test-routes.txt"


def _detect_runner(project_root: Path) -> str:
    if (project_root / "package.json").exists() and check_tool("playwright-js", project_root=project_root)["installed"]:
        return "js"
    if check_tool("playwright-python")["installed"]:
        return "py"
    return ""


def _copy_template(runner: str, project_root: Path) -> tuple[Path, tuple[bytes, int] | None]:
    if runner == "js":
        src = TEMPLATES / "console-capture-spec.ts"
        dst = project_root / "tests" / "_console-capture.spec.ts"
    else:
        src = TEMPLATES / "console-capture-spec.py"
        dst = project_root / "tests" / "_console-capture.py"
    if dst.is_symlink() or (dst.exists() and not dst.is_file()):
        raise RuntimeError(f"generated scanner path is not a regular file: {dst}")
    prior = (dst.read_bytes(), dst.stat().st_mode & 0o7777) if dst.is_file() else None
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    return dst, prior


def _restore_template(path: Path, prior: tuple[bytes, int] | None) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)
    if prior is None:
        return
    else:
        content, mode = prior
        path.write_bytes(content)
        os.chmod(path, mode)


def _resolve_base_url(project_root: Path) -> str | None:
    if "BASE_URL" in os.environ:
        return os.environ.get("BASE_URL") or None
    for name in ("playwright.config.ts", "playwright.config.js", "playwright.config.mjs"):
        cfg = project_root / name
        if cfg.exists():
            import re
            m = re.search(r"""baseURL\s*:\s*["'](?P<url>https?://[^"']+)["']""", cfg.read_text(errors="ignore"))
            if m:
                return m.group("url")
    tests_dir = project_root / "tests"
    if tests_dir.exists():
        import re
        for f in tests_dir.glob("*.py"):
            try:
                m = re.search(r"""BASE_URL\s*=\s*["'](?P<url>https?://[^"']+)["']""", f.read_text(errors="ignore"))
                if m:
                    return m.group("url")
            except Exception:
                continue
    return None


def _split_events(events: list[dict], project_root: Path) -> tuple[list[dict], list[dict]]:
    errors: list[dict] = []
    warnings: list[dict] = []
    for ev in events:
        lvl = (ev.get("level") or "").lower()
        rec = {
            "name": f"console::{ev.get('route', '?')}::{lvl}",
            "detail": ev.get("text") or "(no message)",
            "location": f"{ev.get('url') or ev.get('route') or ''}:{ev.get('line') or 0}",
            "route": ev.get("route") or "",
            "level": lvl,
            "text": ev.get("text") or "",
            "via": ev.get("via"),
        }
        if lvl == "error":
            errors.append(rec)
        else:
            warnings.append(rec)
    stamp_signatures(errors, "console", hints={"project_root": str(project_root)})
    return errors, warnings


def _event_receipt_problems(contract: list[dict], events: object) -> list[str]:
    if not isinstance(events, list):
        return ["console events receipt is not an array"]
    allowed = {(entry["route"], entry["name"]) for entry in contract}
    problems: list[str] = []
    for event in events:
        if not isinstance(event, dict):
            problems.append("console events receipt contains a non-object entry")
            continue
        if (event.get("route"), event.get("name")) not in allowed:
            problems.append("console event is not bound to a configured route")
        if event.get("level") not in {"error", "warning"}:
            problems.append("console event has an invalid level")
        if not isinstance(event.get("text"), str):
            problems.append("console event has no text")
    return problems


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
                               duration_s=0.0, summary="plan.json missing"))
        return 1
    plan = read_json(plan_path)
    cc = plan.get("change_class") or "unknown"
    if cc in ("docs-only", "backend-only", "no-diff"):
        write_json(gate_dir / "report.json",
                   gate_result(GATE_NAME, "skip",
                               start_time=iso_now(), end_time=iso_now(),
                               duration_s=0.0,
                               summary=f"skipped: change_class={cc}",
                               skip_reason=f"change_class={cc}"))
        write_logs(gate_dir, "", "")
        return 0

    if not (project_root / ROUTES_FILE).exists():
        write_json(gate_dir / "report.json",
                   gate_result(GATE_NAME, "skip",
                               start_time=iso_now(), end_time=iso_now(),
                               duration_s=0.0,
                               summary=f"skipped: {ROUTES_FILE} missing",
                               skip_reason=f"create {ROUTES_FILE} (see the /test skill's templates/test-routes.example.txt)"))
        write_logs(gate_dir, "", "")
        return 0

    runner = _detect_runner(project_root)
    if not runner:
        write_json(gate_dir / "report.json",
                   gate_result(GATE_NAME, "skip",
                               start_time=iso_now(), end_time=iso_now(),
                               duration_s=0.0,
                               summary="no Playwright detected",
                               skip_reason="install @playwright/test (JS) or playwright (Python)"))
        write_logs(gate_dir, "", "")
        return 0

    server = "env"
    base_url = _resolve_base_url(project_root)
    if not base_url:
        server, base_url, reason = self_started_target(project_root, runner)
        if not server:
            write_json(gate_dir / "report.json",
                       gate_result(GATE_NAME, "skip",
                                   start_time=iso_now(), end_time=iso_now(),
                                   duration_s=0.0,
                                   summary=f"skipped: {reason}",
                                   skip_reason=reason))
            write_logs(gate_dir, "", "")
            return 0

    # A fixture's address is known only once it runs (see run_a11y).
    route_contract, contract_problems = _safe_route_contract(
        project_root, base_url or "http://127.0.0.1"
    )
    if contract_problems:
        write_json(
            gate_dir / "report.json",
            gate_result(
                GATE_NAME,
                "error",
                start_time=iso_now(),
                end_time=iso_now(),
                duration_s=0.0,
                summary="unsafe or invalid route contract: " + "; ".join(contract_problems),
            ),
        )
        write_logs(gate_dir, "", "")
        return 1

    try:
        spec_path, prior_spec = _copy_template(runner, project_root)
    except Exception as exc:
        write_json(
            gate_dir / "report.json",
            gate_result(
                GATE_NAME, "error", start_time=iso_now(), end_time=iso_now(),
                duration_s=0.0, summary=f"could not materialize scanner spec: {exc}",
            ),
        )
        return 1
    env = {**_playwright_env(base_url), "CONSOLE_OUT_DIR": str(gate_dir)}
    if server == "fixture":
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["SCANNER_FIXTURE"] = server_fixture(project_root) or ""
    signin_path = os.environ.get("TEST_SIGNIN_PATH")
    if signin_path:
        env["TEST_SIGNIN_PATH"] = signin_path

    events_path = gate_dir / "events.json"
    events_path.unlink(missing_ok=True)
    (gate_dir / FIXTURE_BASE_URL_FILE).unlink(missing_ok=True)
    (gate_dir / NO_WEBSERVER_FILE).unlink(missing_ok=True)
    scanner_config = None
    with Stopwatch() as sw:
        try:
            cmd, scanner_config = scanner_command(
                runner, server, project_root, gate_dir, "console-capture", spec_path
            )
            code, out, err = run_subprocess(
                cmd, cwd=project_root, timeout=600, env=env, kill_group=True
            )
        finally:
            _restore_template(spec_path, prior_spec)
            if scanner_config is not None:
                scanner_config.unlink(missing_ok=True)

    payload: object = None
    receipt_error = None
    late_skip = post_run_skip_reason(server, gate_dir)
    if late_skip:
        write_json(gate_dir / "report.json",
                   gate_result(GATE_NAME, "skip",
                               start_time=sw.start_iso, end_time=sw.end_iso,
                               duration_s=sw.duration_s,
                               summary=f"skipped: {late_skip}",
                               skip_reason=late_skip))
        write_logs(gate_dir, out or "", err or "")
        return 0
    if server == "fixture":
        route_contract, base_url, receipt_error = fixture_route_contract(project_root, gate_dir)
    if receipt_error:
        pass  # the fixture's address is unusable, so no receipt can be checked
    elif events_path.is_file():
        try:
            payload = read_json(events_path)
            if not isinstance(payload, dict) or payload.get("version") != 1:
                raise ValueError("root is not a version-1 object")
            if not isinstance(payload.get("routes"), list):
                raise ValueError("routes is not an array")
            if not isinstance(payload.get("events"), list):
                raise ValueError("events is not an array")
        except Exception as exc:
            receipt_error = f"events.json is unparseable or malformed: {exc}"
    else:
        receipt_error = "fresh events.json was not produced"
    route_receipts = payload.get("routes", []) if isinstance(payload, dict) else []
    events = payload.get("events", []) if isinstance(payload, dict) else []
    receipt_problems = []
    if receipt_error is None:
        receipt_problems.extend(_route_receipt_problems(route_contract, route_receipts))
        receipt_problems.extend(_event_receipt_problems(route_contract, events))
    errors, warnings = _split_events(events, project_root)

    # In fixture mode pytest's exit code also reflects the project's own
    # fixtures and teardown; the scan's output file is the verdict.
    if code != 0 and (server != "fixture" or receipt_error or not events_path.is_file()):
        status = "error"
        summary = f"console capture crashed (exit {code}) — see stderr.log"
    elif receipt_error or receipt_problems:
        status = "error"
        summary = receipt_error or "invalid console route/event receipt: " + "; ".join(receipt_problems)
    elif errors:
        status = "fail"
        summary = f"{len(errors)} console error(s) across {len(route_receipts)} route(s); {len(warnings)} warning(s)"
    else:
        status = "pass"
        summary = f"no console errors; {len(warnings)} warning(s); {len(route_receipts)} route(s) visited"

    write_logs(gate_dir, out or "", err or "")

    result = gate_result(
        GATE_NAME, status,
        start_time=sw.start_iso, end_time=sw.end_iso, duration_s=sw.duration_s,
        summary=summary,
        artifacts=[str(events_path), str(gate_dir / "stdout.log"), str(gate_dir / "stderr.log")],
        failures=errors,
        tools=[{"name": "playwright-console", "status": status,
                "summary": f"runner={runner} events={len(events)} routes={len(route_receipts)}"}],
        extra={
            "runner": runner,
            "warnings": warnings[:50],
            "routes_visited": len(route_receipts) if status != "error" else 0,
            "routes_expected": len(route_contract),
            "route_receipt_problems": receipt_problems,
            "base_url": base_url,
            "server": server,
            "nested_receipts": ([{
                "type": "console-route-report",
                "path": str(events_path.resolve()),
                "sha256": hashlib.sha256(events_path.read_bytes()).hexdigest(),
                "records": len(route_receipts),
            }] if status != "error" and events_path.is_file() else []),
        },
    )
    write_json(gate_dir / "report.json", result)
    return 0 if status in ("pass", "skip") else 1


if __name__ == "__main__":
    raise SystemExit(main())
