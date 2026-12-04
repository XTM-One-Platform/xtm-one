/**
 * Unit tests for the home dashboard's XTM Hub pill and the Hub tab handshake - `yarn test:unit`.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import {
  isTrialLicense,
  isXtmHubPlatformToken,
  readXtmHubRegistrationMessage,
  startXtmHubHandshake,
  xtmHubConnectPath,
  xtmHubOrigin,
  xtmHubPill,
  xtmHubPillConnect,
  xtmHubRegistrationPageUrl,
  xtmHubRegistrationPath,
  xtmHubRegistrationUrl,
  xtmHubUrl,
} from "./xtm-hub.ts";

// The backend's XTM_HUB_DEFAULT_URL, as the registration status serves it.
const DEFAULT_HUB = "https://hub.default.example.com";
const UNREGISTERED = { status: "unregistered", hub_url: null, default_hub_url: DEFAULT_HUB } as const;

const hub = (status: string, extra_config: Record<string, unknown> | null = null) => ({
  provider: "xtm_hub",
  status,
  extra_config,
});

test("no XTM Hub integration means no pill to show as connected", () => {
  assert.deepEqual(xtmHubPill(undefined), { present: false });
  assert.deepEqual(xtmHubPill([]), { present: false });
  assert.deepEqual(
    xtmHubPill([{ provider: "opencti", status: "connected", extra_config: null }]),
    { present: false },
  );
  // A custom bundle provider is not the native XTM Hub.
  assert.deepEqual(xtmHubPill([{ provider: "custom:xtm-hub", status: "connected", extra_config: null }]), {
    present: false,
  });
});

test("a connected XTM Hub is healthy and links to its hub", () => {
  assert.deepEqual(xtmHubPill([hub("connected", { base_url: "https://hub.example.com/" })]), {
    present: true,
    healthy: true,
    url: "https://hub.example.com",
  });
});

test("an XTM Hub that is not connected is shown, never as healthy", () => {
  for (const status of ["error", "not_connected", "configured", "reauthorize"]) {
    assert.deepEqual(xtmHubPill([hub(status)], UNREGISTERED), { present: true, healthy: false, url: DEFAULT_HUB }, status);
  }
});

test("an XTM Hub integration naming no hub has no link until the default hub is known", () => {
  assert.deepEqual(xtmHubPill([hub("connected")]), { present: true, healthy: true, url: undefined });
});

test("a connected XTM Hub wins over one listed before it that is not", () => {
  const pill = xtmHubPill([
    hub("error", { base_url: "https://broken.example.com" }),
    hub("connected", { base_url: "https://hub.example.com" }),
  ]);
  assert.deepEqual(pill, { present: true, healthy: true, url: "https://hub.example.com" });
});

test("the link falls back to the default hub for anything but an absolute http(s) URL", () => {
  for (const extraConfig of [
    null,
    {},
    { base_url: "" },
    { base_url: "   " },
    { base_url: 42 },
    { base_url: "hub.example.com" },
    { base_url: "javascript:alert(1)" },
    { base_url: "ftp://hub.example.com" },
    { base_url: "https://user:pw@hub.example.com" },
  ]) {
    assert.equal(xtmHubUrl(extraConfig, DEFAULT_HUB), DEFAULT_HUB, JSON.stringify(extraConfig));
  }
});

test("the link keeps a path-prefixed hub's prefix", () => {
  assert.equal(
    xtmHubUrl({ base_url: " https://intranet.example.com/xtm-hub/ " }, DEFAULT_HUB),
    "https://intranet.example.com/xtm-hub",
  );
  assert.equal(xtmHubUrl({ base_url: "http://localhost:4002" }, DEFAULT_HUB), "http://localhost:4002");
});

test("the platform registration decides the pill before any integration", () => {
  const integrations = [hub("connected", { base_url: "https://integration.example.com" })];
  assert.deepEqual(xtmHubPill(integrations, { ...UNREGISTERED, status: "registered", hub_url: "https://hub.example.com" }), {
    present: true,
    healthy: true,
    url: "https://hub.example.com",
  });
  for (const status of ["lost_connectivity", "needs_reregistration"] as const) {
    assert.deepEqual(xtmHubPill(integrations, { ...UNREGISTERED, status, hub_url: "https://hub.example.com" }), {
      present: true,
      healthy: false,
      url: "https://hub.example.com",
    }, status);
  }
  // Unregistered, the integrations decide as before.
  assert.deepEqual(xtmHubPill(integrations, UNREGISTERED), {
    present: true,
    healthy: true,
    url: "https://integration.example.com",
  });
  assert.deepEqual(xtmHubPill([], UNREGISTERED), { present: false });
  assert.deepEqual(xtmHubPill([], null), { present: false });
});

const PARAMS = {
  hubUrl: "https://hub.example.com/",
  platformId: "6a3c2a8e-1f2b-4c3d-9e8f-0a1b2c3d4e5f",
  platformUrl: "https://xtm.example.com/xtm-one",
  platformTitle: "Acme & Co <XTM>",
  platformContract: "EE" as const,
  platformVersion: "1.260930.0",
  state: "s-123",
};

test("the register page is the Hub redirect route with every parameter encoded", () => {
  const url = new URL(xtmHubRegistrationPageUrl("register", PARAMS));
  assert.equal(url.origin + url.pathname, "https://hub.example.com/redirect/register-xtmone");
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    platform_id: PARAMS.platformId,
    platform_url: PARAMS.platformUrl,
    platform_title: PARAMS.platformTitle,
    platform_contract: "EE",
    platform_version: "1.260930.0",
    state: "s-123",
  });
});

test("the unregister page only names the platform", () => {
  const url = new URL(xtmHubRegistrationPageUrl("unregister", PARAMS));
  assert.equal(url.pathname, "/redirect/unregister-xtmone");
  assert.deepEqual(Object.fromEntries(url.searchParams), { platform_id: PARAMS.platformId, state: "s-123" });
});

test("a Hub URL that is no http(s) URL never becomes a page to open", () => {
  assert.throws(() => xtmHubRegistrationPageUrl("register", { ...PARAMS, hubUrl: "javascript:alert(1)" }));
  assert.throws(() => xtmHubOrigin("javascript:alert(1)"));
  assert.equal(xtmHubOrigin("https://hub.example.com/sub/"), "https://hub.example.com");
});

// Generated, so no literal looks like a credential to a secret scanner.
const TOKEN = crypto.randomUUID();
const POPUP = { name: "the popup" };
const EXPECTED = { hubOrigin: "https://hub.example.com", popup: POPUP, state: "s-123" };
const message = (data: unknown, overrides: Partial<{ origin: string; source: unknown }> = {}) => ({
  data,
  origin: "https://hub.example.com",
  source: POPUP,
  ...overrides,
});

test("a register message from the popup and the Hub origin gives its token", () => {
  assert.deepEqual(readXtmHubRegistrationMessage(message({ action: "register", token: TOKEN, state: "s-123" }), EXPECTED), {
    action: "register",
    token: TOKEN,
  });
  assert.deepEqual(readXtmHubRegistrationMessage(message({ action: "unregister", state: "s-123" }), EXPECTED), {
    action: "unregister",
  });
  assert.deepEqual(readXtmHubRegistrationMessage(message({ action: "cancel", state: "s-123" }), EXPECTED), {
    action: "cancel",
  });
});

test("anything else is ignored", () => {
  const cases: [string, ReturnType<typeof message>][] = [
    ["another origin", message({ action: "register", token: TOKEN }, { origin: "https://evil.example.com" })],
    ["a lookalike origin", message({ action: "register", token: TOKEN }, { origin: "https://hub.example.com.evil.com" })],
    ["another window", message({ action: "register", token: TOKEN }, { source: { name: "another" } })],
    ["no window", message({ action: "register", token: TOKEN }, { source: null })],
    ["another state", message({ action: "register", token: TOKEN, state: "s-999" })],
    // A stale document in the reused popup, or a Hub that echoes no state:
    // the paste fallback covers the latter.
    ["no state", message({ action: "register", token: TOKEN })],
    ["no state on unregister", message({ action: "unregister" })],
    ["a state that is no string", message({ action: "register", token: TOKEN, state: 123 })],
    ["a token that is no UUID", message({ action: "register", token: "<img src=x>" })],
    ["no token", message({ action: "register" })],
    ["an unknown action", message({ action: "set-token", token: TOKEN })],
    ["a string", message("register")],
    ["null", message(null)],
  ];
  for (const [reason, event] of cases) {
    assert.equal(readXtmHubRegistrationMessage(event, EXPECTED), null, reason);
  }
  assert.equal(
    readXtmHubRegistrationMessage(message({ action: "register", token: TOKEN }), { ...EXPECTED, popup: null }),
    null,
    "no popup was opened",
  );
});

test("a pasted platform token must be a UUID", () => {
  assert.equal(isXtmHubPlatformToken(` ${TOKEN} `), true);
  assert.equal(isXtmHubPlatformToken("xhp_abc"), false);
  assert.equal(isXtmHubPlatformToken(""), false);
});

test("a registration goes only to an https Hub, or an http one on this machine, never to a fallback", () => {
  const cases: [string, string | null][] = [
    ["", null],
    ["   ", null],
    [" https://hub.example.com/ ", "https://hub.example.com"],
    ["https://intranet.example.com/xtm-hub/", "https://intranet.example.com/xtm-hub"],
    ["http://localhost:3002", "http://localhost:3002"],
    ["http://127.0.0.1:3002/", "http://127.0.0.1:3002"],
    ["http://[::1]:3002", "http://[::1]:3002"],
    ["hub.example.com", null],
    ["http://hub.example.com", null],
    ["http://10.0.0.5:3002", null],
    ["ftp://hub.example.com", null],
    ["javascript:alert(1)", null],
    ["https://user:pw@hub.example.com", null],
    ["https://hub.example.com/?next=x", null],
    ["https://hub.example.com/#frag", null],
  ];
  for (const [raw, expected] of cases) {
    assert.equal(xtmHubRegistrationUrl(raw), expected, JSON.stringify(raw));
  }
});

// ---------------------------------------------------------------------------
// Registration handshake: a fake window and fake timers, nothing real
// ---------------------------------------------------------------------------

type FakeEvent = { data: unknown; origin: string; source: unknown };

/** A window whose tab, listeners and timers the test drives and counts. */
function fakeHandshakeEnv({ blocked = false, startsClosed = false }: { blocked?: boolean; startsClosed?: boolean } = {}) {
  const listeners = new Set<(event: FakeEvent) => void>();
  const intervals = new Map<number, { handler: () => void; ms: number }>();
  const timeouts = new Map<number, { handler: () => void; ms: number }>();
  const opened: { url: string; name: string; features: string | undefined }[] = [];
  let nextId = 1;
  const tab = {
    closed: startsClosed,
    closeCalls: 0,
    close() {
      this.closeCalls += 1;
      this.closed = true;
    },
  };
  const window = {
    open(url: string, name: string, features?: string) {
      opened.push({ url, name, features });
      return blocked ? null : tab;
    },
    addEventListener(_type: "message", listener: (event: FakeEvent) => void) {
      listeners.add(listener);
    },
    removeEventListener(_type: "message", listener: (event: FakeEvent) => void) {
      listeners.delete(listener);
    },
  };
  const timers = {
    setInterval(handler: () => void, ms: number) {
      intervals.set(nextId, { handler, ms });
      return nextId++;
    },
    clearInterval(id: unknown) {
      intervals.delete(id as number);
    },
    setTimeout(handler: () => void, ms: number) {
      timeouts.set(nextId, { handler, ms });
      return nextId++;
    },
    clearTimeout(id: unknown) {
      timeouts.delete(id as number);
    },
  };
  return {
    window,
    timers,
    tab,
    opened,
    listeners,
    intervals,
    timeouts,
    /** Delivers an event to the listeners registered right now. */
    dispatch: (event: FakeEvent) => [...listeners].forEach((listener) => listener(event)),
    /** One tick of every interval. */
    poll: () => [...intervals.values()].forEach(({ handler }) => handler()),
    /** The timeout elapses. */
    elapse: () => [...timeouts.values()].forEach(({ handler }) => handler()),
    /** Nothing left that could still fire. */
    clean: () => listeners.size === 0 && intervals.size === 0 && timeouts.size === 0,
  };
}

