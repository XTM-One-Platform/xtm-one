import { test, expect, type Page } from '@playwright/test';
import { ok, platformConfig, requireScriptedServer, withAdmin } from './helpers';
import { marker, ScriptedModel, SCRIPTED_MODEL, SCRIPTED_PROVIDER } from './scripted-llm/client';
import { ChatPage } from './model/chat.page';

/**
 * A tab return shows the turn as the server has it (#5534), and never drops a
 * connection that still works (#7340).
 *
 * @filigran/chatbot judges a stream by when it was last heard, never by how
 * long the tab was away:
 *
 * - F: the streams are healthy: they are kept, no new event stream is opened,
 *   "Reconnecting…" never shows, and the answer streams in.
 *
 * In the other scenarios, the panel's own send stream (`POST
 * /web/chat/messages`, SSE) goes half-open while the tab is hidden: no more
 * bytes, no end, no error, what a dropped connection, a proxy cut or a frozen
 * tab leaves. On return the panel finds it silent and the conversation's event
 * stream takes the turn over, with no reload:
 *
 * - A: the turn ended while hidden: its answer is shown;
 * - B: the turn still runs on return: it is followed live to its answer.
 *
 * G: the page is reloaded while the turn runs and hidden before its event
 * stream first opened: over HTTP/1.x nothing opens until the return, so an
 * answer that ended meanwhile is only in the history (#7429).
 *
 * E covers A and B on later turns of one conversation whose send sends no frame
 * before the hide, so the turn is never named by its own stream.
 *
 * The tab is hidden by emulation (`document.visibilityState` and a
 * `visibilitychange` event) for longer than the server's 15 s keep-alive; the
 * half-open stream is the page's own `fetch` withholding every byte of the
 * send's body from the moment the tab hides. The twin unit tests live in the
 * package (ChatPanelTabReturn.test.tsx).
 */

const WEB_SESSIONS = '/api/v1/web/chat/sessions';
const MESSAGES_PATH = '/api/v1/web/chat/messages';
const EVENTS = /\/api\/v1\/web\/chat\/conversations\/[^/]+\/events$/;
/** Past the server's 15 s keep-alive, and under the 60 s after which the panel closes its event stream on HTTP/1.x. */
const HIDDEN_MS = 20_000;

const conversations: string[] = [];
const agents: string[] = [];

/** Emulated visibility, and a send stream that goes half-open once the tab hides (see `setHidden`). */
async function halfOpenWhileHidden(page: Page): Promise<void> {
  await page.addInitScript((messagesPath) => {
    const w = window as unknown as { __tabHidden: boolean; __sendCut: boolean; __withholdNext: boolean };
    w.__tabHidden = false;
    w.__sendCut = false;
    w.__withholdNext = false;
    Object.defineProperty(Document.prototype, 'visibilityState', {
      configurable: true,
      get: () => (w.__tabHidden ? 'hidden' : 'visible'),
    });
    Object.defineProperty(Document.prototype, 'hidden', {
      configurable: true,
      get: () => w.__tabHidden,
    });
    const never = () => new Promise<void>(() => undefined);
    const realFetch = window.fetch.bind(window);
    window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = input instanceof Request ? input : null;
      const url = new URL(request ? request.url : String(input), window.location.href);
      const method = (init?.method ?? request?.method ?? 'GET').toUpperCase();
      const response = await realFetch(input, init);
      if (method !== 'POST' || url.pathname !== messagesPath || !response.body) return response;
      // A send armed by withholdNextSend gets no frame at all: the turn is never named before the hide.
      const withheld = w.__withholdNext;
      w.__withholdNext = false;
      const reader = response.body.getReader();
      const body = new ReadableStream<Uint8Array>({
        async pull(controller) {
          if (withheld || w.__sendCut) return never();
          const { done, value } = await reader.read();
          if (w.__sendCut) return never();
          if (done) controller.close();
          else controller.enqueue(value);
        },
      });
      return new Response(body, { status: response.status, statusText: response.statusText, headers: response.headers });
    };
  }, MESSAGES_PATH);
}

