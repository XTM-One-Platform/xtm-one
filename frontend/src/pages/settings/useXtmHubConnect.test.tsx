// Connect through the Hub tab handshake, on its own: the tab opened by name
// from the click, the answer read only from that tab, every outcome handled
// (the token sent only for a register answer, the others told or silent), one
// handshake at a time, and none left running once the page is left.

import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClientProvider } from "@tanstack/react-query";
import { IntlProvider } from "react-intl";
import { act, renderHook, screen } from "@testing-library/react";

import { ToastProvider } from "@/components/ui/toast";
import { platformOrigin } from "@/lib/base-path";
import { testQueryClient } from "@/testing/providers";
import type { XtmHubRegistration } from "@/types";
import { useXtmHubConnect } from "./useXtmHubConnect";

const HUB = "https://hub.example.com";
const TOKEN = "11111111-1111-4111-8111-111111111111";
const registration: XtmHubRegistration = {
  status: "unregistered",
  hub_url: null,
  default_hub_url: HUB,
  registered_at: null,
  last_check_at: null,
  last_check_result: null,
  register_params: { platform_id: "platform-1", platform_version: "1.0.0", platform_identifier: "xtmone" },
};

const registerMutate = vi.fn();
vi.mock("@/hooks/api/useXtmHubApi", () => ({
  useRegisterXtmHub: () => ({ mutate: registerMutate, isPending: false }),
}));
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
  const hook = renderHook(() => useXtmHubConnect({ registration, hubUrl: HUB }), { wrapper });
  return { tab, open, hook };
}
const stateOf = (open: ReturnType<typeof setup>["open"], call = 0) =>
  new URL(String(open.mock.calls[call][0])).searchParams.get("state") ?? "";
const post = (tab: Tab | null, data: unknown, origin = HUB) =>
  act(() => {
    window.dispatchEvent(new MessageEvent("message", { data, origin, source: tab as unknown as MessageEventSource }));
  });
/** Lets the outcome promise deliver to the hook. */
const flush = () => act(async () => {});
const failedToast = (description: string) => {
  expect(screen.getByText("XTM Hub registration failed")).toBeTruthy();
  expect(screen.getByText(description)).toBeTruthy();
};

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  registerMutate.mockReset();
});

