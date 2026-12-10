"""
/test — anti-flake fixture for Playwright visual tests (Python).

Copy this file into your project's tests/visual/ and import it into your
visual specs:

    from playwright_visual_fixture import stabilize

    def test_dashboard_default(page):
        stabilize(page)
        page.goto(BASE_URL)
        expect(page).to_have_screenshot("dashboard-default.png")

(Or copy `stabilize` into a project-local conftest.) Without calling
`stabilize` before the first goto, `run_visual.py`'s pre-check refuses
to baseline.
"""

from __future__ import annotations


_ANTI_FLAKE_INIT_SCRIPT = """
(() => {
  const css = `*, *::before, *::after {
    animation: none !important;
    transition: none !important;
    caret-color: transparent !important;
  }`;
  const style = document.createElement('style');
  style.appendChild(document.createTextNode(css));
  document.head.appendChild(style);
})();
"""


def stabilize(page) -> None:
    """
    Apply the anti-flake checklist to a Playwright `page` object:
    - Pin viewport 1440×900
    - Disable animations + transitions
    - Hide text-input carets
    """
    page.set_viewport_size({"width": 1440, "height": 900})
    page.add_init_script(_ANTI_FLAKE_INIT_SCRIPT)


def make_stable_context(browser, *, locale: str = "en-NZ", timezone: str = "Pacific/Auckland"):
    """Convenience: build a Playwright context with pinned locale + timezone."""
    return browser.new_context(
        viewport={"width": 1440, "height": 900},
        locale=locale,
        timezone_id=timezone,
    )


def wait_for_fonts(page) -> None:
    """Block until document.fonts.ready resolves."""
    page.evaluate("document.fonts && document.fonts.ready")
