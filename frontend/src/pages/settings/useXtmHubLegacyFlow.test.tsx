// The legacy Hub window flow, on its own: one listener for the popup's answer
// kept across renders, a blocked window reported, and a message that is not
// the Hub's answer to this request never acted on.

import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClientProvider } from "@tanstack/react-query";
import { IntlProvider } from "react-intl";
import { act, renderHook, screen } from "@testing-library/react";

import { ToastProvider } from "@/components/ui/toast";
import { testQueryClient } from "@/testing/providers";
import type { XtmHubRegistration } from "@/types";
import { useXtmHubLegacyFlow } from "./useXtmHubLegacyFlow";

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
const forgetMutate = vi.fn();
vi.mock("@/hooks/api/useXtmHubApi", () => ({
  useRegisterXtmHub: () => ({ mutate: registerMutate, isPending: false }),
  useForgetXtmHubRegistration: () => ({ mutate: forgetMutate, isPending: false }),
}));
vi.mock("@/hooks/usePlatformConfig", () => ({
  useEdition: () => "community",
  usePlatformName: (fallback: string) => fallback,
}));

// The providers with props that keep their identity across renders, so only
// the hook's own dependencies can change between them.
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

function setup() {
  const popup = { closed: false, close: vi.fn() } as unknown as Window;
  const open = vi.spyOn(window, "open").mockReturnValue(popup);
  const hook = renderHook(() => useXtmHubLegacyFlow({ registration, hubUrl: HUB }), { wrapper });
  return { popup, open, hook };
}
const stateOf = (open: ReturnType<typeof setup>["open"]) =>
  new URL(String(open.mock.calls[0][0])).searchParams.get("state") ?? "";
const post = (popup: Window, data: unknown, origin = HUB) =>
  act(() => {
    window.dispatchEvent(new MessageEvent("message", { data, origin, source: popup as unknown as MessageEventSource }));
  });

afterEach(() => {
  vi.restoreAllMocks();
  registerMutate.mockReset();
  forgetMutate.mockReset();
});

describe("useXtmHubLegacyFlow", () => {
  it("listens once for the Hub window's answer, however often it renders while the window is open", () => {
    const { hook } = setup();
    const listen = vi.spyOn(window, "addEventListener");

    act(() => hook.result.current.openHubPage("register"));
    expect(hook.result.current.waiting).not.toBeNull();
    for (let i = 0; i < 3; i += 1) hook.rerender();

    expect(listen.mock.calls.filter(([type]) => type === "message")).toHaveLength(1);
    expect(window.open).toHaveBeenCalledTimes(1);
  });

  it("stores the token of the Hub's answer and ends the wait", () => {
    const { popup, open, hook } = setup();
    act(() => hook.result.current.openHubPage("register"));

    post(popup, { action: "register", token: TOKEN, state: stateOf(open) });
    expect(registerMutate.mock.calls[0][0]).toEqual({ hub_url: HUB, token: TOKEN });
    expect(hook.result.current.waiting).toBeNull();
  });

  it("reports a blocked Hub window and does not wait", () => {
    vi.spyOn(window, "open").mockReturnValue(null);
    const hook = renderHook(() => useXtmHubLegacyFlow({ registration, hubUrl: HUB }), { wrapper });

    act(() => hook.result.current.openHubPage("register"));
    expect(screen.getByText("XTM Hub registration failed")).toBeTruthy();
    expect(hook.result.current.waiting).toBeNull();
  });

  it("ignores a message with another state, another origin or a bad token", () => {
    const { popup, open, hook } = setup();
    act(() => hook.result.current.openHubPage("register"));
    const state = stateOf(open);

    post(popup, { action: "register", token: TOKEN, state: "another-state" });
    post(popup, { action: "register", token: TOKEN, state }, "https://evil.example.com");
    post(popup, { action: "register", token: "not-a-token", state });

    expect(registerMutate).not.toHaveBeenCalled();
    expect(hook.result.current.waiting).not.toBeNull();
  });

  it("opens nothing without a registration or a valid Hub", () => {
    const open = vi.spyOn(window, "open");
    const noHub = renderHook(() => useXtmHubLegacyFlow({ registration, hubUrl: null }), { wrapper });
    const noRegistration = renderHook(() => useXtmHubLegacyFlow({ registration: undefined, hubUrl: HUB }), { wrapper });

    act(() => noHub.result.current.openHubPage("register"));
    act(() => noRegistration.result.current.openHubPage("unregister"));
    expect(open).not.toHaveBeenCalled();
  });
});
