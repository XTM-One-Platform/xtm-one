// An option answered by a typed value (#4794): its tile opens a required text field, and it is never sent without it.
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen } from "@testing-library/react";

import { DecisionCard } from "@/components/decisions/DecisionCard";
import { askOptions } from "@/components/work-items/WorkItemDecisionCard";
import { renderWithProviders } from "@/testing/providers";

afterEach(cleanup);

const t = ((key: string, values?: Record<string, string>) =>
  values ? Object.entries(values).reduce((s, [k, v]) => s.replace(`{${k}}`, v), key) : key) as never;

describe("an option that needs the typed value (#4794)", () => {
  it("maps needs_text to a required field worded from the option or the ask's text_label", () => {
    const [read, other] = askOptions(
      [
        { key: "read", label: "I read the version", needs_text: true },
        { key: "down", label: "Unreachable" },
      ],
      t,
    );
    expect(read.needsText).toBe("Type the value for “I read the version” (required)");
    expect(other.needsText).toBeUndefined();
    const [labelled] = askOptions([{ key: "read", label: "Read", needs_text: true }], t, "Type the version you read");
    expect(labelled.needsText).toBe("Type the version you read");
  });

  it("sends the option only with the value typed", () => {
    const onAnswer = vi.fn();
    renderWithProviders(
      <DecisionCard
        view={{
          question: "Which version runs there?",
          options: [{ key: "read", label: "I read the version", needsText: "Type the version you read" }],
        }}
        canAnswer
        onAnswer={onAnswer}
        testId="nt"
      />,
    );
    fireEvent.click(screen.getByTestId("nt-option"));
    const field = screen.getByTestId("nt-needs-text");
    expect(field).toBeRequired();
    const send = screen.getByTestId("nt-confirm-send");
    expect(send).toBeDisabled();
    fireEvent.change(field, { target: { value: "7.12.4" } });
    expect(send).toBeEnabled();
    fireEvent.click(send);
    expect(onAnswer).toHaveBeenCalledWith({ option: "read", text: "7.12.4" });
  });

  it("keeps Back in the card when the option label is long (UX r1 B1 of #4826)", () => {
    const label = "I read the running version on every in-scope endpoint and typed it below ".repeat(3).trim();
    renderWithProviders(
      <DecisionCard
        view={{ question: "Which version runs there?", options: [{ key: "read", label, needsText: "Type the version" }] }}
        canAnswer
        onAnswer={vi.fn()}
        testId="lg"
      />,
    );
    fireEvent.click(screen.getByTestId("lg-option"));
    const send = screen.getByTestId("lg-confirm-send");
    // The Send label keeps its full text (truncated on screen, whole in its tooltip), and Back stays in the card.
    expect(send).toHaveTextContent(`Confirm: ${label}`);
    expect(screen.getByRole("button", { name: "Back" })).toBeInTheDocument();
  });
});
