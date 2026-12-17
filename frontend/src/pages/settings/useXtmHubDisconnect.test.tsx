// Disconnect through the Hub tab handshake, on its own: the unregister page
// opened by name from the click, the answer read only from that tab, the
// local data deleted (DELETE /registration, real mutation, mocked network)
// only for the Hub's unregister answer, every other outcome told or silent
// with the connection untouched, one handshake at a time, and none left
// running once the page is left.

import { useState, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClientProvider } from "@tanstack/react-query";
import { IntlProvider } from "react-intl";
import { act, render, renderHook, screen } from "@testing-library/react";

import { ToastProvider } from "@/components/ui/toast";
import { testQueryClient } from "@/testing/providers";
import type { XtmHubRegistration } from "@/types";
import { useXtmHubDisconnect } from "./useXtmHubDisconnect";

const HUB = "https://hub.example.com";
const registration: XtmHubRegistration = {
  status: "registered",
  hub_url: HUB,
  default_hub_url: HUB,
  registered_at: "2026-10-01T09:30:00Z",
  last_check_at: null,
  last_check_result: "active",
  register_params: { platform_id: "platform-1", platform_version: "1.0.0", platform_identifier: "xtmone" },
};
const forgotten: XtmHubRegistration = { ...registration, status: "unregistered", hub_url: null, registered_at: null };

const net = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock("@/lib/api", () => ({ api: net }));
vi.mock("@/hooks/usePlatformConfig", () => ({
  useEdition: () => "community",
  usePlatformName: (fallback: string) => fallback,
}));

// The providers with props that keep their identity across renders.
const client = testQueryClient();
const messages = {};
const ignore = () => {};
function wrapper({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={client}>
      <IntlProvider locale="en" messages={messages} onError={ignore}>
        <ToastProvider>{children}</ToastProvider>
      </IntlProvider>
    </QueryClientProvider>
  );
}

const newTab = () => ({ closed: false, close: vi.fn() });
type Tab = ReturnType<typeof newTab>;

function setup(tab: Tab | null = newTab()) {
  const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window | null);
  const hook = renderHook(() => useXtmHubDisconnect({ registration, hubUrl: HUB }), { wrapper });
  return { tab, open, hook };
}
const stateOf = (open: ReturnType<typeof setup>["open"], call = 0) =>
  new URL(String(open.mock.calls[call][0])).searchParams.get("state") ?? "";
const post = (tab: Tab | null, data: unknown, origin = HUB) =>
  act(() => {
    window.dispatchEvent(new MessageEvent("message", { data, origin, source: tab as unknown as MessageEventSource }));
  });
/** Lets the outcome promise deliver to the hook, and a mutation settle. */
const flush = () => act(async () => {});
const failedToast = (description: string) => {
  expect(screen.getByText("XTM Hub disconnection failed")).toBeTruthy();
  expect(screen.getByText(description)).toBeTruthy();
};
const CANCELLED = "XTM Hub disconnection cancelled. This platform is still connected.";

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  net.get.mockReset();
  net.post.mockReset();
  net.delete.mockReset();
  client.clear();
});

