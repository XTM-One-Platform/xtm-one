// Accepting the risk on a CTEM remediation decision card (#5174): a reason and a review date, never sent without both.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen } from "@testing-library/react";

import { DecisionCard } from "@/components/decisions/DecisionCard";
import { endDatePassed } from "@/components/decisions/held-answer";
import { acceptanceRefusal, askOptions } from "@/components/work-items/WorkItemDecisionCard";
import { acceptanceDayPassed, acceptanceEndOfDay, acceptanceMaxDay, acceptsRisk, utcDayIn } from "@/pages/xtm-one/ctem/case-acceptance";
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
    expect(accept.needsDate).toMatchObject({ label: "Expires on", initial: acceptanceMaxDay() });
    // 90 days is the default, not a limit (#6744).
    expect(accept.needsDate?.max).toBeUndefined();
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
    const late = { ...accept, needsDate: { ...accept.needsDate!, initial: "2999-04-30", max: acceptanceMaxDay() } };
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

  // UX round 2 B1 of #7286: error-primary reads 3.77:1 on the light expanded row and 4.01:1 on the dark dialog.
  it("draws both refusal lines in the error tone that reads 4.5:1, never error-primary", () => {
    const source = readFileSync(resolve(process.cwd(), "src/components/decisions/DecisionCard.tsx"), "utf8");
    const refusals = source.split("\n").filter((line) => line.includes("-refusal`}"));
    expect(refusals).toHaveLength(2);
    for (const line of refusals) expect(line).toContain("text-feedback-error-tertiary");
    expect(source).not.toMatch(/(^|[\s:"])text-feedback-error-primary/);
  });

  it("opens on the end date the option carries, past 90 days, and sends it (#7270)", () => {
    const onAnswer = vi.fn();
    const until = utcDayIn(200);
    const [accept] = askOptions([{ ...OPTIONS[1], accepted_until: until }], t, null, "ctem:remediation:5d0c2b7e");
    renderWithProviders(<DecisionCard view={{ question: "Remediate?", options: [accept] }} canAnswer onAnswer={onAnswer} testId="fd" />);
    fireEvent.click(screen.getByTestId("fd-option"));
    fireEvent.change(screen.getByTestId("fd-needs-text"), { target: { value: "Compensating WAF rule" } });
    fireEvent.click(screen.getByTestId("fd-confirm-send"));
    expect(onAnswer).toHaveBeenCalledWith({ option: "accept_risk", text: "Compensating WAF rule", date: until });
  });

  it("asks a new day when the option's end date has passed (#7270)", () => {
    const [accept] = askOptions([{ ...OPTIONS[1], accepted_until: utcDayIn(-1) }], t, null, "ctem:remediation:5d0c2b7e");
    expect(accept.needsDate).toMatchObject({ initial: "", min: utcDayIn(1) });
    renderWithProviders(<DecisionCard view={{ question: "Remediate?", options: [accept] }} canAnswer onAnswer={vi.fn()} testId="pd" />);
    fireEvent.click(screen.getByTestId("pd-option"));
    fireEvent.change(screen.getByTestId("pd-needs-text"), { target: { value: "Compensating WAF rule" } });
    expect(screen.getByText("The end date on this decision has passed. Pick a new one.")).toBeInTheDocument();
    expect(screen.getByTestId("pd-confirm-send")).toBeDisabled();
    // Once a day is picked, the helper says what it does and no longer asks for one (UX r1 B2).
    const [year, month, date] = utcDayIn(30).split("-");
    const field = screen.getByLabelText(/^Expires on/);
    fireEvent.change(field, { target: { value: `${month}/${date}/${year}` } });
    fireEvent.blur(field);
    expect(screen.queryByText("The end date on this decision has passed. Pick a new one.")).not.toBeInTheDocument();
    expect(screen.getByText("The case returns to New on that day.")).toBeInTheDocument();
    expect(screen.getByTestId("pd-confirm-send")).toBeEnabled();
    // The same on another decision of a case; a date to come is sent as the option, with no field.
    const mobilize = (until: string) => askOptions([{ ...OPTIONS[1], accepted_until: until }], t, null, "ctem:mobilize:5d0c2b7e")[0];
    expect(mobilize(utcDayIn(-1)).needsDate).toMatchObject({ initial: "" });
    expect(mobilize(utcDayIn(5)).needsDate).toBeUndefined();
  });

  it("asks no day when the option has no end date, and says so (#7270)", () => {
    const [accept] = askOptions([{ ...OPTIONS[1], accepted_until: "none" }], t, null, "ctem:remediation:5d0c2b7e");
    expect(accept.needsDate).toBeUndefined();
    expect(accept.needsText).toBe("Reason");
    expect(accept.confirm).toBe("It never ends by itself: a person ends it.");
    expect(acceptanceDayPassed("none") || acceptanceDayPassed(null) || acceptanceDayPassed(utcDayIn(0))).toBe(false);
  });

  it("translates the server's acceptance refusals, and only those", () => {
    const passed = "the end date on this decision, 2026-12-01, has passed: nothing was accepted. Answer on the decision card with a new end date";
    expect(endDatePassed(passed)).toBe(true);
    expect(acceptanceRefusal(passed, t)).toBe("The end date on this decision has passed. Pick a new one.");
    expect(acceptanceRefusal("the expiry date is at most 90 days away", t)).toBe(
      "The expiry date is past the latest day allowed. Pick an earlier day.",
    );
    expect(acceptanceRefusal("the expiry date must be in the future", t)).toBe("The expiry date must be after today.");
    expect(acceptanceRefusal("accepting the risk needs a reason", t)).toBe("Type the reason.");
    expect(acceptanceRefusal("accepting the risk needs a review date (the day the case returns to New)", t)).toBe("Pick the expiry date.");
    expect(acceptanceRefusal("Internal Server Error", t)).toBeNull();
  });
});
