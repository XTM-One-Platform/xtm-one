import { test, expect } from '@playwright/test';
import { ok, withAdmin } from './helpers';
import { REGULAR_USER_PASSWORD, regularUserEmail } from './constants';
import { LoginPage } from './model/login.page';

// ---------------------------------------------------------------------------
// A shared agent bound to its owner's personal integration.
//
// Sharing the agent lends the integration to the people it is shared with; the
// settings page lists it with one switch. Turning it off withholds it
// (withheld_integration_ids), which survives a reload. An editor who is not the
// owner may withhold it but never lend it again. The backend contract is
// covered by backend/tests/test_agent_integration_withholding.py.
// ---------------------------------------------------------------------------

const stamp = Date.now();
let agentId = '';
let groupId = '';
let integrationId = '';
let editorId = '';
let editorEmail = '';

test.describe.serial('Personal integrations on a shared agent', () => {
  test.beforeAll(async () => {
    editorEmail = regularUserEmail('lending-editor', test.info().parallelIndex);
    await withAdmin(async (apiCtx, headers) => {
      const users: { id: string; email: string }[] = await (await apiCtx.get('/api/v1/users?limit=500', { headers })).json();
      const leftover = users.find((u) => u.email === editorEmail);
      if (leftover) await apiCtx.delete(`/api/v1/users/${leftover.id}`, { headers });
      editorId = (await (await ok(await apiCtx.post('/api/v1/users', {
        headers,
        data: { email: editorEmail, password: REGULAR_USER_PASSWORD, full_name: 'E2E Lending Editor', role: 'user', account_type: 'local' },
      }), 'create editor')).json()).id;
      const catalog = await (await ok(await apiCtx.get('/api/v1/integrations/catalog?category=integration', { headers }), 'catalog')).json();
      const provider = catalog.find((p: { auth_type: string; fields?: string[]; is_disabled?: boolean; is_registration_only?: boolean }) =>
        p.auth_type === 'api_key' && p.fields?.includes('api_key') && !p.is_disabled && !p.is_registration_only);
      if (!provider) throw new Error('No enabled API-key provider in the catalog');
      integrationId = (await (await ok(await apiCtx.post('/api/v1/integrations', {
        headers,
        data: { provider: provider.provider, name: `E2E lent ${stamp}`, auth_type: 'api_key', api_key: 'e2e-fake-api-key' },
      }), 'create integration')).json()).id;
      groupId = (await (await ok(await apiCtx.post('/api/v1/groups', { headers, data: { name: `E2E lending ${stamp}` } }), 'create group')).json()).id;
      await ok(await apiCtx.post(`/api/v1/groups/${groupId}/members`, { headers, data: { user_ids: [editorId] } }), 'add editor to group');
      agentId = (await (await ok(await apiCtx.post('/api/v1/agents', {
        headers,
        data: { name: `E2E lending agent ${stamp}`, persona: 'Temp agent for the lending banner.' },
      }), 'create agent')).json()).id;
      await ok(await apiCtx.put(`/api/v1/agents/${agentId}`, {
        headers,
        data: {
          integration_bindings: { [provider.provider]: [integrationId] },
          shared_group_ids: [groupId],
          shared_group_permissions: { [groupId]: 'config' },
        },
      }), 'bind and share agent');
    });
  });

  test.afterAll(async () => {
    await withAdmin(async (apiCtx, headers) => {
      if (agentId) await apiCtx.delete(`/api/v1/agents/${agentId}`, { headers });
      if (integrationId) await apiCtx.delete(`/api/v1/integrations/${integrationId}`, { headers });
      if (groupId) await apiCtx.delete(`/api/v1/groups/${groupId}`, { headers });
      if (editorId) await apiCtx.delete(`/api/v1/users/${editorId}`, { headers });
    }).catch(() => undefined);
  });

  async function withheldIds(): Promise<string[]> {
    let ids: string[] = [];
    await withAdmin(async (apiCtx, headers) => {
      const agent = await (await ok(await apiCtx.get(`/api/v1/agents/${agentId}`, { headers }), 'read agent')).json();
      ids = agent.integration_withholding?.integration_ids ?? [];
    });
    return ids;
  }

  test('the owner withholds the integration, it stays withheld after a reload, and lends it again', async ({ page }) => {
    await page.goto(`/agents/${agentId}/config`);
    const lent = page.getByTestId('personal-integrations-lent');
    await expect(lent).toBeVisible({ timeout: 15_000 });
    const row = lent.getByTestId('personal-integration-row');
    await expect(row).toHaveCount(1);
    const toggle = row.getByRole('switch');
    await expect(toggle).toHaveAttribute('aria-checked', 'true');
    await expect(row).not.toContainText('withheld');

    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-checked', 'false', { timeout: 15_000 });
    await expect(row).toContainText('withheld: they use their own');
    await expect.poll(withheldIds, { timeout: 15_000 }).toEqual([integrationId]);

    await page.reload();
    const reloaded = page.getByTestId('personal-integration-row').getByRole('switch');
    await expect(reloaded).toHaveAttribute('aria-checked', 'false', { timeout: 15_000 });

    await reloaded.click();
    await expect(reloaded).toHaveAttribute('aria-checked', 'true', { timeout: 15_000 });
    await expect.poll(withheldIds, { timeout: 15_000 }).toEqual([]);
  });

  test('an editor who is not the owner withholds the integration but cannot lend it again', async ({ page }) => {
    await page.context().clearCookies();
    await page.goto('/login');
    await page.evaluate(() => window.localStorage.clear());
    await page.reload();
    await new LoginPage(page).login(editorEmail, REGULAR_USER_PASSWORD);

    await page.goto(`/agents/${agentId}/config`);
    const lent = page.getByTestId('personal-integrations-lent');
    await expect(lent).toBeVisible({ timeout: 15_000 });
    const row = lent.getByTestId('personal-integration-row');
    await expect(row).toHaveCount(1);
    const toggle = row.getByRole('switch');
    await expect(toggle).toHaveAttribute('aria-checked', 'true');
    await expect(toggle).toBeEnabled();

    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-checked', 'false', { timeout: 15_000 });
    await expect(toggle).toBeDisabled();
    await expect.poll(withheldIds, { timeout: 15_000 }).toEqual([integrationId]);
  });
});
