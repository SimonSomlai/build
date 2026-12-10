"""
Accessibility gate.

Runs a bundled scanner spec (axe-playwright) against routes in
`tests/_test-routes.txt`. Reports violations at `serious` + `critical`
severity as failures; `moderate` + `minor` go to `extra.warnings`.

Outputs:
  {evidence_dir}/a11y/report.json
  {evidence_dir}/a11y/stdout.log
  {evidence_dir}/a11y/stderr.log
  {evidence_dir}/a11y/violations.json   (raw axe output, aggregated by route)
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import socket
import sys
from pathlib import Path
from urllib.parse import urljoin, urlsplit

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
    strip_js_comments,
    which,
    write_json,
    write_logs,
)
from run_playwright import (  # noqa: E402
    _loopback_url_problem,
    _playwright_env,
    has_playwright_config,
)


GATE_NAME = "a11y"
TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
ROUTES_FILE = "tests/_test-routes.txt"
SEVERE = ("serious", "critical")
# The file the Python templates write in fixture mode, naming the address the
# project's server fixture handed them.
FIXTURE_BASE_URL_FILE = "base-url.txt"
# The marker the generated JS config writes when the project's webServer turns
# out to be undefined at runtime (commented out, or behind a condition).
NO_WEBSERVER_FILE = "no-webserver"
# Fixtures that start the app and hand back its address: `live_server` is what
# the Test-Smith scaffolds; `base_url` is pytest-playwright's name, and counts
# only when it yields, since pytest-base-url documents a `return`ed fixed URL
# as the way to point tests at a server started by hand.
SERVER_FIXTURES = ("base_url", "live_server")
_WEBSERVER_RE = re.compile(r"\bwebServer\s*:")
_CONFIG_URL_RE = re.compile(r"""\b(?:baseURL|url)\s*:\s*["'](?P<url>https?://[^"']+)["']""")
_FIXED_LOOPBACK_RE = re.compile(r"\b(127\.0\.0\.1|localhost|\[::1\]):(\d{1,5})\b")


def _origin_in_use(url: str) -> bool:
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        with socket.create_connection((parts.hostname, port), timeout=1):
            return True
    except OSError:
        return False


def _server_fixtures(project_root: Path) -> dict[str, list[str]]:
    """The project's server fixtures the scanner can see, with any fixed
    loopback origins their source names.

    Only conftests at or above `tests/_a11y-scanner.py` count: pytest never
    shows that file a fixture from a deeper folder such as `tests/e2e/`.
    """
    found: dict[str, list[str]] = {}
    for path in (project_root / "conftest.py", project_root / "tests" / "conftest.py"):
        try:
            source = path.read_text(errors="ignore") if path.is_file() else ""
            tree = ast.parse(source) if source else None
        except (OSError, SyntaxError, ValueError):
            continue
        for node in tree.body if tree else []:
            if not isinstance(node, ast.FunctionDef) or node.name not in SERVER_FIXTURES:
                continue
            if not any("fixture" in (ast.get_source_segment(source, d) or "")
                       for d in node.decorator_list):
                continue
            yields = any(isinstance(sub, (ast.Yield, ast.YieldFrom)) for sub in ast.walk(node))
            if node.name == "base_url" and not yields:
                continue
            segment = ast.get_source_segment(source, node) or ""
            found[node.name] = [
                f"http://{host}:{port}" for host, port in _FIXED_LOOPBACK_RE.findall(segment)
            ]
    return found


def server_fixture(project_root: Path) -> str | None:
    """The project's own fixture that starts its server: base_url, else live_server."""
    found = _server_fixtures(project_root)
    return next((name for name in SERVER_FIXTURES if name in found), None)