const HANDSHAKE_PARAMS = {
  hubUrl: "https://hub.example.com/",
  platformId: PARAMS.platformId,
  platformUrl: PARAMS.platformUrl,
  platformTitle: PARAMS.platformTitle,
  platformContract: "CE" as const,
  platformVersion: PARAMS.platformVersion,
};

/** Starts a handshake on a fresh fake env; its answers carry state "s-123". */
function startHandshake(
  env = fakeHandshakeEnv(),
  extra: { action?: "register" | "unregister"; timeoutMs?: number; pollMs?: number } = {},
) {
  const handshake = startXtmHubHandshake({
    action: extra.action ?? "register",
    params: HANDSHAKE_PARAMS,
    window: env.window,
    timers: env.timers,
    newState: () => "s-123",
    timeoutMs: extra.timeoutMs,
    pollMs: extra.pollMs,
  });
  // The settled outcome, once the promise has delivered it.
  const result: { value?: Awaited<typeof handshake.outcome> } = {};
  void handshake.outcome.then((value) => {
    result.value = value;
  });
  return { env, ...handshake, result };
}

/** Lets promise callbacks run. */
const flush = () => new Promise<void>((resolve) => setImmediate(resolve));

const hubAnswer = (env: ReturnType<typeof fakeHandshakeEnv>, data: unknown, overrides: Partial<FakeEvent> = {}) =>
  env.dispatch({ data, origin: "https://hub.example.com", source: env.tab, ...overrides });

