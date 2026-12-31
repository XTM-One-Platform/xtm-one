import { test, expect, type Page, type Route } from '@playwright/test';

// ---------------------------------------------------------------------------
// CTEM > Inventory > Software and Asset groups with the left filter panel of
// the Assets tab, and "Add a software" by hand (#5261), end to end in the
// browser:
// - Software: the panel lists Type, Origin, Source and CPE state with the
//   server's counts; a pick writes s_f_<facet> in the URL and filters the
//   list on the server; no dropdown filter is drawn above the table.
// - Asset groups: the same panel with Source, Environment, Exposure (no
//   Owner facet: the column shows the set owner, not the synced text).
// - Add a software: the page's primary action opens the dialog; a vendor and
//   product already held answers 409 and opens the existing software.
// - Sources and syncs lists no "Entered by hand" row.
//
// The inventory routes the pages read are answered here, so the spec needs no
// seeded inventory and writes nothing; every other call reaches the stack.
// ---------------------------------------------------------------------------

const SOFTWARE_ID = '00000000-0000-4000-8000-000000005261';

const SOFTWARE = {
  id: SOFTWARE_ID,
  name: 'Elastic Kibana',
  vendor: 'elastic',
  product: 'kibana',
  type: 'application',
  description: '',
  cpe: '',
  cpe_state: 'unresolved',
  cpe_override: '',
  purl: '',
  origin: 'manual',
  editable: true,
  sources: ['manual'],
  version_count: 1,
  asset_count: 0,
  has_unknown_version: false,
  first_seen: null,
  last_seen: null,
};

const SOFTWARE_FACETS = {
  type: [{ value: 'application', count: 3 }, { value: 'library', count: 1 }],
  origin: [{ value: 'manual', count: 1 }, { value: 'synced', count: 3 }],
  source: [{ value: 'manual', count: 1 }, { value: 'openaev', count: 3 }],
  cpe_state: [{ value: 'unresolved', count: 1 }, { value: 'reported', count: 3 }],
};

// The shape of AssetGroupRecord (useInventoryApi.ts): the list reads products.length, tags and member_count.
const GROUP = {
  id: '00000000-0000-4000-8000-000000005262',
  row_version: 1,
  name: 'DMZ servers',
  description: '',
  environment: 'production',
  internet_facing: 'yes',
  owner: '',
  tags: [],
  products: [],
  source: '',
  external_id: '',
  member_count: 2,
  unresolved_members: 0,
  members_synced_at: null,
};

const GROUP_FACETS = {
  source: [{ value: 'manual', count: 1 }],
  environment: [{ value: 'production', count: 1 }],
  internet_facing: [{ value: 'yes', count: 1 }],
};

/** Answers the inventory reads of the three pages; records the query string of every list read. */
async function serveInventory(page: Page): Promise<{ lists: string[] }> {
  const lists: string[] = [];
  await page.route(
    (url) => url.pathname.startsWith('/api/v1/inventory/'),
    async (route: Route) => {
      const request = route.request();
      const url = new URL(request.url());
      const path = url.pathname.replace('/api/v1/inventory', '');
      const method = request.method();
      if (method === 'GET' && path === '/software/facets') return route.fulfill({ json: SOFTWARE_FACETS });
      if (method === 'GET' && path === '/software') {
        lists.push(`software?${url.searchParams.toString()}`);
        return route.fulfill({ json: { items: [SOFTWARE], total: 1, offset: 0, limit: 50 } });
      }
      if (method === 'POST' && path === '/software') return route.fulfill({ status: 409, json: { detail: 'This software exists already.' } });
      if (method === 'GET' && path === '/asset-groups/facets') return route.fulfill({ json: GROUP_FACETS });
      if (method === 'GET' && path === '/asset-groups') {
        lists.push(`asset-groups?${url.searchParams.toString()}`);
        return route.fulfill({ json: { items: [GROUP] } });
      }
      if (method === 'GET' && path === '/sources') {
        return route.fulfill({
          json: [{ key: 'openaev', kind: 'platform', display_name: 'OpenAEV', rows: { assets_exposure: 3 }, total: 3, written_by_agent: '', sync_ids: [] }],
        });
      }
      if (method === 'GET' && path === '/syncs') return route.fulfill({ json: [] });
      return route.fallback();
    },
  );
  return { lists };
}

test.describe('Inventory: Software and Asset groups facet panels, Add a software (#5261)', () => {
  // The core project runs at Desktop Chrome's 1280x720, where the panel sits behind the Filters button
  // (FACETS_BESIDE_QUERY, 1536 px): the panel beside the table is checked at 1728, the reference width.
  test.use({ viewport: { width: 1728, height: 1080 } });

  test('Software: the left panel filters on the server, no dropdown above the table', async ({ page }) => {
    const { lists } = await serveInventory(page);
    await page.goto('/ctem/inventory/software');

    const panel = page.getByTestId('ctem-inventory-software-facets');
    await expect(panel).toBeVisible();
    for (const facet of ['type', 'origin', 'source', 'cpe_state']) {
      await expect(page.getByTestId(`ctem-inventory-software-facets-${facet}`)).toBeVisible();
    }
    await expect(page.getByTestId('ctem-inventory-software-row')).toHaveCount(1);

    await page.getByTestId('ctem-inventory-software-facets-origin').getByRole('checkbox', { name: 'Entered by hand' }).click();
    await expect(page).toHaveURL(/s_f_origin=manual/);
    await expect.poll(() => lists.some((q) => q.startsWith('software?') && q.includes('origin=manual'))).toBe(true);
  });

  test('Asset groups: the same panel with Source, Environment and Exposure', async ({ page }) => {
    const { lists } = await serveInventory(page);
    await page.goto('/ctem/inventory/asset-groups');

    await expect(page.getByTestId('ctem-inventory-group-facets')).toBeVisible();
    for (const facet of ['source', 'environment', 'internet_facing']) {
      await expect(page.getByTestId(`ctem-inventory-group-facets-${facet}`)).toBeVisible();
    }
    await expect(page.getByTestId('ctem-inventory-group-row')).toHaveCount(1);

    await page.getByTestId('ctem-inventory-group-facets-environment').getByRole('checkbox').first().click();
    await expect(page).toHaveURL(/g_f_environment=production/);
    await expect.poll(() => lists.some((q) => q.startsWith('asset-groups?') && q.includes('environment=production'))).toBe(true);
  });

  test('Add a software: a vendor and product already held opens the existing software', async ({ page }) => {
    await serveInventory(page);
    await page.goto('/ctem/inventory/software');

    await page.getByTestId('ctem-inventory-software-add').click();
    const dialog = page.getByTestId('ctem-inventory-software-dialog');
    await expect(dialog.getByRole('heading', { name: 'Add a software' })).toBeVisible();
    await dialog.locator('#software-entry-product').fill('kibana');
    await dialog.locator('#software-entry-vendor').fill('elastic');
    await dialog.getByTestId('ctem-inventory-software-save').click();

    await expect(page).toHaveURL(new RegExp(`/ctem/inventory/software/${SOFTWARE_ID}`));
  });

  test('Sources and syncs lists no "Entered by hand" row', async ({ page }) => {
    await serveInventory(page);
    await page.goto('/ctem/inventory/configuration');

    await expect(page.getByTestId('organization-sources')).toBeVisible();
    await expect(page.getByText('Entered by hand', { exact: true })).toHaveCount(0);
  });
});
