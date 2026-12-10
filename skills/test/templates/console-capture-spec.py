"""
/test — bundled console-event capture (Python).

Copied into `tests/_console-capture.py` by `run_console.py` at runtime.
Visits routes from `tests/_test-routes.txt`, attaches a console listener,
writes captured events to `$CONSOLE_OUT_DIR/events.json`.

Env vars:
  CONSOLE_OUT_DIR — where to write events.json (required)
  BASE_URL        — used to resolve root-relative routes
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
    out_value = os.environ.get("CONSOLE_OUT_DIR", "").strip()
    if not out_value:
        print("CONSOLE_OUT_DIR not set", file=sys.stderr)
        return 2
    out_dir = Path(out_value).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    base = os.environ.get("BASE_URL")
    routes = parse_routes(Path("tests/_test-routes.txt"))
    if not routes:
        (out_dir / "events.json").write_text("[]")
        return 0

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright not installed — pip install playwright && playwright install", file=sys.stderr)
        return 3

    events: list[dict] = []
    route_receipts: list[dict] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        for route, name in routes:
            page = context.new_page()
            page_events: list[dict] = []

            def on_console(msg, _route=route, _name=name):
                lvl = msg.type
                if lvl in ("error", "warning"):
                    loc = msg.location or {}
                    page_events.append({
                        "route": _route,
                        "name": _name,
                        "level": lvl,
                        "text": msg.text,
                        "url": loc.get("url"),
                        "line": loc.get("lineNumber"),
                        "column": loc.get("columnNumber"),
                    })

            def on_pageerror(err, _route=route, _name=name):
                page_events.append({
                    "route": _route,
                    "name": _name,
                    "level": "error",
                    "text": str(err),
                    "url": None, "line": None, "column": None,
                    "via": "pageerror",
                })

            page.on("console", on_console)
            page.on("pageerror", on_pageerror)
            url = resolve(route, base)
            response = None
            nav_error = None
            try:
                signin_path = os.environ.get("TEST_SIGNIN_PATH")
                if signin_path and base:
                    page.context.request.get(resolve(signin_path, base), max_redirects=0)
                response = page.goto(url, wait_until="networkidle", timeout=30000)
                # Give late events a chance
                page.wait_for_timeout(500)
            except Exception as e:
                nav_error = str(e)
                page_events.append({"route": route, "name": name, "level": "error",
                                    "text": f"navigation failed: {e}", "via": "nav-error"})
            route_receipts.append({
                "route": route,
                "name": name,
                "final_url": page.url,
                "http_status": response.status if response else None,
                "error": nav_error,
            })
            events.extend(page_events)
            page.close()
        context.close()
        browser.close()

    (out_dir / "events.json").write_text(json.dumps({
        "version": 1,
        "routes": route_receipts,
        "events": events,
    }, indent=2))
    return 0



def test_console_capture(request):
    """Pytest entry, for a project whose own fixture starts its server.

    With no BASE_URL to use, the gate runs this file with pytest and names the
    project's server fixture (`live_server` or `base_url`) in SCANNER_FIXTURE,
    so the scan reaches the server the project's tests start and never one
    left running.
    """
    from urllib.parse import urlsplit

    base_url = request.getfixturevalue(os.environ.get("SCANNER_FIXTURE") or "base_url")
    base_url = base_url if isinstance(base_url, str) else ""
    out_value = os.environ.get("CONSOLE_OUT_DIR", "").strip()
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
