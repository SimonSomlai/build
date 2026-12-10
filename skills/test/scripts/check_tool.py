"""
Tool-availability checker for Phase 3 gates.

Each new gate (mutation, a11y, console, visual) consults this module to
decide whether to run or skip with an install hint. Skips here are NOT
failures — Phase 4 will turn the hints into auto-installs.

Public surface:

    check(tool: str) -> {
        "installed": bool,
        "version": str | None,
        "install_hint": str,
        "via": str,   # how the check resolved (binary path, package, etc.)
    }

Known tools:
    - stryker            (JS/TS mutation testing)
    - mutmut             (Python mutation testing)
    - axe-playwright     (axe a11y bindings — JS or Python)
    - playwright-js      (the JS playwright runner)
    - playwright-python  (the Python playwright bindings)
    - pytest             (pytest binary)
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import run_subprocess, which  # noqa: E402


_VERSION_RE = re.compile(r"(\d+\.\d+(?:\.\d+)?)")


def _try_version(cmd: list[str], cwd: Path | None = None) -> str | None:
    code, out, err = run_subprocess(cmd, cwd=cwd, timeout=15)
    blob = (out or "") + " " + (err or "")
    if code in (0, 1):  # some tools print version then exit 1
        m = _VERSION_RE.search(blob)
        if m:
            return m.group(1)
    return None


def _check_stryker(project_root: Path | None = None) -> dict:
    npx = which("npx")
    pkg = (project_root / "package.json") if project_root else None
    has_pkg = bool(pkg and pkg.exists())
    if not npx:
        return {
            "installed": False,
            "version": None,
            "install_hint": "Install Node.js (npx), then: npm install --save-dev @stryker-mutator/core",
            "via": "no npx on PATH",
        }
    if not has_pkg:
        return {
            "installed": False,
            "version": None,
            "install_hint": "No package.json in project root — Stryker requires a Node project.",
            "via": "no package.json",
        }
    # Try local install first
    ver = _try_version([npx, "--no-install", "stryker", "--version"], cwd=project_root)
    if ver:
        return {"installed": True, "version": ver, "install_hint": "", "via": "npx stryker"}
    return {
        "installed": False,
        "version": None,
        "install_hint": "npm install --save-dev @stryker-mutator/core",
        "via": "stryker not in node_modules",
    }


def _check_mutmut() -> dict:
    binary = which("mutmut")
    if binary:
        ver = _try_version(["mutmut", "version"]) or _try_version(["mutmut", "--version"])
        return {"installed": True, "version": ver or "unknown", "install_hint": "", "via": binary}
    # Fall back to `python -m mutmut`
    ver = _try_version([sys.executable, "-m", "mutmut", "version"])
    if ver:
        return {"installed": True, "version": ver, "install_hint": "", "via": "python -m mutmut"}
    return {
        "installed": False,
        "version": None,
        "install_hint": "pip install mutmut",
        "via": "mutmut not on PATH",
    }


def _check_axe_playwright(project_root: Path | None = None) -> dict:
    # Two flavors: JS @axe-core/playwright (node_modules) or Python axe-playwright-python.
    found_js = False
    js_hint = ""
    if project_root and (project_root / "package.json").exists():
        nm = project_root / "node_modules" / "@axe-core" / "playwright"
        if nm.exists():
            found_js = True
        else:
            js_hint = "npm install --save-dev @axe-core/playwright"
    # Python
    found_py = False
    try:
        import importlib.util
        if importlib.util.find_spec("axe_playwright_python") is not None or \
           importlib.util.find_spec("axe_playwright") is not None:
            found_py = True
    except Exception:
        pass
    py_hint = "" if found_py else "pip install axe-playwright-python"

    if found_js:
        return {"installed": True, "version": None, "install_hint": "", "via": "node_modules/@axe-core/playwright"}
    if found_py:
        return {"installed": True, "version": None, "install_hint": "", "via": "axe-playwright-python"}
    hint = js_hint or py_hint
    return {
        "installed": False,
        "version": None,
        "install_hint": hint,
        "via": "neither @axe-core/playwright nor axe-playwright-python found",
    }


def _check_playwright_js(project_root: Path | None = None) -> dict:
    npx = which("npx")
    if not npx:
        return {"installed": False, "version": None,
                "install_hint": "Install Node.js (npx), then: npm install --save-dev @playwright/test",
                "via": "no npx on PATH"}
    if not project_root or not (project_root / "package.json").exists():
        return {"installed": False, "version": None,
                "install_hint": "Add a package.json and: npm install --save-dev @playwright/test",
                "via": "no package.json"}
    ver = _try_version([npx, "--no-install", "playwright", "--version"], cwd=project_root)
    if ver:
        return {"installed": True, "version": ver, "install_hint": "", "via": "npx playwright"}
    return {"installed": False, "version": None,
            "install_hint": "npm install --save-dev @playwright/test && npx playwright install",
            "via": "playwright not in node_modules"}


def _check_playwright_python() -> dict:
    try:
        import importlib.util
        if importlib.util.find_spec("playwright") is None:
            return {"installed": False, "version": None,
                    "install_hint": "pip install playwright && playwright install",
                    "via": "playwright not importable"}
    except Exception:
        return {"installed": False, "version": None,
                "install_hint": "pip install playwright && playwright install",
                "via": "import error"}
    ver = _try_version([sys.executable, "-c", "import playwright; print(playwright.__version__)"])
    return {"installed": True, "version": ver, "install_hint": "", "via": "python playwright"}


def _check_pytest() -> dict:
    binary = which("pytest")
    if binary:
        ver = _try_version(["pytest", "--version"])
        return {"installed": True, "version": ver or "unknown", "install_hint": "", "via": binary}
    return {"installed": False, "version": None,
            "install_hint": "pip install pytest",
            "via": "pytest not on PATH"}


_DISPATCH = {
    "stryker": _check_stryker,
    "mutmut": lambda project_root=None: _check_mutmut(),
    "axe-playwright": _check_axe_playwright,
    "playwright-js": _check_playwright_js,
    "playwright-python": lambda project_root=None: _check_playwright_python(),
    "pytest": lambda project_root=None: _check_pytest(),
}


def check(tool: str, project_root: Path | None = None) -> dict:
    """Public entry."""
    fn = _DISPATCH.get(tool)
    if not fn:
        return {"installed": False, "version": None,
                "install_hint": f"(unknown tool {tool})",
                "via": "no dispatch"}
    return fn(project_root)


if __name__ == "__main__":  # pragma: no cover — manual sanity
    import json
    project_root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else None
    for t in ("stryker", "mutmut", "axe-playwright", "playwright-js", "playwright-python", "pytest"):
        print(f"=== {t} ===")
        print(json.dumps(check(t, project_root=project_root), indent=2))