/** Hides or shows the tab; hiding it cuts the send stream too, unless *cut* is false. */
async function setHidden(page: Page, hidden: boolean, cut = hidden): Promise<void> {
  await page.evaluate(
    ([h, c]) => {
      const w = window as unknown as { __tabHidden: boolean; __sendCut: boolean };
      w.__tabHidden = h;
      w.__sendCut = c;
      document.dispatchEvent(new Event('visibilitychange'));
    },
    [hidden, cut],
  );
}

/** The next send's stream withholds every byte from the start: no frame names the turn before the hide. */
async function withholdNextSend(page: Page): Promise<void> {
  await page.evaluate(() => {
    (window as unknown as { __withholdNext: boolean }).__withholdNext = true;
  });
}

async function createAgent(name: string): Promise<string> {
  return withAdmin(async (apiCtx, headers) => {
    const resp = await ok(
      await apiCtx.post('/api/v1/agents', {
        headers,
        data: {
          name,
          persona: 'You follow the script.',
          llm_provider: SCRIPTED_PROVIDER,
          llm_model: SCRIPTED_MODEL,
          builtin_tool_ids: ['web'],
        },
      }),
      'create agent',
    );
    const id = (await resp.json()).id as string;
    agents.push(id);
    return id;
  });
}

/** Open a new chat with *agentId* and send *text*. */
async function startConversation(page: Page, agentId: string, agentName: string, text: string): Promise<void> {
  const chat = new ChatPage(page);
  const created = page.waitForResponse(
    (r) => r.request().method() === 'POST' && new URL(r.url()).pathname === WEB_SESSIONS,
  );
  await page.goto(`/chat?agent=${agentId}`);
  await chat.waitForComposer();
  await chat.waitForAgent(agentName);
  await chat.send(text);
  conversations.push(((await (await created).json()) as { conversation_id: string }).conversation_id);
}

const stopButton = (page: Page) =>
  page.getByTestId('filigran-chat-composer').getByRole('button', { name: 'Stop generating', exact: true });

