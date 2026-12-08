// SPDX-License-Identifier: Apache-2.0

import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { renderWithProviders } from "@/testing/providers";
import { CaseNextCheckLine, caseNextCheck } from "./case-next-check";

type Check = NonNullable<CtemCaseSummary["next_check"]>;

const check = (over: Partial<Check> = {}): Check => ({
  kind: "time",
  due_at: "2026-12-10T09:00:00Z",
  action: "read the next port scan results",
  after_sla: false,
  ...over,
});

describe("caseNextCheck (#4309)", () => {
  it("serves the armed reminder of an open case only", () => {
    expect(caseNextCheck({ state: "analyzing", next_check: check() })).toEqual(check());
    expect(caseNextCheck({ state: "remediating", next_check: check() })).toEqual(check());
    expect(caseNextCheck({ state: "resolved", next_check: check() })).toBeNull();
    expect(caseNextCheck({ state: "analyzing", next_check: null })).toBeNull();
    expect(caseNextCheck({ state: "analyzing" })).toBeNull();
  });
});

describe("CaseNextCheckLine (#4309)", () => {
  it("shows the date and the deferred step with a neutral tone before the SLA", () => {
    renderWithProviders(
        <>
        <CaseNextCheckLine c={{ state: "analyzing", next_check: check() }} />
        </>,
    );
    const line = screen.getByTestId("ctem-case-next-check");
    expect(line.textContent).toContain("Next check");
    expect(line.textContent).toContain("read the next port scan results");
    expect(line.getAttribute("data-after-sla")).toBe("false");
    expect(line.className).toContain("text-default-secondary");
  });

  it("reads in warning tone and says so when the check falls after the SLA due date", () => {
    renderWithProviders(
        <>
        <CaseNextCheckLine c={{ state: "analyzing", next_check: check({ after_sla: true }) }} />
        </>,
    );
    const line = screen.getByTestId("ctem-case-next-check");
    expect(line.getAttribute("data-after-sla")).toBe("true");
    expect(line.className).toContain("text-feedback-warning-primary");
    expect(line.textContent).toContain("(after the SLA due date)");
  });

  it("shows the date alone when the reminder names no step, and nothing on a case with no reminder", () => {
    const { container } = renderWithProviders(
        <>
        <CaseNextCheckLine c={{ state: "analyzing", next_check: check({ action: null }) }} />
        <CaseNextCheckLine c={{ state: "analyzing", next_check: null }} />
        </>,
    );
    const lines = container.querySelectorAll("[data-testid='ctem-case-next-check']");
    expect(lines).toHaveLength(1);
    expect(lines[0].textContent).toMatch(/^Next check [^:]*\d{2}:\d{2}( [AP]M)?$/);
  });
});