def self_started_target(project_root: Path, runner: str) -> tuple[str, str | None, str]:
    """Find a server the project's own tests start, for when no BASE_URL is given.

    The controller blanks BASE_URL so no gate reaches a live service. The scanners
    may still scan a server the tests start themselves, the same one the playwright
    gate already drives:

    - JS: the Playwright config's `webServer`, at its loopback `baseURL` (or the
      webServer `url`). Nothing may be listening there beforehand, so whatever
      answers is the server Playwright started, never one somebody left running.
    - Python: a `live_server` fixture, or a `base_url` fixture that yields, in
      `tests/conftest.py` or the project's root conftest: the fixture the suite
      boots its server with. A fixed loopback address in its source must not be
      listening beforehand. The address is known once the fixture runs, so it
      comes back as None here.

    Returns (mode, base_url, reason): mode is "webserver", "fixture", or "" with
    the one-line reason the gate skips.
    """
    if runner == "js":
        # The generated config imports the project's own, which needs the
        # project's @playwright/test (Node resolves it up the folder tree).
        if not any(
            (folder / "node_modules" / "@playwright" / "test").is_dir()
            for folder in (project_root, *project_root.parents)
        ):
            return "", None, "@playwright/test isn't installed in the project"
        config = has_playwright_config(project_root)
        # `npm init playwright` writes webServer and baseURL commented out.
        text = strip_js_comments(config.read_text(errors="ignore")) if config else ""
        if not _WEBSERVER_RE.search(text):
            return "", None, (
                "no server the tests start themselves (add a webServer to playwright.config)"
            )
        match = _CONFIG_URL_RE.search(text)
        url = match.group("url") if match else ""
        if not url or _loopback_url_problem(url) or urlsplit(url).path not in ("", "/"):
            return "", None, (
                "playwright.config's webServer has no loopback baseURL or url to scan"
            )
        if _origin_in_use(url):
            return "", None, (
                f"something is already listening at {url}; the gate only scans a server "
                "its own tests start, so stop it and rerun"
            )
        return "webserver", url, ""
    name = server_fixture(project_root)
    if not name:
        return "", None, (
            "no server the tests start themselves (add a live_server fixture, "
            "or a base_url fixture that yields, to tests/conftest.py)"
        )
    for origin in _server_fixtures(project_root)[name]:
        if _origin_in_use(origin):
            return "", None, (
                f"something is already listening at {origin}, which the {name} fixture "
                "names; the gate only scans a server its own tests start, so stop it and rerun"
            )
    return "fixture", None, ""


def post_run_skip_reason(server: str, gate_dir: Path) -> str | None:
    """A reason to skip that only shows once the scanner has run, or None."""
    if server == "webserver" and (gate_dir / NO_WEBSERVER_FILE).exists():
        return (
            "playwright.config's webServer is undefined when the tests run, "
            "so there's no server the tests start themselves"
        )
    path = gate_dir / FIXTURE_BASE_URL_FILE
    if server == "fixture" and not path.is_symlink() and path.is_file():
        base_url = path.read_text(errors="ignore").strip()
        if base_url and _loopback_url_problem(base_url):
            return (
                f"the server fixture gave {base_url}, which isn't on this machine "
                "(loopback), so there's nothing safe to scan"
            )
    return None


def fixture_route_contract(
    project_root: Path, gate_dir: Path
) -> tuple[list[dict], str | None, str | None]:
    """Rebuild the route contract on the address the server fixture reported.

    Returns (contract, base_url, error)."""
    path = gate_dir / FIXTURE_BASE_URL_FILE
    base_url = None
    if not path.is_symlink() and path.is_file():
        base_url = path.read_text(errors="ignore").strip() or None
    if not base_url:
        return [], None, "the server fixture never reported an address"
    contract, problems = _safe_route_contract(project_root, base_url)
    if problems:
        return [], base_url, (
            f"the server fixture's address {base_url} is unusable: " + "; ".join(problems)
        )
    return contract, base_url, None


def scanner_command(
    runner: str, server: str, project_root: Path, gate_dir: Path, stem: str, spec_path: Path
) -> tuple[list, Path | None]:
    """The scanner's command line, and the gate-owned Playwright config it uses."""
    if runner == "js":
        project_config = has_playwright_config(project_root) if server == "webserver" else None
        config = _scanner_playwright_config(project_root, gate_dir, stem, project_config)
        return [which("npx"), "--no-install", "playwright", "test", str(spec_path),
                f"--config={config}",
                "--reporter=json", f"--output={gate_dir / 'playwright-output'}"], config
    if server == "fixture":
        # pytest runs the template's test function, which asks the project's own
        # server fixture (named in SCANNER_FIXTURE) for the address.
        # The project's ini still applies (its pythonpath, its conftest), but
        # not its addopts (coverage floors, -x) or warning filters, which
        # judge the project's own suite, not this scan. The scan's own output
        # file decides the result.
        return [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                "-p", "no:warnings", "-o", "addopts=", "-o", "required_plugins=",
                f"--rootdir={project_root}", str(spec_path)], None
    return [sys.executable, str(spec_path)], None


