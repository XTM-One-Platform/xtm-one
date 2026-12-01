import { describe, expect, it, vi } from "vitest";
import type { ComponentProps } from "react";
import { fireEvent, screen } from "@testing-library/react";
import { renderWithProviders } from "@/testing/providers";
import type { Agent, MCPServer } from "@/types";
import { ChannelsSection } from "./ChannelsSection";

type Props = ComponentProps<typeof ChannelsSection>;

function props(agent: Partial<Agent>, canManage: boolean, widgetMcpServers: MCPServer[] = []): Props {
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
    widgetMcpServers,
    onWebMcpServerToggle: vi.fn(),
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

function server(id: string, name: string, web_widget_blocker: MCPServer["web_widget_blocker"]): MCPServer {
  return { id, name, url: `https://${id}.example/mcp/`, transport: "streamable_http", web_widget_blocker } as MCPServer;
}

describe("ChannelsSection MCP servers on the widget", () => {
  it("lists no server section when the agent has none", () => {
    renderWithProviders(<ChannelsSection {...props({}, true)} />);
    expect(screen.queryByTestId("web-mcp-servers")).toBeNull();
  });

  it("lets a manager allow an unauthenticated server and greys out one with a credential", () => {
    const p = props({ web_mcp_server_ids: [] }, true, [server("docs", "Docs search", null), server("gh", "GitHub", "headers")]);
    renderWithProviders(<ChannelsSection {...p} />);
    const docs = screen.getByRole("switch", { name: "Docs search" });
    const github = screen.getByRole("switch", { name: "GitHub" });
    expect(docs.hasAttribute("disabled")).toBe(false);
    expect(github.hasAttribute("disabled")).toBe(true);
    expect(screen.getByText("This server sends stored headers: it cannot be allowed on the widget.")).toBeTruthy();
    fireEvent.click(docs);
    expect(p.onWebMcpServerToggle).toHaveBeenCalledWith("docs", true);
  });

  it("keeps a server allowed before it gained a credential switchable off", () => {
    const p = props({ web_mcp_server_ids: ["gh"] }, true, [server("gh", "GitHub", "oauth")]);
    renderWithProviders(<ChannelsSection {...p} />);
    const github = screen.getByRole("switch", { name: "GitHub" });
    expect(github.hasAttribute("disabled")).toBe(false);
    fireEvent.click(github);
    expect(p.onWebMcpServerToggle).toHaveBeenCalledWith("gh", false);
  });
});
