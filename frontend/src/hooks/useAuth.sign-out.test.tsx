// Signing out ends the session on the server without making this browser wait
// for it, and a session refused afterwards never drops a newer one.

import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SESSION_END_REASON_KEY, SESSION_RETURN_PATH_KEY } from "@/lib/session";

const calls = vi.fn();

/** A page just loaded: `lib/api` keeps a one-shot latch per page. */
async function page() {
  vi.resetModules();
  const api = await import("@/lib/api");
  const { signOut } = await import("./useAuth");
  return { ...api, signOut };
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  // Where the test before signed out to.
  window.history.replaceState(null, "", "/");
  calls.mockReset().mockResolvedValue(new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", calls);
  // jsdom does not navigate; what the app stores is what is checked.
  vi.spyOn(console, "error").mockImplementation(() => undefined);
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("signOut", () => {
  it("ends the session on the server and forgets it", async () => {
    const { setToken, getToken, signOut } = await page();
    setToken("mine");
    signOut(new QueryClient());
    expect(calls).toHaveBeenCalledTimes(1);
    const [url, init] = calls.mock.calls[0] as [string, RequestInit];
    expect(url).toMatch(/\/auth\/logout$/);
    expect(init).toMatchObject({ method: "POST", keepalive: true, headers: { Authorization: "Bearer mine" } });
    expect(getToken()).toBeNull();
  });

  it("signs out of this browser even when the server does not answer", async () => {
    calls.mockRejectedValue(new TypeError("offline"));
    const { setToken, getToken, signOut } = await page();
    setToken("mine");
    signOut(new QueryClient());
    await Promise.resolve();
    expect(getToken()).toBeNull();
  });

  it("ends the administrator's session with the impersonation", async () => {
    const { setToken, startImpersonation, isImpersonating, signOut } = await page();
    setToken("admin");
    startImpersonation("target");
    signOut(new QueryClient());
    const [, init] = calls.mock.calls[0] as [string, RequestInit];
    expect(init.headers).toEqual({ Authorization: "Bearer admin" });
    expect(isImpersonating()).toBe(false);
  });
});

describe("a session refused after a sign-out in another tab", () => {
  it("signs this tab out, with no page to come back to", async () => {
    const { setToken, getToken, endSession } = await page();
    setToken("mine");
    endSession("signed_out", "mine");
    expect(getToken()).toBeNull();
    expect(sessionStorage.getItem(SESSION_RETURN_PATH_KEY)).toBeNull();
  });

  it("keeps the newer session the person signed in with since", async () => {
    const { setToken, getToken, endSession } = await page();
    setToken("newer");
    endSession("signed_out", "older");
    expect(getToken()).toBe("newer");
  });

  it("an expired session still remembers the page to come back to", async () => {
    const { setToken, getToken, endSession } = await page();
    setToken("mine");
    endSession("lifetime", "mine");
    expect(getToken()).toBeNull();
    expect(sessionStorage.getItem(SESSION_RETURN_PATH_KEY)).toBe("/");
  });
});

describe("another tab ends the session this page shows", () => {
  const TOKEN = "copilot_token";
  /** What the browser tells this tab once another one changed the storage they share. */
  const changed = (key: string | null, newValue: string | null = null) =>
    window.dispatchEvent(new StorageEvent("storage", { key, oldValue: "mine", newValue }));
  /** `endSession` leaves its reason as it signs out: none left means it did not run. */
  const ended = () => localStorage.getItem(SESSION_END_REASON_KEY);
  const refused = () => new Response(JSON.stringify({ detail: "Not authenticated" }), { status: 401 });

  it("signs this page out as soon as the token goes", async () => {
    const { followStoredSession } = await page();
    const stop = followStoredSession();
    changed(TOKEN);
    expect(ended()).toBe("signed_out");
    expect(sessionStorage.getItem(SESSION_RETURN_PATH_KEY)).toBeNull();
    stop();
  });

  it("signs this page out when the whole storage is cleared", async () => {
    const { followStoredSession } = await page();
    const stop = followStoredSession();
    changed(null);
    expect(ended()).toBe("signed_out");
    stop();
  });

  it("keeps the reason the other tab ended it for, and the page to come back to", async () => {
    const { followStoredSession } = await page();
    const stop = followStoredSession();
    localStorage.setItem(SESSION_END_REASON_KEY, "idle");
    changed(TOKEN);
    expect(ended()).toBe("idle");
    expect(sessionStorage.getItem(SESSION_RETURN_PATH_KEY)).toBe("/");
    stop();
  });

  it("ends nothing when the token is replaced, or another key changes", async () => {
    const { followStoredSession, setToken, getToken } = await page();
    const stop = followStoredSession();
    changed("theme");
    expect(ended()).toBeNull();
    setToken("impersonated");
    changed(TOKEN, "impersonated");
    expect(ended()).toBeNull();
    expect(getToken()).toBe("impersonated");
    stop();
  });

  it("signs this page out when a request left without a token is refused", async () => {
    const { followStoredSession, api } = await page();
    const stop = followStoredSession();
    calls.mockResolvedValue(refused());
    await expect(api.get("/agents")).rejects.toMatchObject({ status: 401 });
    expect(ended()).toBe("signed_out");
    stop();
  });

  it("leaves the sign-in and public pages alone", async () => {
    const { followStoredSession, api } = await page();
    followStoredSession()();
    changed(TOKEN);
    calls.mockResolvedValue(refused());
    await expect(api.post("/auth/login", {})).rejects.toThrow("Not authenticated");
    expect(ended()).toBeNull();
  });
});