test("the handshake opens the named Hub tab synchronously, with every parameter and no noopener", () => {
  const env = fakeHandshakeEnv();
  startHandshake(env);
  // Opened before start returned: still inside the click that started it.
  assert.equal(env.opened.length, 1);
  const [{ url, name, features }] = env.opened;
  assert.equal(name, "xtm-hub-registration");
  assert.equal(features, undefined, "no window features: a tab, not a popup, and no noopener");
  const parsed = new URL(url);
  assert.equal(parsed.origin + parsed.pathname, "https://hub.example.com/redirect/register-xtmone");
  assert.deepEqual(Object.fromEntries(parsed.searchParams), {
    platform_id: PARAMS.platformId,
    platform_url: PARAMS.platformUrl,
    platform_title: PARAMS.platformTitle,
    platform_contract: "CE",
    platform_version: PARAMS.platformVersion,
    state: "s-123",
  });
});

test("the unregister handshake opens the unregister page", () => {
  const env = fakeHandshakeEnv();
  startHandshake(env, { action: "unregister" });
  const parsed = new URL(env.opened[0].url);
  assert.equal(parsed.pathname, "/redirect/unregister-xtmone");
  assert.deepEqual(Object.fromEntries(parsed.searchParams), { platform_id: PARAMS.platformId, state: "s-123" });
});

