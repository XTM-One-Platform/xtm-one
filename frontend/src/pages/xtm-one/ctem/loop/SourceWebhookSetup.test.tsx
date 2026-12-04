// SPDX-License-Identifier: Apache-2.0
// #2854, UX round 1 B1: the unsigned-impact refusal disables "Create the webhook on GitHub", so keyboard focus moves
// to "Sign and create the webhook" instead of falling to the page body; Cancel brings it back to "Create".

import { describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen } from "@testing-library/react";

import type { CtemSignalPathSource, CtemSourceIntegration } from "@/hooks/api/useCtemSignalsApi";
import { renderWithProviders } from "@/testing/providers";

const refusal = Object.assign(new Error("refused"), {
  status: 409,
  detail: { code: "webhook_secret_breaks_unsigned", managed_webhooks: 0, assignment_triggers: 12 },
});
const createMutate = vi.fn((_vars: unknown, opts: { onError: (e: unknown) => void }) => opts.onError(refusal));
const idle = { mutate: vi.fn(), isPending: false };

vi.mock("@/hooks/api/useIntegrationApi", () => ({
  useCreateGitHubWebhook: () => ({ mutate: createMutate, isPending: false }),
  useGenerateGitHubWebhookSecret: () => idle,
  useGitHubWebhooks: () => ({ data: { webhooks: [] } }),
  usePingGitHubWebhook: () => idle,
  useDeleteGitHubWebhook: () => idle,
  useIntegrationElements: () => ({ data: { elements: [] } }),
}));
vi.mock("@/hooks/api/useAuthApi", () => ({ useAuthConfig: () => ({ data: undefined }) }));

const { SourceWebhookSetup } = await import("./SourceWebhookSetup");

const source = { provider: "github" } as unknown as CtemSignalPathSource;
const integration = {
  id: "int-1",
  name: "Corporate GitHub",
  status: "connected",
  used: true,
  webhook_secret_set: false,
  last_delivery_at: null,
} as unknown as CtemSourceIntegration;

describe("SourceWebhookSetup unsigned-impact focus", () => {
  it("moves focus to the confirmation after the refusal and back to Create on Cancel", async () => {
    renderWithProviders(<SourceWebhookSetup source={source} integration={integration} isAdmin />);
    fireEvent.change(screen.getByTestId("ctem-path-source-webhook-target"), { target: { value: "acme" } });
    const create = screen.getByTestId("ctem-path-source-webhook-create");
    create.focus();
    await act(async () => {
      fireEvent.click(create);
    });

    expect(screen.getByTestId("ctem-path-source-webhook-unsigned-impact")).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByTestId("ctem-path-source-webhook-confirm-sign"));

    await act(async () => {
      fireEvent.click(screen.getByTestId("ctem-path-source-webhook-cancel-sign"));
    });

    expect(screen.queryByTestId("ctem-path-source-webhook-unsigned-impact")).toBeNull();
    expect(document.activeElement).toBe(screen.getByTestId("ctem-path-source-webhook-create"));
  });
});