def _has_routes(project_root: Path) -> bool:
    return (project_root / ROUTES_FILE).exists()


def _detect_runner(project_root: Path) -> str:
    if (project_root / "package.json").exists() and check_tool("playwright-js", project_root=project_root)["installed"]:
        return "js"
    if check_tool("playwright-python")["installed"]:
        return "py"
    return ""


def _copy_template(runner: str, project_root: Path) -> tuple[Path, tuple[bytes, int] | None]:
    if runner == "js":
        src = TEMPLATES / "a11y-scanner-spec.ts"
        dst = project_root / "tests" / "_a11y-scanner.spec.ts"
    else:
        src = TEMPLATES / "a11y-scanner-spec.py"
        dst = project_root / "tests" / "_a11y-scanner.py"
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
    # Reuse run_playwright's resolution (env → playwright.config.* → test file constants)
    if "BASE_URL" in os.environ:
        return os.environ.get("BASE_URL") or None
    for name in ("playwright.config.ts", "playwright.config.js", "playwright.config.mjs"):
        cfg = project_root / name
        if cfg.exists():
            import re
            m = re.search(r"""baseURL\s*:\s*["'](?P<url>https?://[^"']+)["']""", cfg.read_text(errors="ignore"))
            if m:
                return m.group("url")
    # Grep test files in project tests/ for BASE_URL = "..."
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


def _scanner_playwright_config(
    project_root: Path, gate_dir: Path, stem: str, project_config: Path | None = None
) -> Path:
    """Create a fresh gate-owned config that collects the generated spec.

    Playwright applies gitignore/testMatch before CLI file filters. The
    explicit config keeps the ephemeral spec collectable and forces one worker
    even when the project enables fullyParallel.

    With `project_config` (webServer mode) the config imports the project's own
    and keeps its `webServer` and `use`, so Playwright starts the project's
    server and launches its browser the way the project's tests do. The
    webServer runs from the project's directory, not this one.
    """
    suffix = "ts" if project_config else "cjs"
    config = gate_dir / f"{stem}.playwright.config.{suffix}"
    if config.is_symlink() or config.is_file():
        config.unlink(missing_ok=True)
    elif config.exists():
        shutil.rmtree(config)
    tests_dir = (project_root / "tests").resolve().as_posix()
    spec_name = f"_{stem}.spec.ts"
    if project_config:
        project_dir = project_config.resolve().parent.as_posix()
        source = (
            "import * as fs from 'fs';\n"
            "import * as path from 'path';\n"
            f"import projectConfig from {json.dumps(project_config.resolve().as_posix())};\n"
            "const base: any = projectConfig;\n"
            f"const projectDir = {json.dumps(project_dir)};\n"
            "const fix = (s: any) => ({ ...s, cwd: s.cwd ? path.resolve(projectDir, s.cwd) : projectDir });\n"
            "const servers = (Array.isArray(base.webServer) ? base.webServer : [base.webServer])"
            ".filter(Boolean);\n"
            # A webServer that's undefined at runtime (behind a condition) means
            # no server to start: leave a marker and stop before any scan.
            "if (!servers.length) {\n"
            f"  fs.writeFileSync({json.dumps((gate_dir / NO_WEBSERVER_FILE).as_posix())}, '');\n"
            "  throw new Error('playwright.config webServer is undefined: no server to scan');\n"
            "}\n"
            "export default {"
            f"testDir: {json.dumps(tests_dir)}, "
            f"testMatch: {json.dumps('**/' + spec_name)}, "
            "respectGitIgnore: false, fullyParallel: false, workers: 1, "
            "use: { ...(base.use || {}), baseURL: process.env.BASE_URL }, "
            "webServer: servers.map(fix)};\n"
        )
    else:
        source = (
            "module.exports = {"
            f"testDir: {json.dumps(tests_dir)}, "
            f"testMatch: {json.dumps('**/' + spec_name)}, "
            "respectGitIgnore: false, fullyParallel: false, workers: 1};\n"
        )
    with config.open("x", encoding="utf-8") as handle:
        handle.write(source)
    return config


