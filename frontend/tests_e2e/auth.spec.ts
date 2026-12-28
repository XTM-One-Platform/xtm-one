import { test, expect } from '@playwright/test';
import { LoginPage } from './model/login.page';

// ---------------------------------------------------------------------------
// Authentication — redirect, login, invalid creds, and logout flow.
// Extends login.spec.ts with the logout round-trip.
// ---------------------------------------------------------------------------

test.describe('Auth — logout', () => {
  // Signing out ends the session on the server, so each test signs in to a
  // session of its own: ending the one every spec shares (auth.setup.ts) would
  // sign the rest of the shard out.
  test.use({ storageState: { cookies: [], origins: [] } });

  test.beforeEach(async ({ page }) => {
    const loginPage = new LoginPage(page);
    await loginPage.goto();
    await loginPage.login();
  });

  test('should log out and redirect to /login', async ({ page }) => {
    await page.goto('/');
    await expect(page).toHaveURL('/');

    const loginPage = new LoginPage(page);
    await loginPage.logout();

    await expect(page).toHaveURL(/\/login/);
  });

  test('should not be able to reach a protected page after logout', async ({ page }) => {
    await page.goto('/');
    const loginPage = new LoginPage(page);
    await loginPage.logout();

    // Attempt to navigate directly to a protected route.
    await page.goto('/agents');
    await expect(page).toHaveURL(/\/login/);
  });
});
