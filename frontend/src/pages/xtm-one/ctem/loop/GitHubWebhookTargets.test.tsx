// SPDX-License-Identifier: Apache-2.0
// #2962: one GitHub integration feeds the CTEM listeners from several organizations and repositories; each webhook
// stays listed with its last delivery, a new one is added at any time, and one is removed after a confirmation.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, within } from "@testing-library/react";

import type { CtemSourceIntegration } from "@/hooks/api/useCtemSignalsApi";
import { renderWithProviders } from "@/testing/providers";
import type { ManagedWebhook } from "@/types";

const state = vi.hoisted(() => ({
  hooks: [] as ManagedWebhook[],
  created: [] as unknown[],
  deleted: [] as unknown[],
  pinged: [] as unknown[],
  queried: [] as unknown[],
}));

vi.mock("@/hooks/api/useIntegrationApi", () => ({
  useSendGitHubWebhookSecret: () => ({ mutateAsync: () => Promise.resolve({}) }),
  useGitHubWebhooks: (...args: unknown[]) => {
    state.queried.push(args);
    return { data: { webhooks: state.hooks } };
  },
  useCreateGitHubWebhook: () => ({
    isPending: false,
    mutate: (body: unknown, opts?: { onSuccess?: () => void }) => {
      state.created.push(body);
      opts?.onSuccess?.();
    },
  }),
  useCompleteGitHubWebhookEvents: () => ({ isPending: false, mutate: () => undefined }),
  useDeleteGitHubWebhook: () => ({
    isPending: false,
    mutate: (body: { hookId: number }, opts?: { onSuccess?: () => void }) => {
      state.deleted.push(body);
      state.hooks = state.hooks.filter((h) => h.hook_id !== body.hookId);
      opts?.onSuccess?.();
    },
  }),
  usePingGitHubWebhook: () => ({ isPending: false, mutate: (body: unknown) => state.pinged.push(body) }),
  useIntegrationElements: (id: string) => ({
    data: { elements: id ? [{ id: "acme", name: "acme", group: "Organization", metadata: {} }, { id: "acme-labs", name: "acme-labs", group: "Organization", metadata: {} }] : [] },
  }),
}));

const { GitHubWebhookTargets } = await import("./GitHubWebhookTargets");
const { githubHookHref } = await import("@/components/integrations/ManagedWebhookRow");

/** The events the API lists for the provider's sources (#6860). */
const EVENTS = ["code_scanning_alert", "dependabot_alert", "repository_advisory", "secret_scanning_alert"];

const integration = {
  id: "int-1",
  name: "Corporate GitHub",
  status: "connected",
  used: true,
  webhook_secret_set: true,
  last_delivery_at: "2026-11-29T06:00:00Z",
} as unknown as CtemSourceIntegration;

const hook = (hook_id: number, repo: string, org: boolean, over: Partial<ManagedWebhook> = {}): ManagedWebhook => ({
  hook_id,
  repo,
  org,
  events: ["dependabot_alert", "code_scanning_alert"],
  target: "integration",
  assignment_id: null,
  webhook_url: "https://one.example/api/hooks/integrations/int-1",
  created_at: "2026-11-29T05:00:00Z",
  github_state: "ok",
  last_delivery_at: null,
  last_delivery_code: null,
  ...over,
});

