// SPDX-License-Identifier: Apache-2.0

// The Chat action of an artifact (#5194, slice 9): the chat address pins the
// version, a new conversation is navigated to, the conversation on screen
// focuses the artifact instead, and a failure is said, not swallowed.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";

const post = vi.fn();
const navigate = vi.fn();
const toast = vi.fn();

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, post: (...args: unknown[]) => post(...args) } };
});
vi.mock("react-router-dom", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react-router-dom")>();
  return { ...actual, useNavigate: () => navigate };
});
vi.mock("@/components/ui/toast", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/ui/toast")>();
  return { ...actual, useToast: () => ({ toast }) };
});
vi.mock("@/hooks/usePlatformConfig", () => ({ useChatSendEnabled: () => true }));
vi.mock("@/hooks/useAiDisabled", () => ({ useAiActionDisabled: () => false }));

import { testQueryClient, withProviders } from "@/testing/providers";
import { artifactChatPath, useArtifactChat } from "./useArtifactChat";

const wrapper = withProviders(testQueryClient());

describe("useArtifactChat", () => {
  beforeEach(() => {
    post.mockReset();
    navigate.mockReset();
    toast.mockReset();
  });

  it("pins the version in the chat address", () => {
    expect(artifactChatPath("c-1", "f-1")).toBe("/chat?c=c-1&pin=f-1");
  });

  it("navigates to the new conversation holding the person's copy", async () => {
    post.mockResolvedValue({ conversation_id: "c-2", file_id: "f-2", filename: "T1003.kql", created: true });
    const { result } = renderHook(() => useArtifactChat(), { wrapper });
    await act(() => result.current!({ filename: "T1003.kql", content: "SecurityEvent | take 1" }));
    expect(post).toHaveBeenCalledWith("/chat/artifacts/chat", {
      file_id: undefined,
      filename: "T1003.kql",
      content: "SecurityEvent | take 1",
    });
    expect(navigate).toHaveBeenCalledWith("/chat?c=c-2&pin=f-2");
  });

  it("focuses the artifact when the conversation on screen holds it", async () => {
    post.mockResolvedValue({ conversation_id: "c-1", file_id: "f-1", filename: "rule.sigma", created: false });
    const focus = vi.fn(() => true);
    const { result } = renderHook(() => useArtifactChat(focus), { wrapper });
    await act(() => result.current!({ fileId: "f-1" }));
    expect(focus).toHaveBeenCalledWith({ conversationId: "c-1", fileId: "f-1", filename: "rule.sigma" });
    expect(navigate).not.toHaveBeenCalled();
  });

  it("says when the chat could not open", async () => {
    post.mockRejectedValue(new Error("Only a text artifact opens in chat."));
    const { result } = renderHook(() => useArtifactChat(), { wrapper });
    await act(() => result.current!({ fileId: "f-9" }));
    expect(navigate).not.toHaveBeenCalled();
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ title: "The chat could not open.", variant: "error" }));
  });
});
