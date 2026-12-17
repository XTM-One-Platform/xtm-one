// The on-load check and Connect of the XTM Hub card under React.StrictMode,
// with the real TanStack Query client (only the network layer is mocked): the
// development build mounts, unmounts and remounts every component, and the
// check must neither hang the card on "Checking..." nor be sent twice, and the
// Hub tab handshakes Connect and Disconnect (#3602) start must survive the
// remount and turn the card Connected, or Not connected, with no reload.

import { StrictMode, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClientProvider } from "@tanstack/react-query";
import { IntlProvider } from "react-intl";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { ToastProvider } from "@/components/ui/toast";
import { testQueryClient } from "@/testing/providers";
import type { XtmHubRegistration } from "@/types";
import { XtmHubExperienceCard } from "./XtmHubExperienceCard";

const HUB = "https://hub.example.com";
const registration: XtmHubRegistration = {
  status: "unregistered",
  hub_url: null,
  default_hub_url: HUB,
  registered_at: null,
  last_check_at: null,
  last_check_result: null,
  connected: false,
  not_connected_reason: null,
  connected_by_name: null,
  hub_organization_name: null,
  register_params: { platform_id: "platform-1", platform_version: "1.0.0", platform_identifier: "xtmone" },
};
const connected: XtmHubRegistration = {
  ...registration,
  status: "registered",
  hub_url: HUB,
  registered_at: "2026-10-01T09:30:00Z",
  last_check_at: "2026-11-02T14:05:00Z",
  last_check_result: "active",
  connected: true,
  connected_by_name: "Ada Lovelace",
  hub_organization_name: "Acme Security",
};

const net = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  delete: vi.fn(),
}));
vi.mock("@/lib/api", () => ({ api: net }));
vi.mock("@/hooks/useXtmHubBrowserReachable", () => ({ useXtmHubBrowserReachable: () => "reachable" }));
vi.mock("@/hooks/usePlatformConfig", () => ({
  useEdition: () => "community",
  usePlatformName: (fallback: string) => fallback,
  useXTMLicense: () => null,
}));

const messages = {};
const ignore = () => {};
function Providers({ client, children }: { client: ReturnType<typeof testQueryClient>; children: ReactNode }) {
  return (
    <QueryClientProvider client={client}>
      <IntlProvider locale="en" messages={messages} onError={ignore}>
        <ToastProvider>{children}</ToastProvider>
      </IntlProvider>
    </QueryClientProvider>
  );
}

function answer(stored: XtmHubRegistration, checked: XtmHubRegistration) {
  net.get.mockImplementation(async (path: string) =>
    path.endsWith("/status") ? { hub_reachable: true } : stored,
  );
  net.post.mockImplementation(async () => checked);
}
const checks = () => net.post.mock.calls.filter(([path]) => path === "/xtm-hub/registration/check");

const checking = () => screen.queryByText("Checking the XTM Hub connection...");
const leavesChecking = () => waitFor(() => expect(checking()).toBeNull(), { timeout: 2000 });

function mount(client = testQueryClient()) {
  return render(
    <StrictMode>
      <Providers client={client}>
        <XtmHubExperienceCard />
      </Providers>
    </StrictMode>,
  );
}

beforeEach(() => {
  net.get.mockReset();
  net.post.mockReset();
  net.delete.mockReset();
});
afterEach(() => cleanup());

describe("XtmHubExperienceCard on-load check under StrictMode", () => {
  it("leaves 'Checking...' for the state the check answered, and sends the check once", async () => {
    answer(connected, connected);
    mount();

    await leavesChecking();
    expect(screen.getByText("Disconnect from XTM Hub")).toBeTruthy();
    expect(screen.getByText("Connected")).toBeTruthy();
    expect(checks()).toHaveLength(1);
  });

  it("checks once even when nothing is registered, and shows Not connected", async () => {
    answer(registration, registration);
    mount();

    await leavesChecking();
    expect(screen.getByText("Connect to XTM Hub")).toBeTruthy();
    expect(screen.getByText("Not connected")).toBeTruthy();
    expect(checks()).toHaveLength(1);
  });

  it("leaves 'Checking...' when the check fails, tells the user and reads the status anew", async () => {
    answer(connected, connected);
    net.post.mockRejectedValue(new Error("The XTM Hub is down"));
    mount();

    await leavesChecking();
    expect(screen.getByText("Disconnect from XTM Hub")).toBeTruthy();
    expect(await screen.findByText("The XTM Hub is down")).toBeTruthy();
    expect(checks()).toHaveLength(1);
    const statusReads = net.get.mock.calls.filter(([path]) => String(path).endsWith("/status")).length;
    expect(statusReads).toBeGreaterThanOrEqual(2);
  });

  it("asks again on a new visit of the page, never on a re-render", async () => {
    answer(connected, connected);
    const client = testQueryClient();
    const first = mount(client);
    await leavesChecking();
    first.rerender(
      <StrictMode>
        <Providers client={client}>
          <XtmHubExperienceCard />
        </Providers>
      </StrictMode>,
    );
    expect(checks()).toHaveLength(1);

    first.unmount();
    mount(client);
    await leavesChecking();
    expect(checks()).toHaveLength(2);
  });
});

