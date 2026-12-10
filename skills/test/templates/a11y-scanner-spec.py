"""
/test — bundled accessibility scanner (Python).

Copied into `tests/_a11y-scanner.py` by `run_a11y.py` at runtime. Reads
routes from `tests/_test-routes.txt`, visits each, runs axe via
`axe-playwright-python`, writes violations to `$A11Y_OUT_DIR/violations.json`.

Env vars:
  A11Y_OUT_DIR  — where to write violations.json (required)
  BASE_URL      — used to resolve root-relative routes
  HEADLESS      — "0" to run headed (default: headless)
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def parse_routes(path: Path) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            route, name = [s.strip() for s in line.split("|", 1)]
        else:
            route, name = line, line
        out.append((route, name))
    return out


def resolve(url: str, base: str | None) -> str:
    if url.startswith("http://") or url.startswith("https://"):
        return url
    if not base:
        return url
    return base.rstrip("/") + "/" + url.lstrip("/")


def main() -> int:
    out_value = os.environ.get("A11Y_OUT_DIR", "").strip()
    if not out_value:
        print("A11Y_OUT_DIR not set", file=sys.stderr)
        return 2
    out_dir = Path(out_value).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    base = os.environ.get("BASE_URL")
    routes = parse_routes(Path("tests/_test-routes.txt"))
    if not routes:
        print("no routes in tests/_test-routes.txt — nothing to scan", file=sys.stderr)
        (out_dir / "violations.json").write_text("[]")
        return 0

    headless = os.environ.get("HEADLESS", "1") != "0"

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright not installed — pip install playwright && playwright install", file=sys.stderr)
        return 3

    # Try axe-playwright-python (the active maintained package)
    axe_factory = None
    try:
        from axe_playwright_python.sync_playwright import Axe  # type: ignore
        axe_factory = lambda page: Axe()
    except ImportError:
        try:
            from axe_playwright import Axe  # type: ignore
            axe_factory = lambda page: Axe()
        except ImportError:
            print("axe-playwright not installed — pip install axe-playwright-python", file=sys.stderr)
            return 3

    aggregated: list[dict] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        for route, name in routes:
            # A fresh page forces a real top-level request even when routes differ
            # only by an SPA hash. Reusing one page can make Playwright return no
            # Response for same-document navigation, which cannot prove HTTP reachability.
            page = context.new_page()
            url = resolve(route, base)
            response = None
            try:
                signin_path = os.environ.get("TEST_SIGNIN_PATH")
                if signin_path and base:
                    page.context.request.get(resolve(signin_path, base), max_redirects=0)
                response = page.goto(url, wait_until="networkidle", timeout=30000)
            except Exception as e:
                aggregated.append({
                    "route": route,
                    "name": name,
                    "final_url": page.url,
                    "http_status": response.status if response else None,
                    "error": str(e),
                    "violations": [],
                })
                page.close()
                continue
            try:
                axe = axe_factory(page)
                results = axe.run(page)
                # Different bindings expose slightly different surfaces — normalize.
                if hasattr(results, "response"):
                    data = results.response
                elif hasattr(results, "to_dict"):
                    data = results.to_dict()
                elif isinstance(results, dict):
                    data = results
                else:
                    raise TypeError("unsupported axe result object")
                if not isinstance(data, dict) or not isinstance(data.get("violations"), list):
                    raise TypeError("axe result has no violations array")
                violations = data["violations"]
                aggregated.append({
                    "route": route,
                    "name": name,
                    "final_url": page.url,
                    "http_status": response.status if response else None,
                    "violations": violations,
                })
            except Exception as e:
                aggregated.append({
                    "route": route,
                    "name": name,
                    "final_url": page.url,
                    "http_status": response.status if response else None,
                    "error": str(e),
                    "violations": [],
                })
            finally:
                page.close()
        context.close()
        browser.close()

    (out_dir / "violations.json").write_text(json.dumps(aggregated, indent=2))
    return 0



def test_a11y_scan(request):
    """Pytest entry, for a project whose own fixture starts its server.

    With no BASE_URL to use, the gate runs this file with pytest and names the
    project's server fixture (`live_server` or `base_url`) in SCANNER_FIXTURE,
    so the scan reaches the server the project's tests start and never one
    left running.
    """
    from urllib.parse import urlsplit

    base_url = request.getfixturevalue(os.environ.get("SCANNER_FIXTURE") or "base_url")
    base_url = base_url if isinstance(base_url, str) else ""
    out_value = os.environ.get("A11Y_OUT_DIR", "").strip()
    if out_value:
        Path(out_value).mkdir(parents=True, exist_ok=True)
        (Path(out_value) / "base-url.txt").write_text(base_url)
    # Never visit an address off this machine. The gate reads base-url.txt and
    # reports the skip.
    if urlsplit(base_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        return
    os.environ["BASE_URL"] = base_url
    assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
