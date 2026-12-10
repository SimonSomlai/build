/**
 * /test — bundled accessibility scanner (JS/TS).
 *
 * Copied into `tests/_a11y-scanner.spec.ts` by `run_a11y.py` at runtime.
 * Reads routes from `tests/_test-routes.txt`, visits each, runs axe via
 * `@axe-core/playwright`, writes violations to
 * `$A11Y_OUT_DIR/violations.json`.
 *
 * Env vars:
 *   A11Y_OUT_DIR — where to write violations.json (required)
 *   BASE_URL     — used to resolve root-relative routes
 */

import { test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import * as fs from 'fs';
import * as path from 'path';

type RouteEntry = { route: string; name: string };

function parseRoutes(p: string): RouteEntry[] {
  if (!fs.existsSync(p)) return [];
  return fs.readFileSync(p, 'utf8')
    .split('\n')
    .map(line => line.trim())
    .filter(line => line && !line.startsWith('#'))
    .map(line => {
      const idx = line.indexOf('|');
      if (idx === -1) return { route: line.trim(), name: line.trim() };
      return { route: line.slice(0, idx).trim(), name: line.slice(idx + 1).trim() };
    });
}

function resolveUrl(url: string, base: string | undefined): string {
  if (/^https?:\/\//.test(url)) return url;
  if (!base) return url;
  return base.replace(/\/$/, '') + '/' + url.replace(/^\//, '');
}

const OUT_DIR = process.env.A11Y_OUT_DIR;
/**
 * SKIP, don't throw, when the gate's env is absent.
 *
 * This file is copied into the project under test and lives in its suite. Throwing at MODULE
 * LOAD takes the whole playwright run down with it — collection never finishes, so every other
 * spec in the project reports nothing at all. That is a harness file breaking the suite it was
 * added to observe. Its own gate always sets A11Y_OUT_DIR; anyone else running the suite gets a
 * skip with a reason, which is the honest report of an unmet precondition.
 */
test.skip(!OUT_DIR, 'A11Y_OUT_DIR not set — this spec is driven by the /test a11y gate');


const BASE_URL = process.env.BASE_URL;

/**
 * Optional sign-in, so the scanners see the REAL routes.
 *
 * Without it a gated app answers every route with a redirect to its login page, and both gates
 * dutifully scan that one page N times — reporting it as though it were the app. The result
 * looks like a working gate and measures almost nothing.
 *
 * Set TEST_SIGNIN_PATH to a GET endpoint that establishes a session (this project uses
 * /dev-session). It is requested through the APIRequest context, which shares its cookie jar
 * with the page, so one GET signs in every subsequent navigation without a redirect chain
 * entering the browser's history. Unset, the scanners behave exactly as before.
 */
const SIGNIN_PATH = process.env.TEST_SIGNIN_PATH;
async function signIn(page: import('@playwright/test').Page) {
  if (!SIGNIN_PATH || !BASE_URL) return;
  try {
    await page.context().request.get(new URL(SIGNIN_PATH, BASE_URL).toString(), { maxRedirects: 0 });
  } catch {
    // A sign-in that does not work is worth seeing in the scan (the routes will show as the
    // login page), not worth aborting the whole gate over.
  }
}

const routes = parseRoutes('tests/_test-routes.txt');
test.describe.configure({ mode: 'serial' });
// A union rather than any[]: the two shapes this collects are genuinely different, and
// `any` here trips @typescript-eslint/no-explicit-any in every project that lints its
// tests directory — a lint failure in the harness's own scaffolding reads as a failure of
// the code under test.
type A11yRecord =
  | { route: string; name: string; final_url: string; http_status: number | null; violations: unknown[] }
  | { route: string; name: string; final_url: string; http_status: number | null; error: string; violations: unknown[] };
const aggregated: A11yRecord[] = [];

for (const { route, name } of routes) {
  test(`a11y: ${name} [${route}]`, async ({ page }) => {
    const url = resolveUrl(route, BASE_URL);
    let response: import('@playwright/test').Response | null = null;
    try {
      await signIn(page);
      response = await page.goto(url, { waitUntil: 'networkidle', timeout: 30_000 });
      const results = await new AxeBuilder({ page }).analyze();
      if (!Array.isArray(results.violations)) {
        throw new TypeError('axe result has no violations array');
      }
      aggregated.push({
        route, name, final_url: page.url(), http_status: response?.status() ?? null,
        violations: results.violations,
      });
    } catch (e: unknown) {
      aggregated.push({
        route, name, final_url: page.url(), http_status: response?.status() ?? null,
        error: e instanceof Error ? e.message : String(e), violations: [],
      });
    }
  });
}

test.afterAll(async () => {
  fs.mkdirSync(OUT_DIR!, { recursive: true });
  fs.writeFileSync(path.join(OUT_DIR!, 'violations.json'), JSON.stringify(aggregated, null, 2));
});
