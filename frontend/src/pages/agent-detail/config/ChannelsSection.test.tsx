import { describe, expect, it, vi } from "vitest";
import type { ComponentProps } from "react";
import { fireEvent, screen } from "@testing-library/react";
import { renderWithProviders } from "@/testing/providers";
import type { Agent, MCPServer } from "@/types";
import { ChannelsSection } from "./ChannelsSection";

type Props = ComponentProps<typeof ChannelsSection>;

function props(agent: Partial<Agent>, canManage: boolean, webMcpServers: MCPServer[] = []): Props {
  return {
    agent: {
      id: "agent-1",
      name: "Onboarding",
      web_enabled: true,
      web_token: null,
      web_uploads_enabled: false,
      web_suggested_prompts: [],
      channel_config: null,
      available_channel_types: [],
      ...agent,
    } as Agent,
    canManage,
    isPending: false,
    isAdmin: false,
    onWebToggle: vi.fn(),
    onWebUploadsToggle: vi.fn(),
    webMcpServers,
    onWebMcpToggle: vi.fn(),
    embedDialogOpen: false,
    setEmbedDialogOpen: vi.fn(),
    snippetCopied: false,
    embedSnippet: "",
    onCopySnippet: vi.fn(),
    baseUrl: "https://xtm.example",
    suggestedPrompts: ["What is new?"],
    newPromptText: "",
    setNewPromptText: vi.fn(),
    editingSuggested: false,
    onAddSuggestedPrompt: vi.fn(),
    onRemoveSuggestedPrompt: vi.fn(),
    onSaveSuggestedPrompts: vi.fn(),
    onCancelSuggestedPrompts: vi.fn(),
    onGenerateSuggested: vi.fn(),
    isGeneratingSuggested: false,
    editingChannels: false,
    channelConfigDraft: {},
    onToggleChannelBot: vi.fn(),
    onUpdateChannelEntry: vi.fn(),
    availableBots: [],
    restrictedBots: [],
    channelBots: [],
    platformChannelsMap: {},
    channelsLoadingMap: {},
    onStartEditChannels: vi.fn(),
    onSaveChannels: vi.fn(),
    onCancelChannels: vi.fn(),
    onOpenToolScope: vi.fn(),
  };
}

describe("ChannelsSection web widget", () => {
  it("shows a viewer that the widget is live, without its embed code", () => {
    renderWithProviders(<ChannelsSection {...props({ web_token: null }, false)} />);
    expect(screen.getByText("Live")).toBeTruthy();
    expect(screen.getByText("What is new?")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Get Embed Code/ })).toBeNull();
  });

  it("gives a manager the embed code", () => {
    renderWithProviders(<ChannelsSection {...props({ web_token: "public-widget-token" }, true)} />);
    expect(screen.getByText("Live")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Get Embed Code/ })).toBeTruthy();
  });
});

function mcpServer(id: string, name: string, eligible: boolean): MCPServer {
  return { id, name, public_widget_eligible: eligible } as MCPServer;
}

describe("ChannelsSection MCP servers on the widget", () => {
  it("lets a manager allow a server that sends no credential", () => {
    const p = props({ web_mcp_server_ids: [] }, true, [mcpServer("srv-docs", "Docs", true)]);
    renderWithProviders(<ChannelsSection {...p} />);
    fireEvent.click(screen.getByRole("switch", { name: /Docs/ }));
    expect(p.onWebMcpToggle).toHaveBeenCalledWith("srv-docs", true);
  });

  it("shows an allowed server as on", () => {
    const p = props({ web_mcp_server_ids: ["srv-docs"] }, true, [mcpServer("srv-docs", "Docs", true)]);
    renderWithProviders(<ChannelsSection {...p} />);
    expect(screen.getByRole("switch", { name: /Docs/ }).getAttribute("aria-checked")).toBe("true");
  });

  it("keeps a server with credentials off the widget", () => {
    const p = props({ web_mcp_server_ids: [] }, true, [mcpServer("srv-gh", "GitHub", false)]);
    renderWithProviders(<ChannelsSection {...p} />);
    expect((screen.getByRole("switch", { name: /GitHub/ }) as HTMLButtonElement).disabled).toBe(true);
  });
});
