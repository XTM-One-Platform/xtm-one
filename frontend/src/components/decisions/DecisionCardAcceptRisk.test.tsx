// Accepting the risk on a CTEM remediation decision card (#5174): a reason and a review date, never sent without both.
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen } from "@testing-library/react";

import { DecisionCard } from "@/components/decisions/DecisionCard";
import { acceptanceRefusal, askOptions } from "@/components/work-items/WorkItemDecisionCard";
import { acceptanceEndOfDay, acceptanceMaxDay, acceptsRisk } from "@/pages/xtm-one/ctem/case-acceptance";
import { renderWithProviders } from "@/testing/providers";

afterEach(cleanup);

const t = ((key: string, values?: Record<string, string>) =>
  values ? Object.entries(values).reduce((s, [k, v]) => s.replace(`{${k}}`, v), key) : key) as never;

const OPTIONS = [
  { key: "approve", label: "Approve the remediation" },
  { key: "accept_risk", label: "Accept the risk" },
];

describe("the accept-risk option of a remediation decision (#5174)", () => {
  it("asks a reason and a review date on a remediation decision only", () => {
    const [approve, accept] = askOptions(OPTIONS, t, null, "ctem:remediation:5d0c2b7e");
    expect(approve.needsText).toBeUndefined();
    expect(approve.needsDate).toBeUndefined();
    expect(accept.needsText).toBe("Reason");
    expect(accept.needsDate).toMatchObject({ label: "Expires on", initial: acceptanceMaxDay(), max: acceptanceMaxDay() });
    const [, elsewhere] = askOptions(OPTIONS, t, null, "dev:other");
    expect(elsewhere.needsDate).toBeUndefined();
  });

  it("reads the accept option by its key or its label, as the backend does", () => {
    expect(acceptsRisk("accept_risk") && acceptsRisk("Accept-Risk") && acceptsRisk("keep", "Accept the risk: no change")).toBe(true);
    expect(acceptsRisk("approve", "Approve") || acceptsRisk("acceptance_test") || acceptsRisk(null)).toBe(false);
    expect(acceptanceEndOfDay("2027-01-31")).toBe("2027-01-31T23:59:59Z");
  });

  it("sends the option only with a reason and a day", () => {
    const onAnswer = vi.fn();
    const [, accept] = askOptions(OPTIONS, t, null, "ctem:remediation:5d0c2b7e");
    renderWithProviders(
      <DecisionCard view={{ question: "Remediate the exposure?", options: [accept] }} canAnswer onAnswer={onAnswer} testId="ar" />,
    );
    fireEvent.click(screen.getByTestId("ar-option"));
    expect(screen.getByTestId("ar-needs-date")).toBeInTheDocument();
    const send = screen.getByTestId("ar-confirm-send");
    // The day opens on today + 90; the reason is still missing.
    expect(send).toBeDisabled();
    fireEvent.change(screen.getByTestId("ar-needs-text"), { target: { value: "Compensating WAF rule" } });
    expect(send).toBeEnabled();
    fireEvent.click(send);
    expect(onAnswer).toHaveBeenCalledWith({ option: "accept_risk", text: "Compensating WAF rule", date: acceptanceMaxDay() });
  });

  it("marks both fields required, as the case page's Accept risk dialog does (UX r1 B1)", () => {
    const [, accept] = askOptions(OPTIONS, t, null, "ctem:remediation:5d0c2b7e");
    renderWithProviders(<DecisionCard view={{ question: "Remediate?", options: [accept] }} canAnswer onAnswer={vi.fn()} testId="rq" />);
    fireEvent.click(screen.getByTestId("rq-option"));
    expect(screen.getAllByLabelText("Required")).toHaveLength(2);
    expect(screen.getByText("The case returns to New on that day.")).toBeInTheDocument();
  });

  it("refuses a day past the latest one before the send (UX r1 B2)", () => {
    const onAnswer = vi.fn();
    const [, accept] = askOptions(OPTIONS, t, null, "ctem:remediation:5d0c2b7e");
    const late = { ...accept, needsDate: { ...accept.needsDate!, initial: "2999-04-30" } };
    renderWithProviders(<DecisionCard view={{ question: "Remediate?", options: [late] }} canAnswer onAnswer={onAnswer} testId="lt" />);
    fireEvent.click(screen.getByTestId("lt-option"));
    fireEvent.change(screen.getByTestId("lt-needs-text"), { target: { value: "Compensating WAF rule" } });
    expect(screen.getByText(/^Pick a day from /)).toBeInTheDocument();
    expect(screen.queryByText("The case returns to New on that day.")).not.toBeInTheDocument();
    expect(screen.getByTestId("lt-confirm-send")).toBeDisabled();
  });

  it("shows a refused answer's reason in the panel until a value changes (UX r1 B2)", () => {
    const seen = vi.fn();
    const [, accept] = askOptions(OPTIONS, t, null, "ctem:remediation:5d0c2b7e");
    renderWithProviders(
      <DecisionCard
        view={{ question: "Remediate?", options: [accept] }}
        canAnswer
        onAnswer={vi.fn()}
        answerError="The expiry date is past the latest day allowed. Pick an earlier day."
        onAnswerErrorSeen={seen}
        testId="rf"
      />,
    );
    fireEvent.click(screen.getByTestId("rf-option"));
    expect(screen.getByTestId("rf-refusal")).toHaveTextContent("past the latest day allowed");
    fireEvent.change(screen.getByTestId("rf-needs-text"), { target: { value: "Another reason" } });
    expect(seen).toHaveBeenCalled();
  });

  it("translates the server's acceptance refusals, and only those", () => {
    expect(acceptanceRefusal("the expiry date is at most 90 days away", t)).toBe(
      "The expiry date is past the latest day allowed. Pick an earlier day.",
    );
    expect(acceptanceRefusal("the expiry date must be in the future", t)).toBe("The expiry date must be after today.");
    expect(acceptanceRefusal("accepting the risk needs a reason", t)).toBe("Type the reason.");
    expect(acceptanceRefusal("accepting the risk needs a review date (the day the case returns to New)", t)).toBe("Pick the expiry date.");
    expect(acceptanceRefusal("Internal Server Error", t)).toBeNull();
  });
});
