// Settings > Integrations > OAuth Defaults: one field of a stored default is
// edited alone. A field left empty is never sent, so it keeps its stored value;
// a stored extra field is removed only by its Remove button.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, within } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { OAuthDefault, ProviderCatalogItem } from "@/types";
import { OAuthDefaultsSection } from "./OAuthDefaultsSection";

const provider = (key: string, name: string, extra: Record<string, unknown> = {}) =>
  ({ provider: key, name, auth_type: "oauth", description: name, logo: null, extra_fields: null, ...extra }) as unknown as ProviderCatalogItem;

const catalog = [
  provider("github", "GitHub", { extra_fields: { webhook_secret: "Webhook secret" } }),
  provider("microsoft", "Microsoft", { extra_fields: { tenant_id: "Tenant ID", webhook_secret: "Webhook secret" } }),
  provider("defender", "Microsoft Defender XDR", {
    extra_fields: {
      event_hub_namespace: "Event Hub namespace: the host the Streaming API sends alert events to",
      event_hub_connection_string: "Event Hub connection string: optional",
    },
  }),
  provider("social", "Social", {
    extra_fields: { account_type: "Account type" },
    extra_field_options: { account_type: [{ value: "personal", label: "Personal account" }, { value: "page", label: "Page" }] },
  }),
];

const storedDefault = (key: string, storedExtraKeys: string[] = []): OAuthDefault => ({
  id: key,
  provider: key,
  has_client_id: true,
  has_client_secret: true,
  has_extra_config: storedExtraKeys.length > 0,
  stored_extra_keys: storedExtraKeys,
  created_at: "2026-10-01T00:00:00Z",
  updated_at: "2026-10-01T00:00:00Z",
});

let defaults: OAuthDefault[] = [];
const upsert = vi.fn();
vi.mock("@/hooks/api/useAuthApi", () => ({ useAuthConfig: () => ({ data: { base_url: "https://one.example.com" } }) }));
vi.mock("@/hooks/api/useIntegrationApi", () => ({ useProviderCatalog: () => ({ data: catalog }) }));
vi.mock("@/hooks/api/useSettingsApi", () => ({
  useOAuthDefaults: () => ({ data: defaults }),
  useUpsertOAuthDefault: () => ({ mutate: upsert, isPending: false }),
  useDeleteOAuthDefault: () => ({ mutate: vi.fn(), isPending: false }),
}));

function openForm(key: string) {
  renderWithProviders(<OAuthDefaultsSection />);
  const card = within(screen.getByTestId(`oauth-default-card-${key}`));
  fireEvent.click(card.getByRole("button", { name: defaults.some((d) => d.provider === key) ? "Edit OAuth defaults" : "Configure" }));
  return within(screen.getByTestId(`oauth-default-form-${key}`));
}
const type = (field: HTMLElement, value: string) => fireEvent.change(field, { target: { value } });
const sent = () => upsert.mock.calls.map(([body]) => body);
/** The server's answer to the save just sent. */
const answer = (counts: Partial<OAuthDefault>) =>
  act(() => upsert.mock.lastCall?.[1].onSuccess({ ...storedDefault("github"), ...counts }));