test.describe.serial('Chat - a tab return shows the turn as the server has it', () => {
  test.describe.configure({ timeout: 180_000 });

  let scripted: ScriptedModel;
  let skipWhy = '';
  let agentId = '';
  let agentName = '';

  test.beforeAll(async () => {
    skipWhy = await requireScriptedServer();
    if (!skipWhy && (await platformConfig()).chat_enabled === false) {
      skipWhy = 'chat is not enabled on this deployment; the send would answer 403.';
    }
    if (skipWhy) return;
    scripted = await ScriptedModel.connect();
    agentName = `E2E tab return ${Date.now()}`;
    agentId = await createAgent(agentName);
  });

  test.afterAll(async () => {
    await withAdmin(async (apiCtx, headers) => {
      for (const id of conversations) await apiCtx.delete(`/api/v1/chat/conversations/${id}`, { headers });
      for (const id of agents) await apiCtx.delete(`/api/v1/agents/${id}`, { headers });
    }).catch(() => undefined);
    await scripted?.dispose();
  });

  test('A: the turn ends while the tab is hidden, its answer shows on return without a reload', async ({ page }) => {
    test.skip(!!skipWhy, skipWhy);
    const mark = marker('tab-ended');
    await scripted.arm(mark, [
      { tool: 'wait', arguments: { duration: 5, reason: 'e2e short turn' } },
      { text: `Answered while hidden ${mark}` },
    ]);
    await halfOpenWhileHidden(page);
    const chat = new ChatPage(page);
    await startConversation(page, agentId, agentName, `${mark} go`);
    await expect(stopButton(page)).toBeVisible({ timeout: 30_000 });

    await setHidden(page, true);
    await expect.poll(() => scripted.turnsServed(mark), { timeout: 30_000 }).toBeGreaterThanOrEqual(2);
    await page.waitForTimeout(HIDDEN_MS);
    await setHidden(page, false);

    await expect(chat.assistantMessages().filter({ hasText: `Answered while hidden ${mark}` })).toHaveCount(1, {
      timeout: 30_000,
    });
    await expect(stopButton(page)).toBeHidden({ timeout: 30_000 });
  });

  test('C: a later turn of the conversation ends while hidden, its answer shows on return', async ({ page }) => {
    test.skip(!!skipWhy, skipWhy);
    const first = marker('tab-first');
    const mark = marker('tab-later');
    await scripted.arm(first, [{ text: `First answer ${first}` }]);
    await scripted.arm(mark, [
      { tool: 'wait', arguments: { duration: 5, reason: 'e2e short turn' } },
      { text: `Later answer while hidden ${mark}` },
    ]);
    await halfOpenWhileHidden(page);
    const chat = new ChatPage(page);
    await startConversation(page, agentId, agentName, `${first} go`);
    await expect(chat.assistantMessages().filter({ hasText: `First answer ${first}` })).toHaveCount(1, { timeout: 30_000 });
    await expect(stopButton(page)).toBeHidden({ timeout: 30_000 });

    await chat.send(`${mark} go`);
    await expect(stopButton(page)).toBeVisible({ timeout: 30_000 });
    await setHidden(page, true);
    await expect.poll(() => scripted.turnsServed(mark), { timeout: 30_000 }).toBeGreaterThanOrEqual(2);
    await page.waitForTimeout(HIDDEN_MS);
    await setHidden(page, false);

    await expect(chat.assistantMessages().filter({ hasText: `Later answer while hidden ${mark}` })).toHaveCount(1, {
      timeout: 30_000,
    });
    await expect(stopButton(page)).toBeHidden({ timeout: 30_000 });
  });

  test('D: a turn of a conversation opened again ends while hidden, its answer shows on return', async ({ page }) => {
    test.skip(!!skipWhy, skipWhy);
    const first = marker('tab-opened-first');
    const mark = marker('tab-opened');
    await scripted.arm(first, [{ text: `First answer ${first}` }]);
    await scripted.arm(mark, [
      { tool: 'wait', arguments: { duration: 5, reason: 'e2e short turn' } },
      { text: `Opened answer while hidden ${mark}` },
    ]);
    await halfOpenWhileHidden(page);
    const chat = new ChatPage(page);
    await startConversation(page, agentId, agentName, `${first} go`);
    await expect(chat.assistantMessages().filter({ hasText: `First answer ${first}` })).toHaveCount(1, { timeout: 30_000 });
    await expect(stopButton(page)).toBeHidden({ timeout: 30_000 });

    // Opened again: the panel reads the conversation back, and its event stream follows it before the send.
    await page.reload();
    await chat.waitForComposer();
    await expect(chat.assistantMessages().filter({ hasText: `First answer ${first}` })).toHaveCount(1, { timeout: 30_000 });
    await chat.send(`${mark} go`);
    await expect(stopButton(page)).toBeVisible({ timeout: 30_000 });
    await setHidden(page, true);
    await expect.poll(() => scripted.turnsServed(mark), { timeout: 30_000 }).toBeGreaterThanOrEqual(2);
    await page.waitForTimeout(HIDDEN_MS);
    await setHidden(page, false);

    await expect(chat.assistantMessages().filter({ hasText: `Opened answer while hidden ${mark}` })).toHaveCount(1, {
      timeout: 30_000,
    });
    await expect(stopButton(page)).toBeHidden({ timeout: 30_000 });
  });

  test('E: later turns that send no frame before the hide reconcile on return, ended and still running', async ({
    page,
  }) => {
    test.skip(!!skipWhy, skipWhy);
    const first = marker('tab-many-1');
    const second = marker('tab-many-2');
    const ended = marker('tab-many-ended');
    const running = marker('tab-many-running');
    await scripted.arm(first, [{ text: `Turn one ${first}` }]);
    await scripted.arm(second, [{ text: `Turn two ${second}` }]);
    await scripted.arm(ended, [
      { tool: 'wait', arguments: { duration: 5, reason: 'e2e short turn' } },
      { text: `Turn three while hidden ${ended}` },
    ]);
    await scripted.arm(running, [
      { tool: 'wait', arguments: { duration: 40, reason: 'e2e long turn' } },
      { text: `Turn four followed ${running}` },
    ]);
    await halfOpenWhileHidden(page);
    const chat = new ChatPage(page);
    await startConversation(page, agentId, agentName, `${first} go`);
    await expect(chat.assistantMessages().filter({ hasText: `Turn one ${first}` })).toHaveCount(1, { timeout: 30_000 });
    await expect(stopButton(page)).toBeHidden({ timeout: 30_000 });
    await chat.send(`${second} go`);
    await expect(chat.assistantMessages().filter({ hasText: `Turn two ${second}` })).toHaveCount(1, { timeout: 30_000 });
    await expect(stopButton(page)).toBeHidden({ timeout: 30_000 });

    // Third turn (A): no frame before the hide, it ends while hidden.
    await withholdNextSend(page);
    await chat.send(`${ended} go`);
    await expect(stopButton(page)).toBeVisible({ timeout: 30_000 });
    await setHidden(page, true);
    await expect.poll(() => scripted.turnsServed(ended), { timeout: 30_000 }).toBeGreaterThanOrEqual(2);
    await page.waitForTimeout(HIDDEN_MS);
    await setHidden(page, false);
    await expect(chat.assistantMessages().filter({ hasText: `Turn three while hidden ${ended}` })).toHaveCount(1, {
      timeout: 45_000,
    });
    await expect(stopButton(page)).toBeHidden({ timeout: 30_000 });

    // Fourth turn (B): no frame before the hide, it still runs on return.
    await withholdNextSend(page);
    await chat.send(`${running} go`);
    await expect(stopButton(page)).toBeVisible({ timeout: 30_000 });
    await expect.poll(() => scripted.turnsServed(running), { timeout: 30_000 }).toBeGreaterThanOrEqual(1);
    await setHidden(page, true);
    await page.waitForTimeout(HIDDEN_MS);
    await setHidden(page, false);
    await expect(stopButton(page)).toBeVisible({ timeout: 15_000 });
    await expect(chat.assistantMessages().filter({ hasText: `Turn four followed ${running}` })).toHaveCount(1, {
      timeout: 90_000,
    });
    await expect(stopButton(page)).toBeHidden({ timeout: 30_000 });
  });

  test('B: the turn still runs on return, it is followed live to its answer', async ({ page }) => {
    test.skip(!!skipWhy, skipWhy);
    const mark = marker('tab-running');
    await scripted.arm(mark, [
      { tool: 'wait', arguments: { duration: 40, reason: 'e2e long turn' } },
      { text: `Followed to the end ${mark}` },
    ]);
    await halfOpenWhileHidden(page);
    const chat = new ChatPage(page);
    await startConversation(page, agentId, agentName, `${mark} go`);
    await expect(stopButton(page)).toBeVisible({ timeout: 30_000 });
    await expect.poll(() => scripted.turnsServed(mark), { timeout: 30_000 }).toBeGreaterThanOrEqual(1);

    await setHidden(page, true);
    await page.waitForTimeout(HIDDEN_MS);
    await setHidden(page, false);

    // Still running on return: the live state is kept, then the answer streams in.
    await expect(stopButton(page)).toBeVisible({ timeout: 15_000 });
    await expect(chat.assistantMessages().filter({ hasText: `Followed to the end ${mark}` })).toHaveCount(1, {
      timeout: 90_000,
    });
    await expect(stopButton(page)).toBeHidden({ timeout: 30_000 });
  });

  test('F: healthy streams are kept on return, with no new connection and no notice', async ({ page }) => {
    test.skip(!!skipWhy, skipWhy);
    const first = marker('tab-healthy-first');
    const mark = marker('tab-healthy');
    await scripted.arm(first, [{ text: `First answer ${first}` }]);
    await scripted.arm(mark, [
      { tool: 'wait', arguments: { duration: 40, reason: 'e2e long turn' } },
      { text: `Never interrupted ${mark}` },
    ]);
    await halfOpenWhileHidden(page);
    let opened = 0;
    page.on('request', (r) => {
      if (EVENTS.test(new URL(r.url()).pathname)) opened += 1;
    });
    const chat = new ChatPage(page);
    await startConversation(page, agentId, agentName, `${first} go`);
    await expect(chat.assistantMessages().filter({ hasText: `First answer ${first}` })).toHaveCount(1, { timeout: 30_000 });
    await expect(stopButton(page)).toBeHidden({ timeout: 30_000 });
    await expect.poll(() => opened, { timeout: 30_000 }).toBeGreaterThanOrEqual(1);

    await chat.send(`${mark} go`);
    await expect(stopButton(page)).toBeVisible({ timeout: 30_000 });
    await expect.poll(() => scripted.turnsServed(mark), { timeout: 30_000 }).toBeGreaterThanOrEqual(1);
    const before = opened;
    await setHidden(page, true, false);
    await page.waitForTimeout(HIDDEN_MS);
    await setHidden(page, false);

    // Past the grace a silent stream is given and the delay of the notice: neither may come into play.
    await page.waitForTimeout(5_000);
    await expect(page.getByText('Reconnecting…')).toHaveCount(0);
    await expect(stopButton(page)).toBeVisible();
    await expect(chat.assistantMessages().filter({ hasText: `Never interrupted ${mark}` })).toHaveCount(1, {
      timeout: 90_000,
    });
    await expect(stopButton(page)).toBeHidden({ timeout: 30_000 });
    expect(opened).toBe(before);
  });

  test('G: a page reloaded then hidden while the turn runs shows its answer on return', async ({ page }) => {
    test.skip(!!skipWhy, skipWhy);
    const mark = marker('tab-reloaded');
    await scripted.arm(mark, [
      { tool: 'wait', arguments: { duration: 40, reason: 'e2e long turn' } },
      { text: `Answered after the reload ${mark}` },
    ]);
    await halfOpenWhileHidden(page);
    const chat = new ChatPage(page);
    await startConversation(page, agentId, agentName, `${mark} go`);
    await expect(stopButton(page)).toBeVisible({ timeout: 30_000 });
    await expect.poll(() => scripted.turnsServed(mark), { timeout: 30_000 }).toBeGreaterThanOrEqual(1);

    // Hidden from the page's first script on: the conversation is read back with its answer still to come.
    await page.addInitScript(() => {
      (window as unknown as { __tabHidden: boolean }).__tabHidden = true;
    });
    const readBack = page.waitForResponse(
      (r) => r.request().method() === 'POST' && new URL(r.url()).pathname === WEB_SESSIONS,
    );
    await page.reload();
    await readBack;
    expect(await scripted.turnsServed(mark)).toBe(1);

    await expect.poll(() => scripted.turnsServed(mark), { timeout: 60_000 }).toBeGreaterThanOrEqual(2);
    // The time for the answer to be stored.
    await page.waitForTimeout(5_000);
    await setHidden(page, false);

    await expect(chat.assistantMessages().filter({ hasText: `Answered after the reload ${mark}` })).toHaveCount(1, {
      timeout: 30_000,
    });
    await expect(stopButton(page)).toBeHidden({ timeout: 30_000 });
  });
});
