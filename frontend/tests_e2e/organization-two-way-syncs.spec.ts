import { test, expect, type Page, type Route } from '@playwright/test';

// ---------------------------------------------------------------------------
// Two-way organization syncs (#1982 S4), end to end in the browser:
// - "Add a sync" on CTEM > Inventory > Sources opens the stepper, "Push to a
//   platform" offers only the sections and platforms an outbound sync takes,
//   the stepper ends on the schedule (no preview, #3923), then the sync is
//   saved with direction outbound.
// - Edit on a saved sync shows its filters; a changed filter set is saved as
//   it is (no preview, #3923).
//
// The organization-context sync routes are answered here, so the spec needs no
// connected OpenCTI or OpenAEV and writes nothing; every other call reaches the
// stack.
// ---------------------------------------------------------------------------

const SYNC_ID = '00000000-0000-4000-8000-000000001982';

const SYNC = {
  id: SYNC_ID,
  section: 'assets',
  source: 'openaev',
  filters: {},
  batch_type: '',
  remove_gone: false,
  direction: 'outbound',
  outbound_count: 2,
  frequency: 'daily',
  hour: 6,
  minute: 0,
  weekday: 0,
  timezone: 'UTC',
  enabled: true,
  paused_reason: '',
  owner_email: 'admin@example.com',
  next_run_at: null,
  last_run_at: null,
  last_result: null,
};

const SOURCES = {
  sections: [
    {
      section: 'assets',
      field: 'assets_exposure',
      sources: [
        { source: 'openaev', available: true, reason: '', filters: ['tags', 'category'] },
        { source: 'opencti', available: true, reason: '', filters: ['labels', 'category'] },
        { source: 'intune', available: true, reason: '', filters: [] },
      ],
    },
    { section: 'primary_assets', field: 'primary_assets', sources: [{ source: 'opencrq', available: true, reason: '', filters: [] }] },
  ],
};

const DIRECTIONS = [
  { section: 'assets', source: 'openaev', directions: ['inbound', 'outbound'], reason: '' },
  { section: 'assets', source: 'opencti', directions: ['inbound', 'outbound'], reason: '' },
  { section: 'primary_assets', source: 'opencrq', directions: ['inbound'], reason: 'OpenCRQ owns its primary assets.' },
];

// Who the sync acts as in the module (#2650): the stack connects no OpenCTI or
// OpenAEV, so the caller is answered as a selectable candidate.
const RUN_AS = [{ id: 'e2e-self', name: 'E2E admin', email: 'admin@example.com', is_self: true, selectable: true, reason: null }];

interface Sent {
  method: string;
  path: string;
  body: unknown;
}

/** Answers the sync routes the two dialogs read and write; records every write. */
async function serveSyncs(page: Page): Promise<Sent[]> {
  const sent: Sent[] = [];
  await page.route(
    (url) => url.pathname === '/api/v1/users/module-run-as',
    (route: Route) => route.fulfill({ json: RUN_AS }),
  );
  await page.route(
    (url) => url.pathname.startsWith('/api/v1/organization-context/'),
    async (route: Route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname.replace('/api/v1/organization-context', '');
      const method = request.method();
      if (method !== 'GET') sent.push({ method, path, body: request.postDataJSON() });
      if (method === 'GET' && path === '/syncs') return route.fulfill({ json: [SYNC] });
      if (method === 'GET' && path === '/sources') return route.fulfill({ json: [] });
      if (method === 'GET' && path === '/syncs/directions') return route.fulfill({ json: DIRECTIONS });
      if (method === 'GET' && path === '/import/sources') return route.fulfill({ json: SOURCES });
      if (method === 'POST' && path === '/syncs') return route.fulfill({ json: { ...SYNC, id: 'new-sync', source: 'opencti' } });
      if (method === 'PUT' && path === `/syncs/${SYNC_ID}`) return route.fulfill({ json: { ...SYNC, filters: { search: 'prod' } } });
      return route.fallback();
    },
  );
  return sent;
}

test.describe('Organization syncs: push to a platform and edit the filters (#1982)', () => {
  test('Add a sync pushes the assets to OpenCTI with no preview step (#3923)', async ({ page }) => {
    const sent = await serveSyncs(page);
    await page.goto('/ctem/inventory/sources');
    await page.getByTestId('organization-sources.add').click();

    const dialog = page.getByRole('dialog');
    await dialog.locator('#org-import-choice-outbound').click();
    await expect(dialog.getByRole('heading', { name: 'Push to a platform' })).toBeVisible();
    // Only the sections some platform takes: OpenCRQ owns its primary assets.
    await expect(dialog.locator('#org-import-choice-primary_assets')).toHaveCount(0);
    await dialog.locator('#org-import-choice-assets').click();
    await dialog.getByRole('button', { name: 'Next' }).click();

    await expect(dialog.getByTestId('org-import.step')).toHaveText('Step 2 of 4: Target platform');
    // Intune is read, never written.
    await expect(dialog.locator('#org-import-choice-intune')).toHaveCount(0);
    await dialog.locator('#org-import-choice-opencti').click();
    await dialog.getByRole('button', { name: 'Next' }).click();
    await dialog.getByRole('button', { name: 'Next' }).click();

    // The last step is the schedule: no Preview step, nothing read from OpenCTI before Save.
    await expect(dialog.getByTestId('org-import.step')).toHaveText('Step 4 of 4: Schedule');
    await expect(dialog.getByText('Preview', { exact: true })).toHaveCount(0);
    expect(sent.some((call) => call.path.endsWith('preview'))).toBe(false);

    await dialog.getByRole('button', { name: 'Save the sync' }).click();
    await expect(dialog).toBeHidden();
    expect(sent.find((call) => call.method === 'POST' && call.path === '/syncs')?.body).toMatchObject({
      section: 'assets',
      source: 'opencti',
      direction: 'outbound',
      remove_gone: false,
      run_as_user_id: 'e2e-self',
    });
  });

  test('Edit saves a filter change at once, with no preview (#3923)', async ({ page }) => {
    const sent = await serveSyncs(page);
    await page.goto('/ctem/inventory/sources');
    await page.getByRole('button', { name: 'Actions on OpenAEV' }).click();
    await page.getByRole('menuitem', { name: 'Edit' }).click();

    const dialog = page.getByRole('dialog');
    await expect(dialog.getByRole('heading', { name: 'Edit the sync' })).toBeVisible();
    const filters = dialog.getByTestId('org-sync-edit-filters');
    await filters.getByRole('textbox').fill('prod');

    await expect(dialog.getByRole('button', { name: 'Preview the change' })).toHaveCount(0);
    await dialog.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(dialog).toBeHidden();
    expect(sent.some((call) => call.path.endsWith('/preview'))).toBe(false);
    expect(sent.find((call) => call.method === 'PUT')?.body).toMatchObject({ direction: 'outbound', filters: { search: 'prod' }, run_as_user_id: 'e2e-self' });
  });
});