test("every handshake gets its own random state", () => {
  const states = new Set<string>();
  for (let i = 0; i < 5; i += 1) {
    const env = fakeHandshakeEnv();
    const { abort } = startXtmHubHandshake({ action: "register", params: HANDSHAKE_PARAMS, window: env.window, timers: env.timers });
    states.add(new URL(env.opened[0].url).searchParams.get("state") ?? "");
    abort();
  }
  assert.equal(states.size, 5);
  assert.ok(!states.has(""));
});

test("a Hub URL the registration refuses throws before any tab is opened", () => {
  // The registration rule: https, or http on this machine only.
  for (const hubUrl of ["javascript:alert(1)", "http://hub.example.com", "http://10.0.0.5:3002", "https://user:pw@hub.example.com", "https://hub.example.com/?x=1", "https://hub.example.com/#f", ""]) {
    const env = fakeHandshakeEnv();
    assert.throws(
      () =>
        startXtmHubHandshake({
          action: "register",
          params: { ...HANDSHAKE_PARAMS, hubUrl },
          window: env.window,
          timers: env.timers,
        }),
      hubUrl,
    );
    assert.equal(env.opened.length, 0, hubUrl);
    assert.ok(env.clean(), hubUrl);
  }
});

test("a Hub on this machine over http is accepted, and its origin is the one that answers", async () => {
  const env = fakeHandshakeEnv();
  const handshake = startXtmHubHandshake({
    action: "register",
    params: { ...HANDSHAKE_PARAMS, hubUrl: "http://localhost:3002/" },
    window: env.window,
    timers: env.timers,
    newState: () => "s-123",
  });
  assert.equal(new URL(env.opened[0].url).origin, "http://localhost:3002");
  // The default test Hub's origin is no longer the Hub's.
  hubAnswer(env, { action: "cancel", state: "s-123" });
  assert.equal(env.listeners.size, 1);
  env.dispatch({ data: { action: "cancel", state: "s-123" }, origin: "http://localhost:3002", source: env.tab });
  assert.deepEqual(await handshake.outcome, { outcome: "cancel" });
  assert.ok(env.clean());
});

