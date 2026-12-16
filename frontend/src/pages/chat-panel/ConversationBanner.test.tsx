// The handover banner: "Return" gives the conversation back to the agent that
// handed it over, and only once the server has done so is the panel told to
// read the conversation again, so its header names the agent now answering.

import type { ComponentProps } from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { ConversationBanner } from "@/pages/chat-panel/ConversationBanner";
import { renderWithProviders } from "@/testing/providers";
import type { ConversationDetail } from "@/types";

const returned = vi.hoisted(() => ({ succeed: true, calls: [] as string[] }));

vi.mock("@/hooks/api/useChatApi", () => ({
  useAwaitedWork: () => ({ data: [] }),
  useSharedConversations: () => ({ data: [] }),
  useReturnToSource: () => ({
    isPending: false,
    mutate: (id: string, options?: { onSuccess?: () => void }) => {
      returned.calls.push(id);
      if (returned.succeed) options?.onSuccess?.();
    },
  }),
}));

const picked = vi.hoisted(() => ({ agent: undefined as unknown }));

vi.mock("@/hooks/api/useAgentApi", () => ({
  useAgents: () => ({ data: [] }),
  useSubAgentTasks: () => ({ data: [] }),
  useAgent: () => ({ data: picked.agent }),
}));

const handedOver = {
  id: "conv-1",
  transfer_source_agent_id: "agent-source",
  transfer_source_agent_name: "AEV Detection Rules Generator",
} as ConversationDetail;

function clickReturn(onReturned: () => void) {
  renderWithProviders(<ConversationBanner conversation={handedOver} agentId={null} working={false} aiOff={false} onReturned={onReturned} />);
  fireEvent.click(screen.getByRole("button", { name: "Return" }));
}

describe("ConversationBanner", () => {
  it("tells the panel to read the conversation again once it is back with the agent that handed it over", () => {
    returned.succeed = true;
    returned.calls = [];
    const onReturned = vi.fn();
    clickReturn(onReturned);
    expect(returned.calls).toEqual(["conv-1"]);
    expect(onReturned).toHaveBeenCalledTimes(1);
  });

  it("leaves the panel as it is when the return fails", () => {
    returned.succeed = false;
    const onReturned = vi.fn();
    clickReturn(onReturned);
    expect(onReturned).not.toHaveBeenCalled();
  });
});

describe("ConversationBanner, an agent the user cannot use", () => {
  const held = { id: "conv-2" } as ConversationDetail;
  const banner = (props: Partial<ComponentProps<typeof ConversationBanner>>) =>
    renderWithProviders(
      <MemoryRouter>
        <ConversationBanner conversation={held} agentId={null} working={false} aiOff={false} onReturned={() => {}} {...props} />
      </MemoryRouter>,
    );

  it("offers to continue the conversation with another agent", () => {
    const onContinueWithAgent = vi.fn();
    banner({ onContinueWithAgent });
    fireEvent.click(screen.getByRole("button", { name: "Continue with another agent" }));
    expect(onContinueWithAgent).toHaveBeenCalledTimes(1);
  });

  it("says what a new chat opens with when the default agent cannot", () => {
    banner({ conversation: undefined, defaultAgentFallback: "General Assistant" });
    expect(screen.getByText("New chats open with General Assistant.")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Change default agent" }).getAttribute("href")).toBe("/profile/channels");
  });

  it("shows neither notice otherwise", () => {
    banner({});
    expect(screen.queryByRole("button", { name: "Continue with another agent" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Change default agent" })).toBeNull();
  });
});

describe("ConversationBanner, an agent with a deprecated handover", () => {
  const banner = (agentId: string | null) =>
    renderWithProviders(
      <MemoryRouter>
        <ConversationBanner conversation={undefined} agentId={agentId} working={false} aiOff={false} onReturned={() => {}} />
      </MemoryRouter>,
    );

  it("says which handover the user's turns do not reach: only a target they may not open", () => {
    picked.agent = { id: "a-1", deprecated_handovers: [{ id: "a-2", name: "Triage" }, { id: "a-3", name: null }] };
    banner("a-1");
    const notice = screen.getByTestId("deprecated-handovers-use-notice");
    expect(notice.textContent).toContain("The handover to an agent you cannot open is inactive");
    // The user may open Triage: their turns still hand over to it.
    expect(notice.textContent).not.toContain("Triage");
    expect(notice.textContent).not.toContain("a-3");
  });

  it("says a handover the exposure rule refuses in its own words", () => {
    picked.agent = { id: "a-1", deprecated_handovers: [{ id: "a-3", name: null, reason: "not_exposed" }] };
    banner("a-1");
    const notice = screen.getByTestId("deprecated-handovers-use-notice");
    expect(notice.textContent).toContain("is refused: the target belongs to another fleet that does not expose it");
    expect(notice.textContent).not.toContain("no longer reaches");
  });

  it("says nothing when the user may open every deprecated target", () => {
    picked.agent = { id: "a-1", deprecated_handovers: [{ id: "a-2", name: "Triage" }] };
    banner("a-1");
    expect(screen.queryByTestId("deprecated-handovers-use-notice")).toBeNull();
  });

  it("says nothing when every handover is active", () => {
    picked.agent = { id: "a-1", deprecated_handovers: [] };
    banner("a-1");
    expect(screen.queryByTestId("deprecated-handovers-use-notice")).toBeNull();
  });
});
