// SPDX-License-Identifier: Apache-2.0

import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithProviders } from "@/testing/providers";
import type { ManagedWebhook } from "@/types";
import { ManagedWebhookSecretNotice } from "./ManagedWebhookSecretNotice";

const send = vi.fn();
vi.mock("@/hooks/api/useIntegrationApi", () => ({ useSendGitHubWebhookSecret: () => ({ mutateAsync: send }) }));

const hook = (over: Partial<ManagedWebhook>): ManagedWebhook => ({
  hook_id: 1,
  repo: "acme",
  org: true,
  events: ["dependabot_alert"],
  target: "integration",
  assignment_id: null,
  webhook_url: "u",
  created_at: "2026-12-01T00:00:00Z",
  ...over,
});
const refused = hook({ secret_state: "failed", secret_error: "forbidden", secret_detail: "Must have admin rights" });
const sent = hook({ hook_id: 2, repo: "acme-labs/app", org: false, secret_state: "sent", secret_at: "2026-12-31T10:00:00Z" });

describe("ManagedWebhookSecretNotice (#7523)", () => {
  beforeEach(() => {
    send.mockReset();
  });

  it("says nothing while every webhook has the secret", () => {
    renderWithProviders(<ManagedWebhookSecretNotice integrationId="i-1" hooks={[sent, hook({ hook_id: 3 })]} />);
    expect(screen.queryByTestId("managed-webhook-secret-notice")).toBeNull();
  });

  it("names the webhook GitHub refused, why and what to do, and sends it again without asking for the secret", async () => {
    send.mockResolvedValue({ ...refused, secret_state: "sent" });
    renderWithProviders(<ManagedWebhookSecretNotice integrationId="i-1" hooks={[refused, sent]} />);

    const notice = screen.getByTestId("managed-webhook-secret-notice");
    expect(notice.textContent).toContain("Connect an account that administers acme");
    expect(notice.textContent).toContain("GitHub said: Must have admin rights");
    expect(notice.textContent).not.toContain("acme-labs/app");
    expect(screen.queryByRole("textbox")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Send the secret to acme" }));
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("1 webhook updated out of 1."));
    expect(send).toHaveBeenCalledExactlyOnceWith({ integrationId: "i-1", hookId: 1 });
    expect(document.activeElement).toBe(screen.getByRole("status"));
  });

  it("sends to all of them at once, one failure never hiding the others", async () => {
    const pending = hook({ hook_id: 4, repo: "acme-two", secret_state: "pending" });
    send.mockImplementation(({ hookId }: { hookId: number }) => Promise.resolve({ secret_state: hookId === 4 ? "sent" : "failed" }));
    renderWithProviders(<ManagedWebhookSecretNotice integrationId="i-1" hooks={[refused, pending]} />);
    expect(screen.getByText(/GitHub was not sent the secret yet/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Send to all" }));
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("1 webhook updated out of 2."));
    expect(send).toHaveBeenCalledTimes(2);
  });

  it("says why when the platform refuses the request itself", async () => {
    send.mockRejectedValue(new Error("This integration has no webhook secret: set one first."));
    renderWithProviders(<ManagedWebhookSecretNotice integrationId="i-1" hooks={[refused]} />);
    fireEvent.click(screen.getByTestId("managed-webhook-secret-send"));
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("This integration has no webhook secret: set one first."));
  });
});
