// A decision's options leave the card the moment one is clicked (#5434, Sam 14 Dec 2026): from the click to the
// server's answer the card shows one line naming the answer sent, then the page shows it being applied; a refused
// or failed answer brings the options back with the error, so no decision is lost.
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";

const state = vi.hoisted(() => ({
  settle: null as null | { resolve: (v: unknown) => void; reject: (e: unknown) => void },
}));

vi.mock("@/hooks/api/useWorkItemApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useWorkItemApi")>()),
  useAnswerWorkItem: () => ({
    isPending: state.settle !== null,
    mutateAsync: () =>
      new Promise((resolve, reject) => {
        state.settle = { resolve, reject };
      }),
  }),
}));

const { WorkItemDecisionCard } = await import("./WorkItemDecisionCard");

afterEach(() => {
  cleanup();
  state.settle = null;
});

const ITEM = {
  id: "wi-1",
  title: "Remediation decision",
  status: "blocked",
  needs_human: true,
  is_company_managed: false,
  correlation_key: "ctem:other:c1",
  ask: {
    question: "How do we fix this flaw?",
    options: [
      { key: "A", label: "Add this flaw to the running Windows update" },
      { key: "B", label: "Open a separate Windows update ticket" },
    ],
  },
} as never;

function card(onAnswerSent = vi.fn()) {
  renderWithProviders(
    <MemoryRouter>
      <WorkItemDecisionCard item={ITEM} canAnswer inCase onAnswerSent={onAnswerSent} />
    </MemoryRouter>,
  );
  return onAnswerSent;
}

function clickOption(label: string) {
  fireEvent.click(screen.getByRole("button", { name: new RegExp(label) }));
}

describe("WorkItemDecisionCard while an answer is sent (#5434)", () => {
  it("replaces the options by one line naming the answer from the click, before the server answers", () => {
    const sent = card();
    clickOption("Add this flaw to the running Windows update");
    expect(screen.getByTestId("work-item-decision-sending")).toHaveTextContent(
      "Sending your answer: Add this flaw to the running Windows update.",
    );
    expect(screen.queryByRole("button", { name: /Open a separate Windows update ticket/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Add this flaw to the running Windows update/ })).toBeNull();
    expect(sent).not.toHaveBeenCalled();
  });

  it("hides Ask the agent while the answer travels, so no second answer can leave (UX r1 B1)", () => {
    card();
    expect(screen.getByTestId("work-item-ask-agent")).toBeInTheDocument();
    clickOption("Add this flaw to the running Windows update");
    expect(screen.queryByTestId("work-item-ask-agent")).toBeNull();
    expect(screen.queryByTestId("work-item-ask-agent-do")).toBeNull();
    expect(screen.queryByTestId("work-item-ask-agent-solved")).toBeNull();
  });

  it("hands the answer to the page once the server took it", async () => {
    const sent = card();
    clickOption("Open a separate Windows update ticket");
    await act(async () => state.settle!.resolve({}));
    expect(sent).toHaveBeenCalledWith({ option: "B", label: "Open a separate Windows update ticket" });
  });

  it("brings the options back when the answer fails", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    const sent = card();
    clickOption("Add this flaw to the running Windows update");
    await act(async () => state.settle!.reject(new Error("409 already answered")));
    expect(screen.queryByTestId("work-item-decision-sending")).toBeNull();
    expect(screen.getByRole("button", { name: /Open a separate Windows update ticket/ })).toBeInTheDocument();
    expect(screen.getByTestId("work-item-ask-agent")).toBeInTheDocument();
    expect(sent).not.toHaveBeenCalled();
  });
});