describe("OAuthDefaultsSection", () => {
  beforeEach(() => {
    upsert.mockReset();
    defaults = [];
  });

  it("saves the webhook secret alone on a stored default", () => {
    defaults = [storedDefault("github")];
    const form = openForm("github");
    expect(form.getByLabelText("Client ID", { selector: "input" })).toHaveAttribute("placeholder", "Stored: type to replace");
    expect(form.getByText("A client secret is stored. Leave empty to keep it.")).toBeInTheDocument();
    expect(form.getByLabelText("Webhook secret", { selector: "input" })).toHaveAttribute("placeholder", "Not set");
    expect(form.queryByRole("button", { name: /^Remove/ })).toBeNull();

    type(form.getByLabelText("Webhook secret", { selector: "input" }), "whsec");
    fireEvent.click(form.getByRole("button", { name: "Save" }));
    expect(sent()).toEqual([{ provider: "github", extra_config: { webhook_secret: "whsec" } }]);
  });

  it("saves the client secret alone, the stored extra fields left out", () => {
    defaults = [storedDefault("microsoft", ["tenant_id"])];
    const form = openForm("microsoft");
    expect(form.getByLabelText("Tenant ID", { selector: "input" })).toHaveAttribute("placeholder", "Stored: type to replace");
    type(form.getByLabelText("Client Secret", { selector: "input" }), "new-secret");
    fireEvent.click(form.getByRole("button", { name: "Save" }));
    expect(sent()).toEqual([{ provider: "microsoft", client_secret: "new-secret" }]);
  });

  it("sends nothing when nothing was typed", () => {
    defaults = [storedDefault("microsoft", ["tenant_id"])];
    const form = openForm("microsoft");
    type(form.getByLabelText("Tenant ID", { selector: "input" }), "   ");
    fireEvent.click(form.getByRole("button", { name: "Save" }));
    expect(upsert).not.toHaveBeenCalled();
    expect(screen.queryByTestId("oauth-default-form-microsoft")).toBeNull();
  });

  it("removes a stored value only on request, and keeps it after all", () => {
    defaults = [storedDefault("microsoft", ["tenant_id", "webhook_secret"])];
    const form = openForm("microsoft");
    fireEvent.click(form.getByRole("button", { name: "Remove Webhook secret" }));
    fireEvent.click(form.getByRole("button", { name: "Remove Tenant ID" }));
    expect(form.getByLabelText("Tenant ID", { selector: "input" })).toBeDisabled();
    expect(form.getByLabelText("Tenant ID", { selector: "input" })).toHaveAttribute("placeholder", "Will be removed");
    fireEvent.click(form.getByRole("button", { name: "Keep Tenant ID" }));
    expect(form.getByLabelText("Tenant ID", { selector: "input" })).toBeEnabled();
    fireEvent.click(form.getByRole("button", { name: "Save" }));
    expect(sent()).toEqual([{ provider: "microsoft", remove_extra_keys: ["webhook_secret"] }]);
  });

  it("does not present a first choice as the stored one", () => {
    defaults = [storedDefault("social", ["account_type"])];
    const form = openForm("social");
    expect(form.getByText("Stored: choose to replace")).toBeInTheDocument();
    expect(form.queryByText("Personal account")).toBeNull();
  });

  it("labels and explains the Event Hub fields, and masks the connection string alone", () => {
    const form = openForm("defender");
    const namespace = form.getByLabelText("Event Hub namespace", { selector: "input" });
    expect(namespace).toHaveAttribute("type", "text");
    expect(namespace).toHaveAccessibleDescription("The Azure Event Hubs namespace that receives the Defender alerts.");
    const connectionString = form.getByLabelText("Event Hub connection string", { selector: "input" });
    expect(connectionString).toHaveAttribute("type", "password");
    fireEvent.click(form.getByRole("button", { name: "Show" }));
    expect(connectionString).toHaveAttribute("type", "text");
  });

  it.each([
    [1, "1 integration must sign in again with the new app."],
    [3, "3 integrations must sign in again with the new app."],
  ])("warns before a new client ID, then says that %i must sign in again", async (count, message) => {
    defaults = [storedDefault("github")];
    const form = openForm("github");
    const clientId = form.getByLabelText("Client ID", { selector: "input" });
    expect(clientId).toHaveAccessibleDescription("A client ID is stored. Leave empty to keep it.");
    type(clientId, "next-app");
    expect(clientId).toHaveAccessibleDescription("A different client ID is another app: the integrations using this default must sign in again.");
    fireEvent.click(form.getByRole("button", { name: "Save" }));
    answer({ integrations_updated: 4, integrations_to_reauthorize: count });
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByTestId("oauth-default-form-github")).toBeNull();
  });

  it.each([
    [1, "1 integration now uses them."],
    [2, "2 integrations now use them."],
  ])("says that a new secret reached %i without a new sign-in", async (count, message) => {
    defaults = [storedDefault("github")];
    const form = openForm("github");
    type(form.getByLabelText("Client Secret", { selector: "input" }), "new-secret");
    fireEvent.click(form.getByRole("button", { name: "Save" }));
    answer({ integrations_updated: count, integrations_to_reauthorize: 0 });
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByText(/must sign in again/)).toBeNull();
  });

  it.each([
    ["en", { integrations_to_reauthorize: 1234 }, "1.2K integrations must sign in again with the new app.", "1,234 integrations must sign in again with the new app."],
    ["en", { integrations_updated: 1234 }, "1.2K integrations now use them.", "1,234 integrations now use them."],
    ["fr", { integrations_updated: 1234 }, "1,2 k intégrations les utilisent désormais.", "1 234 intégrations les utilisent désormais."],
    ["es", { integrations_updated: 1234 }, "1,2 mil integraciones ya los usan.", "1234 integraciones ya los usan."],
    ["ja", { integrations_to_reauthorize: 1234 }, "1,200 件の連携で再サインインが必要です。", "1,234 件の連携で再サインインが必要です。"],
  ])("shortens a count of 1,234 in %s and gives the exact one on keyboard focus", async (locale, counts, shown, exact) => {
    defaults = [storedDefault("github")];
    renderWithProviders(<OAuthDefaultsSection />, { locale });
    const card = screen.getByTestId("oauth-default-card-github");
    fireEvent.click(card.querySelector("#oauth-default-github-open-form")!);
    type(card.querySelector("#oauth-default-github-client-secret")!, "new-secret");
    fireEvent.click(within(screen.getByTestId("oauth-default-form-github")).getAllByRole("button").pop()!);
    answer(counts);
    const sentence = await screen.findByText(shown);
    act(() => sentence.focus());
    expect(sentence).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(exact);
  });

  it.each(["Save", "Cancel"])("gives the focus back to the Edit button after %s", (name) => {
    defaults = [storedDefault("github")];
    const form = openForm("github");
    type(form.getByLabelText("Client Secret", { selector: "input" }), "new-secret");
    const button = form.getByRole("button", { name });
    button.focus();
    fireEvent.click(button);
    if (name === "Save") answer({});
    const card = within(screen.getByTestId("oauth-default-card-github"));
    expect(card.getByRole("button", { name: "Edit OAuth defaults" })).toHaveFocus();
  });

  it("moves the focus to the Edit button once a first configuration is listed", () => {
    const { rerender } = renderWithProviders(<OAuthDefaultsSection />);
    const card = within(screen.getByTestId("oauth-default-card-github"));
    fireEvent.click(card.getByRole("button", { name: "Configure" }));
    type(card.getByLabelText("Client ID", { selector: "input" }), "app");
    type(card.getByLabelText("Client Secret", { selector: "input" }), "secret");
    card.getByRole("button", { name: "Save" }).focus();
    fireEvent.click(card.getByRole("button", { name: "Save" }));
    answer({});
    expect(card.getByRole("button", { name: "Configure" })).toHaveFocus();

    // The list is read again after the form closed.
    defaults = [storedDefault("github")];
    rerender(<OAuthDefaultsSection />);
    expect(card.getByRole("button", { name: "Edit OAuth defaults" })).toHaveFocus();
  });

  it("requires both credentials on a new default", () => {
    const form = openForm("github");
    type(form.getByLabelText("Webhook secret", { selector: "input" }), "whsec");
    fireEvent.click(form.getByRole("button", { name: "Save" }));
    expect(form.getByText("Client ID is required")).toBeInTheDocument();
    expect(form.getByText("Client Secret is required")).toBeInTheDocument();
    expect(upsert).not.toHaveBeenCalled();
  });
});