describe("GitHubWebhookTargets (#2962)", () => {
  beforeEach(() => {
    state.hooks = [];
    state.created.length = 0;
    state.deleted.length = 0;
    state.pinged.length = 0;
    state.queried.length = 0;
  });

  it("lists every organization and repository webhook with its last delivery, an assignment's own webhook left out", () => {
    state.hooks = [
      hook(1, "acme", true, { last_delivery_at: "2026-11-29T06:00:00Z", last_delivery_code: 202 }),
      hook(2, "acme-labs/app", false, { last_delivery_at: "2026-11-29T06:10:00Z", last_delivery_code: 500 }),
      hook(3, "gone", true, { github_state: "missing" }),
      hook(4, "acme/ci", false, { target: "assignment", assignment_id: "a-1" }),
    ];
    renderWithProviders(<GitHubWebhookTargets integration={integration} events={EVENTS} firstSetupOpen={false} />);

    // The list reads each webhook's status on GitHub.
    expect(state.queried[0]).toEqual(["int-1", true, true]);
    const rows = screen.getAllByTestId("managed-webhook-row");
    expect(rows.map((r) => within(r).getByTestId("managed-webhook-name").textContent)).toEqual(["acme", "acme-labs/app", "gone"]);
    expect(within(rows[0]).getByTestId("managed-webhook-meta").textContent).toContain("Last delivery:");
    expect(within(rows[1]).getByTestId("managed-webhook-meta").textContent).toContain("HTTP 500");
    expect(within(rows[2]).getByTestId("managed-webhook-meta").textContent).toBe("Not found on GitHub");
    expect(within(rows[0]).getByTestId("managed-webhook-open").getAttribute("href")).toBe(
      "https://github.com/organizations/acme/settings/hooks/1",
    );
    expect(githubHookHref({ repo: "acme-labs/app", org: false, hook_id: 2 })).toBe("https://github.com/acme-labs/app/settings/hooks/2");
    // A test delivery goes to the one webhook.
    fireEvent.click(within(rows[1]).getByTestId("managed-webhook-ping"));
    expect(state.pinged).toEqual([{ integrationId: "int-1", hookId: 2 }]);
    // Icon actions: each carries its accessible name; Remove names the webhook it removes (UX round 1 B3 on #2988).
    expect(within(rows[1]).getByTestId("managed-webhook-ping").getAttribute("aria-label")).toBe("Send a test delivery");
    expect(within(rows[1]).getByTestId("managed-webhook-open").getAttribute("aria-label")).toBe("Open on GitHub");
    expect(within(rows[1]).getByTestId("managed-webhook-remove").getAttribute("aria-label")).toBe("Remove acme-labs/app");
    // The name is a focusable tooltip trigger, so a cut name stays readable whole (UX round 1 B1).
    expect(within(rows[1]).getByTestId("managed-webhook-name").getAttribute("tabindex")).toBe("0");
  });

  it("adds a second organization after the first delivered, the reachable organizations suggested", async () => {
    state.hooks = [hook(1, "acme", true, { last_delivery_at: "2026-11-29T06:00:00Z", last_delivery_code: 202 })];
    renderWithProviders(<GitHubWebhookTargets integration={integration} events={EVENTS} firstSetupOpen={false} />);

    fireEvent.click(screen.getByTestId("ctem-path-source-webhook-add"));
    const suggestions = screen.getByTestId("ctem-path-source-webhook-org-suggestions");
    expect(Array.from(suggestions.querySelectorAll("option")).map((o) => o.getAttribute("value"))).toEqual(["acme", "acme-labs"]);
    fireEvent.change(screen.getByTestId("ctem-path-source-webhook-target"), { target: { value: "acme-labs" } });
    await act(async () => {
      fireEvent.click(screen.getByTestId("ctem-path-source-webhook-create"));
    });

    expect(state.created).toEqual([
      { integrationId: "int-1", repo: "acme-labs", org: true, events: EVENTS, ensure_secret: true },
    ]);
    // The form closes and Add stays available for the next one.
    expect(screen.getByTestId("ctem-path-source-webhook-add")).toBeTruthy();
    expect(screen.getByTestId("ctem-path-source-webhook-targets-message").textContent).toContain("acme-labs");
  });

  it("removes one webhook after a confirmation and leaves the others", async () => {
    state.hooks = [hook(1, "acme", true), hook(2, "acme-labs", true)];
    const view = renderWithProviders(<GitHubWebhookTargets integration={integration} events={EVENTS} firstSetupOpen={false} />);

    fireEvent.click(within(screen.getAllByTestId("managed-webhook-row")[0]).getByTestId("managed-webhook-remove"));
    // Nothing is deleted before the confirmation.
    expect(state.deleted).toEqual([]);
    expect(screen.getByRole("dialog").textContent).toContain("Remove the webhook on acme?");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Remove the webhook" }));
    });

    expect(state.deleted).toEqual([{ integrationId: "int-1", hookId: 1 }]);
    view.rerender(<GitHubWebhookTargets integration={integration} events={EVENTS} firstSetupOpen={false} />);
    expect(screen.getAllByTestId("managed-webhook-row").map((r) => r.getAttribute("data-hook"))).toEqual(["2"]);
  });

  it("draws nothing while the first setup offers the form and no webhook exists yet", () => {
    renderWithProviders(<GitHubWebhookTargets integration={integration} events={EVENTS} firstSetupOpen />);
    expect(screen.queryByTestId("ctem-path-source-webhook-targets")).toBeNull();
  });
});
