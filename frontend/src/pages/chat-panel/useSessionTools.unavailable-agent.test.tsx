// A conversation whose agent the person cannot open: its 404 is an answer, so
// the chat page keeps rendering under the app's "every query error is thrown"
// default and learns the agent is unavailable (#3360).

import { describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient } from "@tanstack/react-query";

import { throwQueryError } from "@/lib/query-outage-policy";
import { useSessionTools } from "@/pages/chat-panel/useSessionTools";
import { withProviders } from "@/testing/providers";
import type { ConversationDetail } from "@/types";

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      get: vi.fn(async (path: string) => {
        if (path === "/agents/gone") throw Object.assign(new Error("Agent not found"), { status: 404 });
        return [];
      }),
    },
  };
});
vi.mock("@/hooks/api/useAuthApi", () => ({ useMe: () => ({ data: { id: "u-1" } }) }));
vi.mock("@/hooks/api/useCustomToolApi", () => ({ useCustomTools: () => ({ data: [] }) }));
vi.mock("@/hooks/api/useIntegrationApi", () => ({ useIntegrations: () => ({ data: [] }) }));
vi.mock("@/hooks/api/useKnowledgeBaseApi", () => ({ useBindableKnowledgeBases: () => ({ data: [] }) }));
vi.mock("@/hooks/api/useMCPServerApi", () => ({ useMCPServers: () => ({ data: [] }) }));
vi.mock("@/hooks/api/useSettingsApi", () => ({ useGeneralAssistantConfig: () => ({ data: {} }) }));
vi.mock("@/hooks/useBuiltinTools", () => ({
  useBuiltinTools: () => ({ offeredInChat: () => [], canonicalIds: () => [], isReady: true }),
}));

describe("useSessionTools with an agent the person cannot open", () => {
  it("reports it unavailable instead of throwing to the page boundary, and sends no tool selection", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, throwOnError: throwQueryError } } });
    const conversation = { id: "c-1", agent_id: "gone", messages: [], tool_overrides: null } as unknown as ConversationDetail;
    const { result } = renderHook(() => useSessionTools({ agentId: "gone", conversation, createdHere: () => false }), {
      wrapper: withProviders(client),
    });
    await waitFor(() => expect(result.current.agentUnavailable).toBe(true));
    expect(result.current.requestFields("gone")).toEqual({});
  });
});
