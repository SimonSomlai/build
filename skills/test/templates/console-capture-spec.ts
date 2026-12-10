/**
 * /test — bundled console-event capture (JS/TS).
 *
 * Copied into `tests/_console-capture.spec.ts` by `run_console.py` at runtime.
 */

import { test } from '@playwright/test';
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

const OUT_DIR = process.env.CONSOLE_OUT_DIR;
/**
 * SKIP, don't throw, when the gate's env is absent.
 *
 * This file is copied into the project under test and lives in its suite. Throwing at MODULE
 * LOAD takes the whole playwright run down with it — collection never finishes, so every other
 * spec in the project reports nothing at all. That is a harness file breaking the suite it was
 * added to observe. Its own gate always sets CONSOLE_OUT_DIR; anyone else running the suite gets a
 * skip with a reason, which is the honest report of an unmet precondition.
 */
test.skip(!OUT_DIR, 'CONSOLE_OUT_DIR not set — this spec is driven by the /test console gate');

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
// Typed rather than any[], for the same reason as the a11y scanner: this file is copied
// into the project under test and gets linted with it.
interface ConsoleEvent {
  route: string; name: string; level: string; text: string;
  url?: string; line?: number; column?: number; via?: string;
}
const events: ConsoleEvent[] = [];
interface RouteReceipt {
  route: string; name: string; final_url: string;
  http_status: number | null; error: string | null;
}
const routeReceipts: RouteReceipt[] = [];

for (const { route, name } of routes) {
  test(`console: ${name} [${route}]`, async ({ page }) => {
    page.on('console', msg => {
      const type = msg.type();
      if (type === 'error' || type === 'warning') {
        const loc = msg.location();
        events.push({
          route, name, level: type, text: msg.text(),
          url: loc.url, line: loc.lineNumber, column: loc.columnNumber,
        });
      }
    });
    page.on('pageerror', err => {
      events.push({ route, name, level: 'error', text: String(err), via: 'pageerror' });
    });
    const url = resolveUrl(route, BASE_URL);
    let response: import('@playwright/test').Response | null = null;
    let navigationError: string | null = null;
    try {
      await signIn(page);
      response = await page.goto(url, { waitUntil: 'networkidle', timeout: 30_000 });
      await page.waitForTimeout(500);
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : String(e);
      navigationError = msg;
      events.push({ route, name, level: 'error', text: `navigation failed: ${msg}`, via: 'nav-error' });
    }
    routeReceipts.push({
      route, name, final_url: page.url(), http_status: response?.status() ?? null,
      error: navigationError,
    });
  });
}

test.afterAll(async () => {
  fs.mkdirSync(OUT_DIR!, { recursive: true });
  fs.writeFileSync(path.join(OUT_DIR!, 'events.json'), JSON.stringify({
    version: 1,
    routes: routeReceipts,
    events,
  }, null, 2));
});
