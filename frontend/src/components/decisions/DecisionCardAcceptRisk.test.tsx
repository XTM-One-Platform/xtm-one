// Accepting the risk on a CTEM remediation decision card (#5174): a reason and a review date, never sent without both.
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen } from "@testing-library/react";

import { DecisionCard } from "@/components/decisions/DecisionCard";
import { askOptions } from "@/components/work-items/WorkItemDecisionCard";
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
});
