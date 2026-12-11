// SPDX-License-Identifier: Apache-2.0
// The case page's Chat (#4773): one click opens the bound conversation with the
// first message primed to be SENT on arrival, as Explain on a work item.
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { chatAutoSendStorageKey, chatDraftStorageKey } from "@/lib/chat-launch";
import { renderWithProviders } from "@/testing/providers";

const navigate = vi.fn();
const mutate = vi.fn();

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal<typeof import("react-router-dom")>()),
  useNavigate: () => navigate,
}));
vi.mock("@/hooks/usePlatformConfig", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/usePlatformConfig")>()),
  useAgenticAIEnabled: () => true,
}));
vi.mock("@/hooks/api/useCtemCasesApi", () => ({
  useCtemCaseChatTarget: () => ({
    data: {
      available: true,
      reason: null,
      fleet_id: "f-1",
      fleet_name: "CTEM loop",
      agent_id: "a-1",
      agent_name: "Orchestrator",
    },
  }),
  useStartCtemCaseChat: () => ({ mutate, isPending: false }),
}));

import { CaseChatButton } from "./CaseChatButton";

afterEach(() => {
  sessionStorage.clear();
  vi.clearAllMocks();
});

describe("CaseChatButton (#4773)", () => {
  it("opens the bound conversation with the first message primed to be sent", () => {
    mutate.mockImplementation((_: unknown, { onSuccess }: { onSuccess: (c: { conversation_id: string }) => void }) =>
      onSuccess({ conversation_id: "conv-1" }),
    );
    renderWithProviders(<CaseChatButton caseId="case-1" caseTitle="Patch the VPN" owner={{ active: true, fleet_id: "f-1" } as never} />);
    const button = screen.getByTestId("ctem-case-chat");
    // The accessible name carries the visible label; the tooltip names the agent and the message.
    expect(button.getAttribute("aria-label")).toBe("Chat about this case");
    fireEvent.click(button);
    expect(navigate).toHaveBeenCalledWith("/chat?c=conv-1");
    const sent = sessionStorage.getItem(chatDraftStorageKey("conv-1")) ?? "";
    expect(sent).toContain('where the case "Patch the VPN" stands');
    // No internal id where a person reads (Design standards s.5).
    expect(sent).not.toContain("case-1");
    expect(sessionStorage.getItem(chatAutoSendStorageKey("conv-1"))).toBe("1");
    // Nothing for the next new chat: the hand-off is the case's conversation alone.
    expect(sessionStorage.getItem(chatDraftStorageKey(null))).toBeNull();
  });
});