describe("useXtmHubConnect", () => {
  it("opens the named Hub tab from the click, with this platform's parameters and a state, and no window features", () => {
    const { open, hook } = setup();

    act(() => hook.result.current.connect());
    // Opened before connect() returned, with exactly a URL and a name: a tab, not a popup.
    expect(open).toHaveBeenCalledTimes(1);
    expect(open).toHaveBeenCalledWith(expect.any(String), "xtm-hub-registration");
    const url = new URL(String(open.mock.calls[0][0]));
    expect(url.origin + url.pathname).toBe(`${HUB}/redirect/register-xtmone`);
    expect(Object.fromEntries(url.searchParams)).toEqual({
      platform_id: "platform-1",
      platform_url: platformOrigin(),
      platform_title: "XTM One",
      platform_contract: "CE",
      platform_version: "1.0.0",
      state: expect.stringMatching(/\S+/),
    });
    expect(hook.result.current.waiting).toBe(true);
  });

  it("sends the token of the Hub's register answer with the target Hub, and tells the success", async () => {
    registerMutate.mockImplementation((_variables, options) => options.onSuccess());
    const { tab, open, hook } = setup();
    act(() => hook.result.current.connect());

    post(tab, { action: "register", token: TOKEN, state: stateOf(open) });
    await flush();
    expect(registerMutate).toHaveBeenCalledTimes(1);
    expect(registerMutate.mock.calls[0][0]).toEqual({ hub_url: HUB, token: TOKEN });
    expect(screen.getByText("This platform is registered with the XTM Hub")).toBeTruthy();
    expect(hook.result.current.waiting).toBe(false);
  });

  it("ignores a message with another state, another origin, another source or a bad token", async () => {
    const { tab, open, hook } = setup();
    act(() => hook.result.current.connect());
    const state = stateOf(open);

    post(tab, { action: "register", token: TOKEN, state: "another-state" });
    post(tab, { action: "register", token: TOKEN, state }, "https://evil.example.com");
    post(newTab(), { action: "register", token: TOKEN, state });
    post(tab, { action: "register", token: "not-a-token", state });
    await flush();

    expect(registerMutate).not.toHaveBeenCalled();
    expect(hook.result.current.waiting).toBe(true);
  });

  it("tells a blocked Hub tab and does not wait", async () => {
    const { hook } = setup(null);

    act(() => hook.result.current.connect());
    await flush();
    failedToast("The browser blocked the XTM Hub window. Allow pop-ups for this site and try again.");
    expect(hook.result.current.waiting).toBe(false);
    expect(registerMutate).not.toHaveBeenCalled();
  });

  it("tells an answer that is not a register one and never sends a token for it", async () => {
    const { tab, open, hook } = setup();
    act(() => hook.result.current.connect());

    post(tab, { action: "unregister", state: stateOf(open) });
    await flush();
    failedToast("The XTM Hub did not answer with a registration. Try again.");
    expect(registerMutate).not.toHaveBeenCalled();
    expect(hook.result.current.waiting).toBe(false);
  });

  it("is silent when the user cancels on the Hub", async () => {
    const { tab, open, hook } = setup();
    act(() => hook.result.current.connect());

    post(tab, { action: "cancel", state: stateOf(open) });
    await flush();
    expect(screen.queryByText("XTM Hub registration failed")).toBeNull();
    expect(registerMutate).not.toHaveBeenCalled();
    expect(hook.result.current.waiting).toBe(false);
  });

  it("is silent when cancelled from the card, and closes the Hub tab so a late confirmation there cannot register", async () => {
    const { tab, hook } = setup();
    act(() => hook.result.current.connect());

    act(() => hook.result.current.cancel());
    expect(hook.result.current.waiting).toBe(false);
    await flush();
    expect(screen.queryByText("XTM Hub registration failed")).toBeNull();
    expect(registerMutate).not.toHaveBeenCalled();
    expect(tab?.close).toHaveBeenCalledTimes(1);
  });

  it("tells a tab seen closed on two polls in a row, in words that do not blame the user", async () => {
    vi.useFakeTimers();
    const { tab, hook } = setup();
    act(() => hook.result.current.connect());

    tab!.closed = true;
    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    expect(hook.result.current.waiting).toBe(true);
    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    failedToast("The XTM Hub window closed or stopped answering. Try again.");
    expect(hook.result.current.waiting).toBe(false);
  });

  it("tells a Hub that did not answer within ten minutes", async () => {
    vi.useFakeTimers();
    const { hook } = setup();
    act(() => hook.result.current.connect());

    await act(async () => {
      vi.advanceTimersByTime(10 * 60 * 1000);
    });
    failedToast("The XTM Hub did not answer in time. Try again.");
    expect(hook.result.current.waiting).toBe(false);
  });

  it("tells the error of a register the backend refused", async () => {
    registerMutate.mockImplementation((_variables, options) => options.onError(new Error("The Hub refused this token")));
    const { tab, open, hook } = setup();
    act(() => hook.result.current.connect());

    post(tab, { action: "register", token: TOKEN, state: stateOf(open) });
    await flush();
    failedToast("The Hub refused this token");
    expect(screen.queryByText("This platform is registered with the XTM Hub")).toBeNull();
  });

  it("aborts on unmount: no listener left, no token sent for a late answer", async () => {
    const { tab, open, hook } = setup();
    act(() => hook.result.current.connect());
    const state = stateOf(open);
    const remove = vi.spyOn(window, "removeEventListener");

    hook.unmount();
    expect(remove.mock.calls.filter(([type]) => type === "message")).toHaveLength(1);
    expect(tab?.close).toHaveBeenCalledTimes(1);
    post(tab, { action: "register", token: TOKEN, state });
    await flush();
    expect(registerMutate).not.toHaveBeenCalled();
  });

  it("aborts the running handshake when connect is called again, and the old one never clobbers the new one", async () => {
    const first = newTab();
    const second = newTab();
    const open = vi.spyOn(window, "open").mockReturnValueOnce(first as unknown as Window).mockReturnValueOnce(second as unknown as Window);
    const hook = renderHook(() => useXtmHubConnect({ registration, hubUrl: HUB }), { wrapper });
    const listen = vi.spyOn(window, "addEventListener");
    const remove = vi.spyOn(window, "removeEventListener");

    act(() => hook.result.current.connect());
    act(() => hook.result.current.connect());
    await flush();
    // The first listener went when the second began; only the second remains.
    expect(listen.mock.calls.filter(([type]) => type === "message")).toHaveLength(2);
    expect(remove.mock.calls.filter(([type]) => type === "message")).toHaveLength(1);
    expect(hook.result.current.waiting).toBe(true);
    expect(screen.queryByText("XTM Hub registration failed")).toBeNull();
    // A restart is not a give-up: the named tab stays open for the next open to reuse.
    expect(first.close).not.toHaveBeenCalled();

    post(first, { action: "register", token: TOKEN, state: stateOf(open, 0) });
    expect(registerMutate).not.toHaveBeenCalled();
    post(second, { action: "register", token: TOKEN, state: stateOf(open, 1) });
    await flush();
    expect(registerMutate).toHaveBeenCalledTimes(1);
    expect(hook.result.current.waiting).toBe(false);
  });

  it("opens nothing without a registration or a valid Hub", () => {
    const open = vi.spyOn(window, "open");
    const noHub = renderHook(() => useXtmHubConnect({ registration, hubUrl: null }), { wrapper });
    const noRegistration = renderHook(() => useXtmHubConnect({ registration: undefined, hubUrl: HUB }), { wrapper });

    act(() => noHub.result.current.connect());
    act(() => noRegistration.result.current.connect());
    expect(open).not.toHaveBeenCalled();
    expect(noHub.result.current.waiting).toBe(false);
  });
});
