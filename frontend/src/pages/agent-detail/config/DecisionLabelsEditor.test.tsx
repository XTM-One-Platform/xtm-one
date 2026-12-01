// A decision agent's labels editor on the General card: one row per label,
// "Add label" stops at 16, and the server's rules show as the user types.

import { useMemo, useState } from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import { DecisionLabelsEditor } from "./DecisionLabelsEditor";
import { decisionDraftErrors, type DecisionDraft } from "./decision-config";

function Harness({ initial }: { initial: DecisionDraft }) {
  const [draft, setDraft] = useState(initial);
  const errors = useMemo(() => decisionDraftErrors(draft), [draft]);
  return <DecisionLabelsEditor draft={draft} onChange={setDraft} errors={errors} />;
}

function draft(labels: string[], confidenceFloor = ""): DecisionDraft {
  return { choices: labels.map((label) => ({ label, description: "" })), confidenceFloor };
}

describe("DecisionLabelsEditor", () => {
  it("shows one row per label and adds a row", () => {
    renderWithProviders(<Harness initial={draft(["still_malicious", "not_confirmed"])} />);
    expect(screen.getByLabelText("Label 1")).toHaveValue("still_malicious");
    expect(screen.getByLabelText("Label 2")).toHaveValue("not_confirmed");
    fireEvent.click(screen.getByRole("button", { name: "Add label" }));
    expect(screen.getByLabelText("Label 3")).toHaveValue("");
    expect(screen.getByText("Every label needs a name.")).toBeInTheDocument();
  });

  it("removes a row and says when fewer than two labels are left", () => {
    renderWithProviders(<Harness initial={draft(["a", "b"])} />);
    fireEvent.click(screen.getByRole("button", { name: "Remove label 2" }));
    expect(screen.queryByLabelText("Label 2")).not.toBeInTheDocument();
    expect(screen.getByText("A decision agent decides between 2 and 16 labels.")).toBeInTheDocument();
  });

  it("disables Add label at 16 labels", () => {
    renderWithProviders(<Harness initial={draft(Array.from({ length: 16 }, (_, i) => `l${i}`))} />);
    expect(screen.getByRole("button", { name: "Add label" })).toBeDisabled();
  });

  it("refuses the reserved, duplicate and malformed labels with the server's words", () => {
    renderWithProviders(<Harness initial={draft(["a", "b"])} />);
    fireEvent.change(screen.getByLabelText("Label 1"), { target: { value: "uncertain" } });
    expect(screen.getByText("\"uncertain\" is the answer under the confidence floor: give the label another name.")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Label 1"), { target: { value: "b" } });
    expect(screen.getByText("Label \"b\" is declared twice.")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Label 1"), { target: { value: "two words" } });
    expect(screen.getByText(/Label "two words" is not valid/)).toBeInTheDocument();
  });

  it("refuses a confidence floor outside 0..1", () => {
    renderWithProviders(<Harness initial={draft(["a", "b"])} />);
    const floor = screen.getByRole("spinbutton", { name: "Confidence floor" });
    fireEvent.change(floor, { target: { value: "1.5" } });
    expect(screen.getByText("The confidence floor is a number between 0 and 1.")).toBeInTheDocument();
    fireEvent.change(floor, { target: { value: "0.8" } });
    expect(screen.queryByText("The confidence floor is a number between 0 and 1.")).not.toBeInTheDocument();
  });
});