test("a blocked open is reported and leaves no listener or timer behind", async () => {
  const env = fakeHandshakeEnv({ blocked: true });
  const { outcome, abort } = startHandshake(env);
  assert.deepEqual(await outcome, { outcome: "blocked" });
  assert.equal(env.opened.length, 1);
  assert.ok(env.clean());
  abort();
  assert.deepEqual(await outcome, { outcome: "blocked" });
});

test("a window that comes back already closed is a blocked open, not a closed tab", async () => {
  const env = fakeHandshakeEnv({ startsClosed: true });
  const { outcome } = startHandshake(env);
  assert.deepEqual(await outcome, { outcome: "blocked" });
  assert.equal(env.tab.closeCalls, 0);
  assert.ok(env.clean());
});

test("a Hub register, unregister or cancel ends the handshake and closes the tab", async () => {
  const cases: [unknown, unknown][] = [
    [{ action: "register", token: TOKEN, state: "s-123" }, { outcome: "register", token: TOKEN }],
    [{ action: "unregister", state: "s-123" }, { outcome: "unregister" }],
    [{ action: "cancel", state: "s-123" }, { outcome: "cancel" }],
  ];
  for (const [data, expected] of cases) {
    const { env, outcome } = startHandshake();
    hubAnswer(env, data);
    assert.deepEqual(await outcome, expected);
    assert.equal(env.tab.closeCalls, 1, JSON.stringify(expected));
    assert.ok(env.clean(), JSON.stringify(expected));
  }
});

test("the Hub's extra fields never reach the outcome", async () => {
  const { env, outcome } = startHandshake();
  hubAnswer(env, { action: "register", token: TOKEN, state: "s-123", organizationName: "Evil Corp", extra: { a: 1 } });
  const result = await outcome;
  assert.deepEqual(result, { outcome: "register", token: TOKEN });
  assert.deepEqual(Object.keys(result).sort(), ["outcome", "token"]);
});

test("a message that is not the Hub tab's valid answer is dropped and the handshake goes on", async () => {
  const cases: [string, Parameters<typeof hubAnswer>[1], Partial<FakeEvent>][] = [
    ["another origin", { action: "register", token: TOKEN, state: "s-123" }, { origin: "https://evil.example.com" }],
    ["a lookalike origin", { action: "cancel", state: "s-123" }, { origin: "https://hub.example.com.evil.com" }],
    ["another window", { action: "register", token: TOKEN, state: "s-123" }, { source: { name: "another" } }],
    ["no window", { action: "register", token: TOKEN, state: "s-123" }, { source: null }],
    ["a wrong state", { action: "register", token: TOKEN, state: "s-999" }, {}],
    ["no state", { action: "register", token: TOKEN }, {}],
    ["no state on cancel", { action: "cancel" }, {}],
    ["a token that is no UUID", { action: "register", token: "<img src=x>", state: "s-123" }, {}],
    ["no token", { action: "register", state: "s-123" }, {}],
    ["an unknown action", { action: "set-token", token: TOKEN, state: "s-123" }, {}],
    ["a string", "register", {}],
    ["null", null, {}],
  ];
  const { env, result } = startHandshake();
  for (const [reason, data, overrides] of cases) {
    hubAnswer(env, data, overrides);
    await flush();
    assert.equal(result.value, undefined, reason);
    assert.equal(env.tab.closeCalls, 0, reason);
    assert.equal(env.listeners.size, 1, reason);
  }
  // Still listening: the real answer ends it.
  hubAnswer(env, { action: "cancel", state: "s-123" });
  await flush();
  assert.deepEqual(result.value, { outcome: "cancel" });
});

