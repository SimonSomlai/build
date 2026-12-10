/**
 * /test — anti-flake fixture for Playwright visual tests (JS/TS).
 *
 * Copy this file into your project's `tests/visual/` and import it into every
 * spec there:
 *
 *   import { test, expect } from './playwright-visual-fixture';
 *
 * The fixture:
 *   - Pins viewport to 1440×900
 *   - Pins locale en-NZ + timezone Pacific/Auckland
 *   - Disables animations + transitions
 *   - Hides text-input carets
 *   - Waits for document.fonts.ready before assertions
 *
 * Without the fixture, `run_visual.py`'s pre-check refuses to baseline.
 */

import { test as base, expect } from '@playwright/test';

export const test = base.extend({
  page: async ({ page }, use) => {
    await page.addInitScript(() => {
      const css = `*, *::before, *::after {
        animation: none !important;
        transition: none !important;
        caret-color: transparent !important;
      }`;
      const style = document.createElement('style');
      style.appendChild(document.createTextNode(css));
      document.head.appendChild(style);
    });
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await page.setViewportSize({ width: 1440, height: 900 });
    await use(page);
  },
});

test.use({
  locale: 'en-NZ',
  timezoneId: 'Pacific/Auckland',
  viewport: { width: 1440, height: 900 },
});

test.beforeEach(async ({ page }) => {
  await page.evaluate(() => (document as any).fonts?.ready);
});

export { expect };
