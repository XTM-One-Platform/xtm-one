// SPDX-License-Identifier: Apache-2.0
// A close the platform holds because the case changed after the card was filed (#6580): the toast is never the success
// one, the card shows the answer and why in place of the options, also after a reload, and nothing is told as sent.
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { waitingDecisionView } from "@/components/decisions/WaitingForYou";
import { heldAnswered, heldAnswerToast } from "@/components/decisions/held-answer";
import type { WaitingDecision } from "@/hooks/api/useDecisionApi";
import { renderWithProviders } from "@/testing/providers";
import type { WorkItem } from "@/types";

const answer = vi.hoisted(() => ({ send: vi.fn() }));
const ai = vi.hoisted(() => ({ reason: null as string | null }));

vi.mock("@/hooks/useAiDisabled", () => ({
  useAiActionDisabled: () => ai.reason !== null,
  useAiDisabledReason: () => ai.reason,
}));

vi.mock("@/hooks/api/useWorkItemApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useWorkItemApi")>()),
  useAnswerWorkItem: () => ({ isPending: false, mutateAsync: answer.send }),
}));

const { WorkItemDecisionCard } = await import("./WorkItemDecisionCard");

afterEach(() => {
  cleanup();
  answer.send.mockReset();
  ai.reason = null;
});

const AT = "2026-12-24T10:04:01+00:00";
const ITEM = {
  id: "wi-1",
  title: "Remediation decision",
  status: "blocked",
  needs_human: true,
  is_company_managed: false,
  correlation_key: "ctem:mobilize:c1",
  context: { owner_agent: { id: "a1", name: "Loop", accessible: true } },
  ask: {
    question: "Close as not relevant?",
    options: [
      { key: "approve", label: "Approve the fix" },
      { key: "close_not_relevant", label: "Close as not relevant" },
    ],
  },
};
const HELD = {
  ...ITEM,
  payload: {
    stale_evidence: true,
    joined_signals: ["s1", "s2"],
    answer: { option: "close_not_relevant", label: "Close as not relevant", answered_by: "Ada", answered_at: AT, not_applied: "stale_evidence" },
  },
};
const t = ((text: string) => text) as never;

function card(item: unknown, onAnswerSent = vi.fn()) {
  renderWithProviders(
    <MemoryRouter>
      <WorkItemDecisionCard item={item as WorkItem} canAnswer inCase onAnswerSent={onAnswerSent} />
    </MemoryRouter>,
  );
  return onAnswerSent;
}

describe("an answer that needs an agent while AI may not run (#7346)", () => {
  it("is read only with the reason the server names, and sends nothing", () => {
    card({ ...ITEM, answer_blocked: { code: "ai_disabled", scope: "group" } });
    expect(screen.getByText(/AI is disabled for your group\. Ask an administrator if you need it\./)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Approve the fix/ }));
    expect(answer.send).not.toHaveBeenCalled();
  });

  it("never points at an action that is off, and says the reason once", () => {
    ai.reason = "AI is disabled on this platform.";
    card(ITEM);
    expect(screen.getByTestId("work-item-ask-effect")).toHaveTextContent(/^AI is disabled on this platform\.$/);
    cleanup();
    card({ ...ITEM, answer_blocked: { code: "ai_disabled", scope: "platform" } });
    expect(screen.queryByTestId("work-item-ask-effect")).toBeNull();
    expect(screen.getByText(/You can answer once an administrator enables AI\./)).toBeInTheDocument();
  });

  it("says the reason of a refused answer on the card, never only a toast", async () => {
    answer.send.mockRejectedValue(Object.assign(new Error("refused"), { status: 403, detail: { code: "ai_disabled" } }));
    card(ITEM);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Approve the fix/ }));
    });
    expect(screen.getByRole("alert")).toHaveTextContent("You can answer once an administrator enables AI.");
  });
});

describe("a held close (#6580)", () => {
  it("shows the recorded answer and how many signals joined, the options folded", () => {
    card(HELD);
    expect(screen.getByText("Answer recorded, not applied yet")).toBeInTheDocument();
    expect(screen.getByTestId("work-item-decision-answered-line")).toHaveTextContent("Close as not relevant by Ada");
    expect(screen.getByTestId("work-item-decision-still-waiting")).toHaveTextContent("2 new signals joined the case");
    expect(screen.getByTestId("work-item-ask-effect")).toHaveTextContent("nothing more to send");
    expect(screen.getByTestId("work-item-ask-agent-do")).toBeDisabled();
    expect(screen.getByTestId("work-item-decision-change")).not.toHaveAttribute("open");
  });

  it("never tells the page the answer is being applied", async () => {
    answer.send.mockResolvedValue({ ...HELD, answer_warning: "stale_evidence", answer_warning_count: 2 });
    const sent = card(ITEM);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Close as not relevant/ }));
    });
    expect(answer.send).toHaveBeenCalledTimes(1);
    expect(sent).not.toHaveBeenCalled();
    expect(screen.queryByTestId("work-item-decision-sending")).toBeNull();
  });

  it("warns for every held reason, never for an applied answer", () => {
    for (const reason of ["stale_evidence", "stale_target", "rescope_requested"]) {
      expect(heldAnswerToast(t, { answer_warning: reason })).toMatchObject({
        title: "Answer recorded, not applied yet",
        variant: "warning",
      });
    }
    expect(heldAnswerToast(t, {})).toBeNull();
    expect(heldAnswerToast(t, { answer_warning: "owner_disabled" })).toBeNull();
  });

  it("says what the person can do while no agent may run, never that the case is being checked (#7417)", () => {
    card({ ...HELD, context: { ...ITEM.context, ai_off: true } });
    const line = screen.getByTestId("work-item-decision-still-waiting");
    expect(line).toHaveTextContent("No agent can check the case again while AI is not available on this platform.");
    expect(line).toHaveTextContent("choose Dismiss as not relevant or another action");
    expect(line).not.toHaveTextContent("is being checked again");
    for (const reason of ["stale_evidence", "stale_target"]) {
      const off = heldAnswerToast(t, { answer_warning: reason, answer_warning_ai_off: true });
      expect(off?.description).toContain("No agent can check the case again");
      expect(heldAnswerToast(t, { answer_warning: reason })?.description).not.toContain("No agent");
    }
  });

  it("shows a held answer in the inbox, and keeps the options of a close that waits for its scope", () => {
    const held = { label: "Close as not relevant", answered_by: "Ada", answered_at: AT, joined: 1 };
    const row = { question: "Close?", kind: "work_item", ask: {}, held_answer: { ...held, reason: "stale_target" } };
    expect(waitingDecisionView(row as unknown as WaitingDecision, t).answered).toMatchObject({ held: true, by: "Ada" });
    expect(waitingDecisionView({ ...row, held_answer: null } as unknown as WaitingDecision, t).answered).toBeNull();
    expect(heldAnswered(t, { ...held, reason: "rescope_requested" })).toBeNull();
  });
});
