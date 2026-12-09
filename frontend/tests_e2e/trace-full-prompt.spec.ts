import { test, expect, type Page } from '@playwright/test';
import { TRACE_ID, traceFixture, spansFixture } from './fixtures/trace-shapes';

// A model call that stores only what changed since the previous call (#1535):
// the inspector says so and loads the whole prompt on demand.
const chainedSpan = {
  ...spansFixture.items[0],
  id: 'span-chained',
  name: 'llm_call',
  position: 2,
  input: {
    format: 2,
    base_span_id: 'span-root',
    prior_message_count: 4,
    messages: [{ role: 'assistant', content: 'Latest step only' }],
    tools_ref: 'abc',
  },
};

async function mockChainedTrace(page: Page) {
  await page.route(`**/api/v1/traces/${TRACE_ID}`, (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(traceFixture) }),
  );
  await page.route(`**/api/v1/traces/${TRACE_ID}/spans`, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ items: [...spansFixture.items, chainedSpan], total: 3 }),
    }),
  );
  await page.route(`**/api/v1/traces/${TRACE_ID}/spans/span-chained/payload?field=input&rebuild=true`, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        field: 'input',
        offloaded: false,
        size_bytes: 200,
        unavailable: false,
        value: {
          messages: [
            { role: 'system', content: 'The rebuilt system prompt' },
            { role: 'user', content: 'The very first question' },
            { role: 'assistant', content: 'Latest step only' },
          ],
          rebuilt: true,
          earlier_context_unavailable: false,
        },
      }),
    }),
  );
}

test('a chained model call loads its full prompt on demand', async ({ page }) => {
  await mockChainedTrace(page);
  await page.goto(`/observability/traces/${TRACE_ID}/tree`);

  await page.getByRole('button', { name: /llm_call/i }).first().click();
  await expect(page.getByText(/4 earlier messages not shown/)).toBeVisible();

  await page.getByRole('button', { name: 'Show full prompt' }).click();
  await expect(page.getByText('The rebuilt system prompt')).toBeVisible();
  await expect(page.getByText('The very first question')).toBeVisible();
});
