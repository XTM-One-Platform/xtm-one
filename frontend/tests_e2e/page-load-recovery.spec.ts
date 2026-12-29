import { test, expect, type Page } from '@playwright/test';

// ---------------------------------------------------------------------------
// The main script answers 404 while a new version rolls out (#7310): the page
// says so, reloads by itself and opens once the script is served. When it never
// is, the reloads stop and a Reload button stays.
// ---------------------------------------------------------------------------

const ATTEMPTS = 6;
/** Longer than the longest wait between two reloads. */
const LONGEST_WAIT = '01:00';

const message = (page: Page) => page.locator('#page-load-recovery');

/** Answer 404 for the page's main script the first `times` times it is asked. */
async function missMainScript(page: Page, times: number) {
  const html = await (await page.request.get('/')).text();
  const sources = [...html.matchAll(/<script type="module"[^>]*\ssrc="([^"]+)"/g)].map((match) => match[1]);
  // The dev server adds its own client before the app's entry.
  const entry = new URL(sources[sources.length - 1], 'http://page').pathname;
  const asked = { count: 0 };
  await page.route(
    (url) => url.pathname === entry,
    async (route) => {
      asked.count += 1;
      if (asked.count > times) return route.fallback();
      await route.fulfill({ status: 404, json: { detail: 'Not Found' } });
    },
  );
  return asked;
}

test.describe('Main script missing during a rollout', () => {
  // The installed app's service worker answers navigations out of `page.route`'s reach.
  test.use({ serviceWorkers: 'block' });

  test('missing twice, then served: the app opens with no action', async ({ page }) => {
    const asked = await missMainScript(page, 2);
    await page.goto('/');
    await expect(message(page)).toContainText('The page will reload by itself.');
    await expect(page.getByRole('link', { name: 'Home', exact: true })).toBeVisible({ timeout: 30_000 });
    await expect(message(page)).toHaveCount(0);
    expect(asked.count).toBe(3);
  });

  test('always missing: the reloads stop and the button stays', async ({ page }) => {
    const asked = await missMainScript(page, Number.POSITIVE_INFINITY);
    await page.clock.install();
    await page.goto('/');
    for (let attempt = 1; attempt <= ATTEMPTS; attempt += 1) {
      await expect(message(page)).toHaveAttribute('role', 'status');
      await Promise.all([page.waitForEvent('load'), page.clock.fastForward(LONGEST_WAIT)]);
    }
    await expect(message(page).getByRole('button', { name: 'Reload' })).toBeVisible();
    await page.clock.fastForward(LONGEST_WAIT);
    expect(asked.count).toBe(ATTEMPTS + 1);
  });

  test('a normal load shows no message and asks for the script once', async ({ page }) => {
    const asked = await missMainScript(page, 0);
    await page.goto('/');
    await expect(page.getByRole('link', { name: 'Home', exact: true })).toBeVisible();
    await expect(message(page)).toHaveCount(0);
    expect(asked.count).toBe(1);
  });
});