describe("useXtmHubDisconnect", () => {
  it("opens the named Hub unregister page from the click, with this platform's id and a state, and no window features", () => {
    const { open, hook } = setup();

    act(() => hook.result.current.disconnect());
    // Opened before disconnect() returned, with exactly a URL and a name: a tab, not a popup.
    expect(open).toHaveBeenCalledTimes(1);
    expect(open).toHaveBeenCalledWith(expect.any(String), "xtm-hub-registration");
    const url = new URL(String(open.mock.calls[0][0]));
    expect(url.origin + url.pathname).toBe(`${HUB}/redirect/unregister-xtmone`);
    // The unregister page names the platform and carries the state; the register-only parameters stay out.
    expect(Object.fromEntries(url.searchParams)).toEqual({
      platform_id: "platform-1",
      state: expect.stringMatching(/\S+/),
    });
    expect(hook.result.current.waiting).toBe(true);
    expect(net.delete).not.toHaveBeenCalled();
  });

  it("deletes the local registration once, on the Hub's unregister answer only, and tells the success", async () => {
    net.delete.mockResolvedValue(forgotten);
    const { tab, open, hook } = setup();
    act(() => hook.result.current.disconnect());
    expect(net.delete).not.toHaveBeenCalled();

    post(tab, { action: "unregister", state: stateOf(open) });
    await flush();
    expect(net.delete).toHaveBeenCalledTimes(1);
    expect(net.delete.mock.calls[0][0]).toBe("/xtm-hub/registration");
    expect(screen.getByText("This platform is no longer registered with the XTM Hub")).toBeTruthy();
    expect(hook.result.current.waiting).toBe(false);
    // The card reads the registration from the cache: Not connected with no reload.
    expect(client.getQueryData(["xtm-hub", "registration"])).toEqual(forgotten);
    expect(tab?.close).toHaveBeenCalled();
  });

  it("ignores a message with another state, no state, another origin or another source", async () => {
    const { tab, open, hook } = setup();
    act(() => hook.result.current.disconnect());
    const state = stateOf(open);

    post(tab, { action: "unregister", state: "another-state" });
    post(tab, { action: "unregister" });
    post(tab, { action: "unregister", state }, "https://evil.example.com");
    post(newTab(), { action: "unregister", state });
    await flush();

    expect(net.delete).not.toHaveBeenCalled();
    expect(hook.result.current.waiting).toBe(true);
    expect(screen.queryByText("XTM Hub disconnection failed")).toBeNull();
  });

  it("tells a register answer, never deletes, and lets Disconnect be tried again", async () => {
    const { tab, open, hook } = setup();
    act(() => hook.result.current.disconnect());

    post(tab, { action: "register", token: "11111111-1111-4111-8111-111111111111", state: stateOf(open) });
    await flush();
    failedToast("The XTM Hub did not answer with an unregistration. Try again.");
    expect(net.delete).not.toHaveBeenCalled();
    expect(hook.result.current.waiting).toBe(false);

    act(() => hook.result.current.disconnect());
    expect(open).toHaveBeenCalledTimes(2);
    expect(hook.result.current.waiting).toBe(true);
  });

  it("tells, neutrally, a cancel on the Hub, never deletes, and lets Disconnect be tried again", async () => {
    const { tab, open, hook } = setup();
    act(() => hook.result.current.disconnect());

    post(tab, { action: "cancel", state: stateOf(open) });
    await flush();
    expect(screen.getByText(CANCELLED)).toBeTruthy();
    expect(screen.queryByText("XTM Hub disconnection failed")).toBeNull();
    expect(net.delete).not.toHaveBeenCalled();
    expect(hook.result.current.waiting).toBe(false);

    act(() => hook.result.current.disconnect());
    expect(open).toHaveBeenCalledTimes(2);
  });

  it("tells a tab seen closed on two polls in a row the same neutral way, and never deletes", async () => {
    vi.useFakeTimers();
    const { tab, hook } = setup();
    act(() => hook.result.current.disconnect());

    tab!.closed = true;
    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    expect(hook.result.current.waiting).toBe(true);
    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    expect(screen.getByText(CANCELLED)).toBeTruthy();
    expect(screen.queryByText("XTM Hub disconnection failed")).toBeNull();
    expect(hook.result.current.waiting).toBe(false);
    expect(net.delete).not.toHaveBeenCalled();
  });

  it("tells a Hub that did not answer within ten minutes, and never deletes", async () => {
    vi.useFakeTimers();
    const { hook } = setup();
    act(() => hook.result.current.disconnect());

    await act(async () => {
      vi.advanceTimersByTime(10 * 60 * 1000);
    });
    failedToast("The XTM Hub did not answer in time. Try again.");
    expect(hook.result.current.waiting).toBe(false);
    expect(net.delete).not.toHaveBeenCalled();
  });

  it("tells a blocked Hub tab, does not wait and never deletes", async () => {
    const { hook } = setup(null);

    act(() => hook.result.current.disconnect());
    await flush();
    failedToast("The browser blocked the XTM Hub window. Allow pop-ups for this site and try again.");
    expect(hook.result.current.waiting).toBe(false);
    expect(net.delete).not.toHaveBeenCalled();
  });

  it("tells the error of a delete that failed, keeps the cache as it was, and lets Disconnect be tried again", async () => {
    client.setQueryData(["xtm-hub", "registration"], registration);
    net.delete.mockRejectedValue(new Error("The platform could not forget its registration"));
    const { tab, open, hook } = setup();
    act(() => hook.result.current.disconnect());

    post(tab, { action: "unregister", state: stateOf(open) });
    await flush();
    failedToast("The platform could not forget its registration");
    expect(screen.queryByText("This platform is no longer registered with the XTM Hub")).toBeNull();
    expect(client.getQueryData(["xtm-hub", "registration"])).toEqual(registration);
    expect(hook.result.current.waiting).toBe(false);

    net.delete.mockResolvedValue(forgotten);
    act(() => hook.result.current.disconnect());
    expect(open).toHaveBeenCalledTimes(2);
    post(tab, { action: "unregister", state: stateOf(open, 1) });
    await flush();
    expect(net.delete).toHaveBeenCalledTimes(2);
    expect(client.getQueryData(["xtm-hub", "registration"])).toEqual(forgotten);
  });

  it("shows exactly one error toast for a failing delete, with the app's own mutation cache mounted", async () => {
    const appClient = testQueryClient({ appMutationCache: true });
    function appWrapper({ children }: { children: ReactNode }) {
      return (
        <QueryClientProvider client={appClient}>
          <IntlProvider locale="en" messages={messages} onError={ignore}>
            <ToastProvider>{children}</ToastProvider>
          </IntlProvider>
        </QueryClientProvider>
      );
    }
    net.delete.mockRejectedValue(new Error("The platform could not forget its registration"));
    const tab = newTab();
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    const hook = renderHook(() => useXtmHubDisconnect({ registration, hubUrl: HUB }), { wrapper: appWrapper });
    act(() => hook.result.current.disconnect());

    post(tab, { action: "unregister", state: stateOf(open) });
    await flush();
    failedToast("The platform could not forget its registration");
    // Not the app-wide "Error" toast on top of it.
    expect(screen.queryByText("Error")).toBeNull();
    expect(screen.getAllByText("The platform could not forget its registration")).toHaveLength(1);
  });

  it("tells the outcome of a delete already sent even when the page is left meanwhile", async () => {
    let finish: (value: XtmHubRegistration) => void = () => {};
    net.delete.mockReturnValue(new Promise<XtmHubRegistration>((resolve) => (finish = resolve)));
    const tab = newTab();
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    const probe: { current?: ReturnType<typeof useXtmHubDisconnect>; hide?: () => void } = {};
    function Consumer() {
      probe.current = useXtmHubDisconnect({ registration, hubUrl: HUB });
      return null;
    }
    function Page() {
      const [shown, setShown] = useState(true);
      probe.hide = () => setShown(false);
      return shown ? <Consumer /> : null;
    }
    render(<Page />, { wrapper });
    act(() => probe.current!.disconnect());
    post(tab, { action: "unregister", state: stateOf(open) });
    await flush();
    expect(net.delete).toHaveBeenCalledTimes(1);

    act(() => probe.hide!());
    await act(async () => finish(forgotten));
    expect(screen.getByText("This platform is no longer registered with the XTM Hub")).toBeTruthy();
    expect(client.getQueryData(["xtm-hub", "registration"])).toEqual(forgotten);
  });

  it("is silent when cancelled from the card, never deletes, and closes the Hub tab so a late confirmation there cannot unregister", async () => {
    const { tab, hook } = setup();
    act(() => hook.result.current.disconnect());

    act(() => hook.result.current.cancel());
    expect(hook.result.current.waiting).toBe(false);
    await flush();
    expect(screen.queryByText("XTM Hub disconnection failed")).toBeNull();
    expect(screen.queryByText(CANCELLED)).toBeNull();
    expect(net.delete).not.toHaveBeenCalled();
    expect(tab?.close).toHaveBeenCalledTimes(1);
  });

  it("aborts on unmount: no listener left, no delete for a late answer, no message", async () => {
    const { tab, open, hook } = setup();
    act(() => hook.result.current.disconnect());
    const state = stateOf(open);
    const remove = vi.spyOn(window, "removeEventListener");

    hook.unmount();
    expect(remove.mock.calls.filter(([type]) => type === "message")).toHaveLength(1);
    post(tab, { action: "unregister", state });
    await flush();
    expect(net.delete).not.toHaveBeenCalled();
    expect(screen.queryByText(CANCELLED)).toBeNull();
  });

  it("aborts the running handshake when disconnect is called again, and the old one never clobbers the new one", async () => {
    net.delete.mockResolvedValue(forgotten);
    const first = newTab();
    const second = newTab();
    const open = vi.spyOn(window, "open").mockReturnValueOnce(first as unknown as Window).mockReturnValueOnce(second as unknown as Window);
    const hook = renderHook(() => useXtmHubDisconnect({ registration, hubUrl: HUB }), { wrapper });
    const listen = vi.spyOn(window, "addEventListener");
    const remove = vi.spyOn(window, "removeEventListener");

    act(() => hook.result.current.disconnect());
    act(() => hook.result.current.disconnect());
    await flush();
    // The first listener went when the second began; only the second remains.
    expect(listen.mock.calls.filter(([type]) => type === "message")).toHaveLength(2);
    expect(remove.mock.calls.filter(([type]) => type === "message")).toHaveLength(1);
    expect(hook.result.current.waiting).toBe(true);
    expect(screen.queryByText(CANCELLED)).toBeNull();

    post(first, { action: "unregister", state: stateOf(open, 0) });
    expect(net.delete).not.toHaveBeenCalled();
    post(second, { action: "unregister", state: stateOf(open, 1) });
    await flush();
    expect(net.delete).toHaveBeenCalledTimes(1);
    expect(hook.result.current.waiting).toBe(false);
  });

  it("opens nothing without a registration or a valid Hub", () => {
    const open = vi.spyOn(window, "open");
    const noHub = renderHook(() => useXtmHubDisconnect({ registration, hubUrl: null }), { wrapper });
    const noRegistration = renderHook(() => useXtmHubDisconnect({ registration: undefined, hubUrl: HUB }), { wrapper });

    act(() => noHub.result.current.disconnect());
    act(() => noRegistration.result.current.disconnect());
    expect(open).not.toHaveBeenCalled();
    expect(noHub.result.current.waiting).toBe(false);
  });
});