def _configured_routes(project_root: Path) -> list[tuple[str, str]]:
    routes: list[tuple[str, str]] = []
    for raw in (project_root / ROUTES_FILE).read_text(errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            route, name = [part.strip() for part in line.split("|", 1)]
        else:
            route = name = line
        routes.append((route, name))
    return routes


def _safe_route_contract(
    project_root: Path, base_url: str | None
) -> tuple[list[dict], list[str]]:
    problems: list[str] = []
    configured = _configured_routes(project_root)
    if not configured:
        return [], ["configured route set is empty"]
    if not base_url:
        return [], ["BASE_URL is required for exact route validation"]
    base_problem = _loopback_url_problem(base_url)
    base = urlsplit(base_url)
    invalid_port = False
    try:
        base.port
    except ValueError:
        invalid_port = True
    if (
        base_problem is not None
        or base.username is not None
        or base.password is not None
        or base.scheme not in {"http", "https"}
        or base.hostname not in {"localhost", "127.0.0.1", "::1"}
        or base.path not in {"", "/"}
        or base.query
        or base.fragment
        or invalid_port
    ):
        return [], ["BASE_URL must use an HTTP(S) loopback origin"]
    signin_path = os.environ.get("TEST_SIGNIN_PATH")
    if signin_path:
        signin = urlsplit(signin_path)
        if (
            signin.scheme
            or signin.netloc
            or not signin_path.startswith("/")
            or signin_path.startswith("//")
            or "\\" in signin_path
        ):
            problems.append("TEST_SIGNIN_PATH must be root-relative")
    contract: list[dict] = []
    for route, name in configured:
        parsed = urlsplit(route)
        if parsed.scheme or parsed.netloc or route.startswith("//") or "\\" in route:
            problems.append(f"route must be root-relative, not absolute: {route}")
            continue
        if not route.startswith("/"):
            problems.append(f"route is not root-relative: {route}")
            continue
        expected = urlsplit(urljoin(base_url.rstrip("/") + "/", route.lstrip("/")))
        contract.append({
            "route": route,
            "name": name,
            "expected_url": expected.geturl(),
        })
    if len({(entry["route"], entry["name"]) for entry in contract}) != len(contract):
        problems.append("configured routes contain duplicates")
    return contract, problems


def _route_receipt_problems(contract: list[dict], receipts: object) -> list[str]:
    if not isinstance(receipts, list):
        return ["route receipt is not an array"]
    if len(receipts) != len(contract) or not contract:
        return ["route receipt does not cover the exact nonempty configured route set"]
    problems: list[str] = []
    expected_by_key = {(entry["route"], entry["name"]): entry for entry in contract}
    seen: set[tuple[str, str]] = set()
    for receipt in receipts:
        if not isinstance(receipt, dict):
            problems.append("route receipt contains a non-object entry")
            continue
        key = (receipt.get("route"), receipt.get("name"))
        expected = expected_by_key.get(key)
        if expected is None or key in seen:
            problems.append(f"route receipt has unexpected/duplicate identity: {key!r}")
            continue
        seen.add(key)
        final_url = receipt.get("final_url")
        status = receipt.get("http_status")
        if receipt.get("error"):
            problems.append(f"route {key[0]} reported navigation/scanner error")
        if not isinstance(final_url, str) or not final_url:
            problems.append(f"route {key[0]} has no final URL")
            continue
        observed_url = urlsplit(final_url)
        expected_url = urlsplit(expected["expected_url"])
        def effective_port(parsed) -> int | None:
            if parsed.port is not None:
                return parsed.port
            return 443 if parsed.scheme == "https" else 80 if parsed.scheme == "http" else None

        if (
            observed_url.scheme,
            observed_url.hostname,
            effective_port(observed_url),
            observed_url.path,
            observed_url.query,
            observed_url.fragment,
        ) != (
            expected_url.scheme,
            expected_url.hostname,
            effective_port(expected_url),
            expected_url.path,
            expected_url.query,
            expected_url.fragment,
        ):
            problems.append(f"route {key[0]} finished at an unexpected URL/origin/path")
        if not isinstance(status, int) or not 200 <= status < 300:
            problems.append(f"route {key[0]} has no successful HTTP response")
    if seen != set(expected_by_key):
        problems.append("route receipt identities are incomplete")
    return problems


def _a11y_receipt_problems(receipts: object) -> list[str]:
    """Require an actual axe result array for every route, even when clean."""
    if not isinstance(receipts, list):
        return ["a11y receipt is not an array"]
    problems: list[str] = []
    for route in receipts:
        if not isinstance(route, dict):
            continue
        violations = route.get("violations")
        if not isinstance(violations, list):
            problems.append(f"route {route.get('route')} has no violations array")
            continue
        for violation in violations:
            if (
                not isinstance(violation, dict)
                or not isinstance(violation.get("id"), str)
                or not isinstance(violation.get("nodes"), list)
            ):
                problems.append(f"route {route.get('route')} has a malformed axe violation")
                break
    return problems


def _flatten_violations(aggregated: list[dict], project_root: Path) -> tuple[list[dict], dict]:
    """Convert axe's per-route output into (failures, warnings_summary)."""
    failures: list[dict] = []
    warnings: list[dict] = []
    counts = {"critical": 0, "serious": 0, "moderate": 0, "minor": 0, "error": 0}
    for entry in aggregated:
        route = entry.get("route") or entry.get("name") or ""
        if entry.get("error"):
            counts["error"] += 1
            failures.append(failure(
                name=f"a11y::{route}::scanner-error",
                detail=f"scanner errored on this route: {entry['error']}",
                location=route,
            ))
            failures[-1]["rule_code"] = "scanner-error"
            continue
        for v in entry.get("violations") or []:
            impact = (v.get("impact") or "").lower()
            counts[impact] = counts.get(impact, 0) + len(v.get("nodes") or [])
            for node in v.get("nodes") or []:
                target = node.get("target") or []
                sel = " ".join(target) if isinstance(target, list) else str(target)
                rec = {
                    "name": f"a11y::{route}::{v.get('id', 'rule')}",
                    "detail": v.get("help") or v.get("description") or "a11y violation",
                    "location": route,
                    "route": route,
                    "rule_id": v.get("id"),
                    "rule_code": v.get("id"),
                    "target_selector": sel,
                    "impact": impact or "unknown",
                    "help_url": v.get("helpUrl"),
                }
                if impact in SEVERE:
                    failures.append(rec)
                else:
                    warnings.append(rec)
    stamp_signatures(failures, "a11y", hints={"project_root": str(project_root)})
    return failures, {"warnings": warnings, "counts": counts}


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
                               duration_s=0.0,
                               summary="plan.json missing"))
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

    if not _has_routes(project_root):
        write_json(gate_dir / "report.json",
                   gate_result(GATE_NAME, "skip",
                               start_time=iso_now(), end_time=iso_now(),
                               duration_s=0.0,
                               summary=f"skipped: {ROUTES_FILE} missing",
                               skip_reason=f"create {ROUTES_FILE} to enable a11y scanning — see the /test skill's templates/test-routes.example.txt"))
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

    axe_avail = check_tool("axe-playwright", project_root=project_root)
    runner_axe_installed = axe_avail["installed"] and (
        (runner == "js" and axe_avail.get("via") == "node_modules/@axe-core/playwright")
        or (runner == "py" and axe_avail.get("via") == "axe-playwright-python")
    )
    if not runner_axe_installed:
        hint = (
            "npm install --save-dev @axe-core/playwright"
            if runner == "js" else "pip install axe-playwright-python"
        )
        write_json(gate_dir / "report.json",
                   gate_result(GATE_NAME, "skip",
                               start_time=iso_now(), end_time=iso_now(),
                               duration_s=0.0,
                               summary=f"skipped: axe-playwright not installed",
                               skip_reason=hint))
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

    # A fixture's address is known only once it runs, so a placeholder loopback
    # origin checks the route shapes now and the contract is rebuilt after.
    route_contract, route_contract_problems = _safe_route_contract(
        project_root, base_url or "http://127.0.0.1"
    )
    if route_contract_problems:
        write_json(
            gate_dir / "report.json",
            gate_result(
                GATE_NAME,
                "error",
                start_time=iso_now(),
                end_time=iso_now(),
                duration_s=0.0,
                summary="unsafe or invalid route contract: " + "; ".join(route_contract_problems),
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
    env = {**_playwright_env(base_url), "A11Y_OUT_DIR": str(gate_dir)}
    if server == "fixture":
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["SCANNER_FIXTURE"] = server_fixture(project_root) or ""
    signin_path = os.environ.get("TEST_SIGNIN_PATH")
    if signin_path:
        env["TEST_SIGNIN_PATH"] = signin_path

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    violations_path = gate_dir / "violations.json"
    violations_path.unlink(missing_ok=True)
    (gate_dir / FIXTURE_BASE_URL_FILE).unlink(missing_ok=True)
    (gate_dir / NO_WEBSERVER_FILE).unlink(missing_ok=True)
    scanner_config = None
    with Stopwatch() as sw:
        try:
            cmd, scanner_config = scanner_command(
                runner, server, project_root, gate_dir, "a11y-scanner", spec_path
            )
            code, out, err = run_subprocess(
                cmd, cwd=project_root, timeout=900, env=env, kill_group=True
            )
            stdout_chunks.append(out or "")
            stderr_chunks.append(err or "")
        finally:
            _restore_template(spec_path, prior_spec)
            if scanner_config is not None:
                scanner_config.unlink(missing_ok=True)

    aggregated: object = None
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
    elif violations_path.exists():
        try:
            aggregated = read_json(violations_path)
            if not isinstance(aggregated, list):
                raise ValueError("violations.json root is not an array")
        except Exception as exc:
            receipt_error = f"violations.json is unparseable or malformed: {exc}"
    else:
        receipt_error = "fresh violations.json was not produced"
    route_problems = (
        _route_receipt_problems(route_contract, aggregated)
        + _a11y_receipt_problems(aggregated)
        if receipt_error is None else []
    )
    normalized = aggregated if isinstance(aggregated, list) else []
    failures, warnings = _flatten_violations(normalized, project_root)

    status: str
    # In fixture mode pytest's exit code also reflects the project's own
    # fixtures and teardown; the scan's output file is the verdict.
    if code != 0 and (server != "fixture" or receipt_error or not violations_path.is_file()):
        status = "error"
        summary = f"axe scanner crashed (exit {code}) — see stderr.log"
    elif receipt_error or route_problems:
        status = "error"
        summary = receipt_error or "invalid route receipt: " + "; ".join(route_problems)
    elif failures:
        status = "fail"
        summary = (
            f"{len(failures)} severe (critical+serious) violation(s); "
            f"counts: {warnings['counts']}"
        )
    else:
        status = "pass"
        summary = f"no severe a11y violations; counts: {warnings['counts']}"

    write_logs(gate_dir, "\n\n".join(stdout_chunks), "\n\n".join(stderr_chunks))

    result = gate_result(
        GATE_NAME, status,
        start_time=sw.start_iso, end_time=sw.end_iso, duration_s=sw.duration_s,
        summary=summary,
        artifacts=[str(violations_path), str(gate_dir / "stdout.log"), str(gate_dir / "stderr.log")],
        failures=failures,
        tools=[{"name": "axe-playwright", "status": "pass" if status != "error" else "error",
                "summary": f"runner={runner} routes={len(route_contract) if status != 'error' else 0}"}],
        extra={
            "runner": runner,
            "routes_scanned": len(route_contract) if status != "error" else 0,
            "routes_expected": len(route_contract),
            "route_receipt_problems": route_problems,
            "warnings": warnings["warnings"][:50],
            "counts_by_impact": warnings["counts"],
            "base_url": base_url,
            "server": server,
            "nested_receipts": ([{
                "type": "a11y-route-report",
                "path": str(violations_path.resolve()),
                "sha256": hashlib.sha256(violations_path.read_bytes()).hexdigest(),
                "records": len(normalized),
            }] if status != "error" and violations_path.is_file() else []),
        },
    )
    write_json(gate_dir / "report.json", result)
    return 0 if status in ("pass", "skip") else 1


if __name__ == "__main__":
    raise SystemExit(main())