describe("XtmHubExperienceCard Connect under StrictMode", () => {
  it("turns Connected, with no reload, on the Hub's answer, and registers once", async () => {
    answer(registration, registration);
    net.post.mockImplementation(async (path: string) =>
      path === "/xtm-hub/registration" ? connected : registration,
    );
    const tab = { closed: false, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    mount();
    await leavesChecking();

    fireEvent.click(screen.getByText("Connect to XTM Hub"));
    expect(open).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Waiting for the XTM Hub window...")).toBeTruthy();
    const state = new URL(String(open.mock.calls[0][0])).searchParams.get("state");
    const token = "11111111-1111-4111-8111-111111111111";
    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          data: { action: "register", token, state },
          origin: HUB,
          source: tab as unknown as MessageEventSource,
        }),
      );
    });

    expect(await screen.findByText("Disconnect from XTM Hub")).toBeTruthy();
    expect(screen.getByText("Connected")).toBeTruthy();
    expect(screen.queryByText("Waiting for the XTM Hub window...")).toBeNull();
    const registrations = net.post.mock.calls.filter(([path]) => path === "/xtm-hub/registration");
    expect(registrations).toHaveLength(1);
    expect(registrations[0][1]).toEqual({ hub_url: HUB, token });
    open.mockRestore();
  });
});

describe("XtmHubExperienceCard Disconnect under StrictMode", () => {
  const unregister = (tab: unknown, state: string | null) =>
    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          data: { action: "unregister", state },
          origin: HUB,
          source: tab as MessageEventSource,
        }),
      );
    });

  it("opens exactly one tab after the card was mounted, unmounted and mounted again, and turns Not connected, with no reload, on the Hub's answer", async () => {
    answer(connected, connected);
    net.delete.mockResolvedValue(registration);
    const tab = { closed: false, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    const client = testQueryClient();
    mount(client).unmount();
    mount(client);
    await leavesChecking();

    fireEvent.click(screen.getByText("Disconnect from XTM Hub"));
    expect(open).not.toHaveBeenCalled();
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Disconnect" }));
    expect(open).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Waiting for the XTM Hub window...")).toBeTruthy();
    const state = new URL(String(open.mock.calls[0][0])).searchParams.get("state");
    unregister(tab, state);

    expect(await screen.findByText("Connect to XTM Hub")).toBeTruthy();
    expect(screen.getByText("Not connected")).toBeTruthy();
    expect(screen.queryByText("Disconnect from XTM Hub")).toBeNull();
    expect(screen.queryByText("Waiting for the XTM Hub window...")).toBeNull();
    expect(net.delete).toHaveBeenCalledTimes(1);
    expect(net.delete.mock.calls[0][0]).toBe("/xtm-hub/registration");
    expect(open).toHaveBeenCalledTimes(1);
    open.mockRestore();
  });

  it("never deletes for a message of another state, and lets Disconnect be tried again after the Hub's cancel", async () => {
    answer(connected, connected);
    const tab = { closed: false, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    mount();
    await leavesChecking();

    fireEvent.click(screen.getByText("Disconnect from XTM Hub"));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Disconnect" }));
    unregister(tab, "another-state");
    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          data: { action: "cancel", state: new URL(String(open.mock.calls[0][0])).searchParams.get("state") },
          origin: HUB,
          source: tab as unknown as MessageEventSource,
        }),
      );
    });

    expect(await screen.findByText("XTM Hub disconnection cancelled. This platform is still connected.")).toBeTruthy();
    expect(net.delete).not.toHaveBeenCalled();
    expect(screen.getByText("Connected")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Disconnect from XTM Hub" })).toBeEnabled();
    open.mockRestore();
  });
});
