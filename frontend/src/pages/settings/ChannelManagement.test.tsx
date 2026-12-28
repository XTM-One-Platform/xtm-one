// Settings > Integrations > Channels & Bots: the edit form says which fields of
// a bot are stored, for every channel, and a field left empty is never sent, so
// it keeps its stored value.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { ChannelBot, ChannelBotCatalogItem } from "@/types";
import { ChannelManagement } from "./ChannelManagement";

const channel = (provider: string, name: string, fields: string[], extra: Record<string, string>): ChannelBotCatalogItem => ({
  provider, name, fields, extra_fields: extra, description: name, available_tools: [], webhook_path: null, setup_guide: null,
});

const whatsapp = channel("whatsapp_bot", "WhatsApp", ["api_key"], {
  phone_number_id: "Phone number ID", verify_token: "Verify token", app_secret: "App secret",
});
const teams = channel("teams_bot", "Microsoft Teams", ["client_id", "client_secret"], { tenant_id: "Tenant ID" });
// A channel this screen knows nothing about follows the same rule.
const unknown = channel("new_bot", "New channel", ["api_key"], { region_code: "Region code", shared_key: "Shared key" });

const storedBot = (provider: string, storedExtraKeys: string[], over: Partial<ChannelBot> = {}): ChannelBot => ({
  id: "bot-1",
  user_id: null,
  owner_name: null,
  is_company_managed: true,
  allow_anonymous: false,
  allow_private: true,
  only_mention: false,
  requires_approval: true,
  provider,
  name: provider,
  status: "connected",
  has_api_key: true,
  has_client_id: false,
  has_client_secret: false,
  has_extra_config: storedExtraKeys.length > 0,
  stored_extra_keys: storedExtraKeys,
  allowed_receive_channels: null,
  allowed_publish_channels: null,
  created_at: "2026-10-01T00:00:00Z",
  updated_at: "2026-10-01T00:00:00Z",
  ...over,
});

let catalog: ChannelBotCatalogItem[] = [];
let bots: ChannelBot[] = [];
const update = vi.fn();
const create = vi.fn();
vi.mock("@/hooks/api/useAuthApi", async (original) => ({
  ...(await original<object>()),
  useAuthConfig: () => ({ data: { base_url: "https://one.example.com" } }),
}));
vi.mock("@/hooks/api/useChannelBotApi", async (original) => ({
  ...(await original<object>()),
  useChannelBotCatalog: () => ({ data: catalog }),
  useChannelBots: () => ({ data: bots }),
  useChannelBotChannelsMap: () => ({ map: {}, loadingMap: {} }),
  useCreateChannelBot: () => ({ mutate: create, isPending: false }),
  useUpdateChannelBot: () => ({ mutate: update, isPending: false }),
  useDeleteChannelBot: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("@/hooks/api/useAgentApi", async (original) => ({
  ...(await original<object>()),
  useChannelRoutingSummary: () => ({ data: undefined }),
  useUnrouteAgent: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("@/hooks/useAiDisabled", async (original) => ({ ...(await original<object>()), useAiActionDisabled: () => false }));
vi.mock("@/hooks/useCredentialSharingConfirm", () => ({ useCredentialSharingConfirm: () => [null, async () => true] }));
vi.mock("@/components/ui/sharing-ways-badge", () => ({ ResourceSharingWaysBadge: () => null }));

const field = (name: string) => screen.getByLabelText(name, { selector: "input" });
const type = (name: string, value: string) => fireEvent.change(field(name), { target: { value } });

function openEdit(ch: ChannelBotCatalogItem, bot: ChannelBot) {
  catalog = [ch];
  bots = [bot];
  renderWithProviders(<MemoryRouter><ChannelManagement isAdmin /></MemoryRouter>);
  fireEvent.click(screen.getByRole("button", { name: "Edit credentials" }));
}

describe("ChannelManagement edit form", () => {
  beforeEach(() => {
    update.mockReset();
    create.mockReset();
  });

  it.each([
    [whatsapp, "verify_token", "Verify token", ["Phone number ID", "App secret"]],
    [unknown, "shared_key", "Shared key", ["Region code"]],
  ])("says which additional fields are stored (%#)", (ch, storedKey, storedLabel, others) => {
    openEdit(ch, storedBot(ch.provider, [storedKey]));
    expect(field(storedLabel)).toHaveAttribute("placeholder", "Stored: type to replace");
    for (const other of others) expect(field(other)).toHaveAttribute("placeholder", "Not set");
  });

  it("says the client ID is stored, as the client secret beside it", () => {
    openEdit(teams, storedBot("teams_bot", ["tenant_id"], { has_api_key: false, has_client_id: true, has_client_secret: true }));
    for (const name of ["App ID / Client ID", "App Password / Client Secret", "Tenant ID"]) {
      expect(field(name)).toHaveAttribute("placeholder", "Stored: type to replace");
    }
  });

  it("says the client ID and secret are not set when nothing is stored", () => {
    openEdit(teams, storedBot("teams_bot", ["tenant_id"], { has_api_key: false }));
    for (const name of ["App ID / Client ID", "App Password / Client Secret"]) {
      expect(field(name)).toHaveAttribute("placeholder", "Not set");
    }
  });

  it("sends only the field that was typed", () => {
    openEdit(whatsapp, storedBot("whatsapp_bot", ["verify_token", "phone_number_id"]));
    type("Verify token", "typed then cleared");
    type("Verify token", "");
    type("Phone number ID", "  ");
    type("App secret", "s3cret");
    fireEvent.click(screen.getByRole("button", { name: "Update Channel" }));
    expect(update.mock.calls.map(([body]) => body)).toEqual([{ id: "bot-1", extra_config: { app_secret: "s3cret" } }]);
  });

  it("sends nothing when every field is empty", () => {
    openEdit(whatsapp, storedBot("whatsapp_bot", ["verify_token"]));
    type("Verify token", " ");
    fireEvent.click(screen.getByRole("button", { name: "Update Channel" }));
    expect(update).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Update Channel" })).toBeNull();
  });

  it("creates a bot as before, with the example as the placeholder", async () => {
    catalog = [whatsapp];
    bots = [];
    renderWithProviders(<MemoryRouter><ChannelManagement isAdmin /></MemoryRouter>);
    fireEvent.click(screen.getByRole("button", { name: "Configure" }));
    expect(field("Phone number ID")).toHaveAttribute("placeholder", "106540352242922");
    expect(field("App secret")).not.toHaveAttribute("placeholder", "Not set");
    type("Bot Token / Access Token", "token");
    type("Phone number ID", "42");
    type("Verify token", "v");
    fireEvent.click(screen.getByRole("button", { name: "Save Channel" }));
    await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
    expect(create.mock.calls[0][0]).toMatchObject({
      provider: "whatsapp_bot", api_key: "token", extra_config: { phone_number_id: "42", verify_token: "v" },
    });
  });
});
