// The in-use answer names the chat, embedding and media models an empty default resolves to (#3778):
// saving any of them drops it, so a model just cleared never shows the cached answer.

import { describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";

import { testQueryClient, withProviders } from "@/testing/providers";
import { useUpdateGeneralAssistantConfig } from "./useSettingsApi";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn().mockResolvedValue({}), patch: vi.fn(), delete: vi.fn() },
}));

async function cachedAfter(saved: Record<string, unknown>) {
  const client = testQueryClient();
  client.setQueryData(["media-models-in-use"], { states: {} });
  const { result } = renderHook(() => useUpdateGeneralAssistantConfig(), { wrapper: withProviders(client) });
  await act(() => result.current.mutateAsync(saved));
  return client.getQueryData(["media-models-in-use"]) !== undefined;
}

describe("the models-in-use answer after a Settings save", () => {
  it.each([
    { agent_default_model: "" },
    { embedding_model: "" },
    { llm_model: "gpt-x" },
    { image_model: "" },
    { fallback_model: "" },
  ])("is dropped when %o is saved", async (saved) => {
    expect(await cachedAfter(saved)).toBe(false);
  });

  it("is kept when no model it reports changes", async () => {
    expect(await cachedAfter({ reply_suggestions_enabled: true })).toBe(true);
  });
});