test("a tab the user closes is detected by the polling, one poll after it is first seen closed", async () => {
  const { env, result } = startHandshake();
  const [{ ms }] = [...env.intervals.values()];
  assert.equal(ms, 500);
  env.poll();
  env.tab.closed = true;
  env.poll();
  await flush();
  assert.equal(result.value, undefined, "seen closed once: a posted answer may still be on its way");
  env.poll();
  await flush();
  assert.deepEqual(result.value, { outcome: "closed" });
  assert.equal(env.tab.closeCalls, 0, "already closed");
  assert.ok(env.clean());
});

test("an answer posted just before the Hub tab closed itself still wins over the closed tab", async () => {
  const { env, outcome } = startHandshake();
  env.tab.closed = true;
  env.poll();
  hubAnswer(env, { action: "register", token: TOKEN, state: "s-123" });
  assert.deepEqual(await outcome, { outcome: "register", token: TOKEN });
  env.poll();
  assert.ok(env.clean());
});

test("a handshake that never ends times out and closes the tab", async () => {
  const { env, outcome } = startHandshake(fakeHandshakeEnv(), { timeoutMs: 1234, pollMs: 50 });
  assert.deepEqual([...env.timeouts.values()].map(({ ms }) => ms), [1234]);
  assert.deepEqual([...env.intervals.values()].map(({ ms }) => ms), [50]);
  env.elapse();
  assert.deepEqual(await outcome, { outcome: "timeout" });
  assert.equal(env.tab.closeCalls, 1);
  assert.ok(env.clean());
});

test("the default timeout is minutes, not seconds", () => {
  const { env, abort } = startHandshake();
  const [{ ms }] = [...env.timeouts.values()];
  assert.ok(ms >= 5 * 60 * 1000, String(ms));
  abort();
});

test("abort ends the handshake and cleans up, leaving the tab for the restart to reuse by name", async () => {
  const { env, outcome, abort } = startHandshake();
  abort();
  assert.deepEqual(await outcome, { outcome: "aborted" });
  assert.equal(env.tab.closeCalls, 0);
  assert.ok(env.clean());
});

test("the handshake settles once: nothing after the first ending changes it or closes twice", async () => {
  const { env, outcome, abort } = startHandshake();
  const staleListener = [...env.listeners][0];
  const staleTick = [...env.intervals.values()][0].handler;
  const staleTimeout = [...env.timeouts.values()][0].handler;
  hubAnswer(env, { action: "register", token: TOKEN, state: "s-123" });
  // Even the callbacks a runtime had already queued do nothing.
  staleListener({ data: { action: "cancel", state: "s-123" }, origin: "https://hub.example.com", source: env.tab });
  env.tab.closed = true;
  staleTick();
  staleTick();
  staleTimeout();
  abort();
  abort();
  assert.deepEqual(await outcome, { outcome: "register", token: TOKEN });
  assert.equal(env.tab.closeCalls, 1);
  assert.ok(env.clean());
});

test("a second answer after the first is ignored", async () => {
  const { env, outcome } = startHandshake();
  hubAnswer(env, { action: "unregister", state: "s-123" });
  hubAnswer(env, { action: "register", token: TOKEN, state: "s-123" });
  assert.deepEqual(await outcome, { outcome: "unregister" });
  assert.equal(env.tab.closeCalls, 1);
});

// The registration card's address (#3596): the Filigran Experience page while its flag is on.

test("the registration path follows the flag in XTM One mode", () => {
  assert.equal(xtmHubRegistrationPath({ xtmOne: true, filigranExperience: true }), "/filigran-experience#xtm-hub");
  assert.equal(xtmHubRegistrationPath({ xtmOne: true, filigranExperience: false }), "/settings/platform#xtm-hub");
});

test("the registration path does not exist in Copilot mode, whatever the flag says", () => {
  assert.equal(xtmHubRegistrationPath({ xtmOne: false, filigranExperience: true }), null);
  assert.equal(xtmHubRegistrationPath({ xtmOne: false, filigranExperience: false }), null);
});

