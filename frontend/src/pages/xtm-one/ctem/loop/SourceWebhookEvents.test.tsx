// SPDX-License-Identifier: Apache-2.0
// #6860: what an integration does not send or could not read for one source is said under its row, with the one fix.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen } from "@testing-library/react";

import type { CtemSignalPathSource, CtemSourceIntegration } from "@/hooks/api/useCtemSignalsApi";
import { renderWithProviders } from "@/testing/providers";

const state = vi.hoisted(() => ({ updated: [] as unknown[], error: null as Error | null }));

vi.mock("@/hooks/api/useIntegrationApi", () => ({
  useCompleteGitHubWebhookEvents: () => ({
    isPending: false,
    mutate: (body: unknown, opts: { onSuccess: () => void; onError: (e: Error) => void }) => {
      state.updated.push(body);
      if (state.error) opts.onError(state.error);
      else opts.onSuccess();
    },
  }),
}));

const { SourceWebhookEvents } = await import("./SourceWebhookEvents");

const source = { provider: "github", kind: "listener", webhook_events: ["secret_scanning_alert"] } as unknown as CtemSignalPathSource;
const integration = (over: Partial<CtemSourceIntegration>): CtemSourceIntegration => ({
  id: "int-1",
  name: "Corporate GitHub",
  status: "connected",
  used: true,
  webhook_secret_set: true,
  last_delivery_at: "2026-12-27T09:00:00Z",
  managed_webhooks: 1,
  ...over,
});
const INCOMPLETE = { incomplete_webhooks: [{ hook_id: 9, target: "acme", missing: ["secret_scanning_alert"] }] };

describe("SourceWebhookEvents (#6860)", () => {
  beforeEach(() => {
    state.updated.length = 0;
    state.error = null;
  });

  it("names the missing event and updates that webhook on a click", async () => {
    renderWithProviders(<SourceWebhookEvents source={source} integration={integration(INCOMPLETE)} isAdmin />);
    expect(screen.getByTestId("ctem-path-source-webhook-incomplete").textContent).toContain("The webhook on acme does not send secret_scanning_alert");
    expect(state.updated).toEqual([]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Update the webhook on acme" }));
    });
    expect(state.updated).toEqual([{ integrationId: "int-1", hookId: 9 }]);
    expect(screen.getByRole("status").textContent).toBe("Webhook updated on acme.");
  });

  it("says why an update was refused", async () => {
    state.error = new Error("GitHub rejected the integration's credential");
    renderWithProviders(<SourceWebhookEvents source={source} integration={integration(INCOMPLETE)} isAdmin />);
    await act(async () => {
      fireEvent.click(screen.getByTestId("ctem-path-source-webhook-update"));
    });
    expect(screen.getByRole("alert").textContent).toBe("GitHub rejected the integration's credential");
  });

  it("offers no update to a reader", () => {
    renderWithProviders(<SourceWebhookEvents source={source} integration={integration(INCOMPLETE)} isAdmin={false} />);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByTestId("ctem-path-source-webhook-incomplete").textContent).toContain("An administrator can update it.");
  });

  it("names the event to check on a webhook made by hand", () => {
    renderWithProviders(<SourceWebhookEvents source={source} integration={integration({ managed_webhooks: 0 })} isAdmin />);
    expect(screen.getByTestId("ctem-path-source-webhook-by-hand-events").textContent).toContain("check that secret_scanning_alert is ticked");
  });

  it("gives a reader no step to take on a webhook made by hand", () => {
    renderWithProviders(<SourceWebhookEvents source={source} integration={integration({ managed_webhooks: 0 })} isAdmin={false} />);
    expect(screen.queryByTestId("ctem-path-source-webhook-events")).toBeNull();
  });

  it("says why the open alerts were not read", () => {
    renderWithProviders(<SourceWebhookEvents source={source} integration={integration({ read_gaps: [{ reason: "permission", count: 4, names: ["acme/a", "acme/b", "acme/c"], permission: "Secret scanning alerts: read" }] })} isAdmin />);
    expect(screen.getByTestId("ctem-path-source-read-gap").textContent).toBe(
      "Open alerts were not read on 4 repositories (acme/a, acme/b, acme/c, ...): the integration needs the permission Secret scanning alerts: read.",
    );
  });

  it.each(["permission", "not_visible", "rate_limited", "cut", "failed"])("draws 1,234 repositories compact, the exact count on keyboard focus (%s)", async (reason) => {
    renderWithProviders(<SourceWebhookEvents source={source} integration={integration({ read_gaps: [{ reason, count: 1_234, names: ["acme/a"] }] })} isAdmin={false} />);
    const line = screen.getByTestId("ctem-path-source-read-gap-count");
    expect(line.textContent).toContain("read on 1.2K repositories (acme/a, ...)");
    expect(line.tabIndex).toBe(0);
    await act(async () => {
      line.focus();
    });
    expect((await screen.findByRole("tooltip")).textContent).toContain("1,234 repositories");
  });

  it("adds no focus stop under 1,000, where the count is already exact", () => {
    renderWithProviders(<SourceWebhookEvents source={source} integration={integration({ read_gaps: [{ reason: "failed", count: 999, names: ["acme/a"] }] })} isAdmin={false} />);
    expect(screen.getByTestId("ctem-path-source-read-gap").textContent).toContain("read on 999 repositories");
    expect(screen.queryByTestId("ctem-path-source-read-gap-count")).toBeNull();
  });

  it("draws nothing when the webhook sends the event and everything was read", () => {
    renderWithProviders(<SourceWebhookEvents source={source} integration={integration({ incomplete_webhooks: [], read_gaps: [] })} isAdmin />);
    expect(screen.queryByTestId("ctem-path-source-webhook-events")).toBeNull();
  });
});