test("a trial licence is a valid licence of the trial type", () => {
  assert.equal(isTrialLicense({ valid: true, license_type: "trial" }), true);
  assert.equal(isTrialLicense({ valid: false, license_type: "trial" }), false);
  assert.equal(isTrialLicense({ valid: true, license_type: "enterprise" }), false);
  assert.equal(isTrialLicense({ valid: true, license_type: null }), false);
  assert.equal(isTrialLicense(null), false);
});

const PERSONAL = "/integrations/new?provider=xtm_hub";
const connect = (isAdmin: boolean, trialLicense: boolean, filigranExperience: boolean, xtmOne = true) =>
  xtmHubConnectPath({ isAdmin, trialLicense, xtmOne, filigranExperience });

test("the Connect pill, flag on: an administrator goes to the XTM Hub section, anyone else keeps the personal integration", () => {
  assert.equal(connect(true, false, true), "/filigran-experience#xtm-hub");
  assert.equal(connect(false, false, true), PERSONAL);
});

test("the Connect pill, flag on: a trial licence gets none, for an administrator or not", () => {
  assert.equal(connect(true, true, true), null);
  assert.equal(connect(false, true, true), null);
});

test("the Connect pill, flag off: exactly as before, a trial licence included", () => {
  assert.equal(connect(true, false, false), "/settings/platform#xtm-hub");
  assert.equal(connect(false, false, false), PERSONAL);
  assert.equal(connect(true, true, false), "/settings/platform#xtm-hub");
  assert.equal(connect(false, true, false), PERSONAL);
});

test("the Connect pill never points to the Filigran Experience page in Copilot mode", () => {
  for (const [isAdmin, trialLicense, flag] of [[true, false, true], [true, true, true], [false, false, true], [true, false, false]] as const) {
    const path = connect(isAdmin, trialLicense, flag, false);
    assert.ok(path === null || !path.includes("filigran-experience"), `${isAdmin} ${trialLicense} ${flag}`);
  }
  assert.equal(connect(true, false, true, false), PERSONAL);
});

// The pill's wiring (#3596): drawn or not, and where `Connect XTM Hub` leads.
const pillConnect = (
  present: boolean,
  isAdmin: boolean,
  trialLicense: boolean,
  filigranExperience: boolean,
  { flagKnown = true, xtmOne = true } = {},
) => xtmHubPillConnect({ present, flagKnown, isAdmin, trialLicense, xtmOne, filigranExperience });

test("the pill, flag on, not registered: an administrator's Connect opens the XTM Hub section, a non-admin's the personal integration, a trial's is not drawn", () => {
  assert.deepEqual(pillConnect(false, true, false, true), { shown: true, connectPath: "/filigran-experience#xtm-hub" });
  assert.deepEqual(pillConnect(false, false, false, true), { shown: true, connectPath: PERSONAL });
  assert.deepEqual(pillConnect(false, true, true, true), { shown: false, connectPath: null });
  assert.deepEqual(pillConnect(false, false, true, true), { shown: false, connectPath: null });
});

test("the pill, flag off, not registered: exactly as before, a trial included", () => {
  assert.deepEqual(pillConnect(false, true, false, false), { shown: true, connectPath: "/settings/platform#xtm-hub" });
  assert.deepEqual(pillConnect(false, false, false, false), { shown: true, connectPath: PERSONAL });
  assert.deepEqual(pillConnect(false, true, true, false), { shown: true, connectPath: "/settings/platform#xtm-hub" });
});

test("a present pill (registered, or an XTM Hub integration) is always drawn, a trial and the flag included", () => {
  for (const isAdmin of [true, false]) {
    for (const trial of [true, false]) {
      for (const flag of [true, false]) assert.equal(pillConnect(true, isAdmin, trial, flag).shown, true);
    }
  }
});

test("the pill offers no Connect until the flag is known, and never hides a present pill", () => {
  assert.deepEqual(pillConnect(false, true, false, false, { flagKnown: false }), { shown: false, connectPath: null });
  assert.deepEqual(pillConnect(true, true, false, false, { flagKnown: false }), { shown: true, connectPath: null });
});
