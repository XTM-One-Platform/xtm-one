// SPDX-License-Identifier: Apache-2.0

/** The list cell, the Kanban and case page line, the sort and the CSV draw one server reading (#7226). */
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { CtemCaseSummary, CtemCaseWaitsOn } from "@/hooks/api/useCtemCasesApi";
import { renderWithProviders } from "@/testing/providers";
import { CaseWaitsOnCell, CaseWaitsOnLine, caseWaitsOnCsv, caseWaitsOnSort } from "./case-waits-on";
import { caseLoopWait } from "./case-workers";

const AT = "2026-12-28T10:00:00Z";
const nobody = () => null;
const same = (key: string) => key;

function kase(waits_on: CtemCaseWaitsOn | null, over: Partial<CtemCaseSummary> = {}) {
  return { state: "remediating", waits_on, ...over } as CtemCaseSummary;
}

const wait = (kind: CtemCaseWaitsOn["kind"], over: Partial<CtemCaseWaitsOn> = {}): CtemCaseWaitsOn => ({ kind, facet: null, at: null, ...over });

describe("what an open case waits on (#7226)", () => {
  it.each([
    [wait("decision", { at: AT }), "A decision, since Dec 28", "Waits on a decision since"],
    [wait("loop", { at: AT }), "Loop at work", "Loop at work"],
    [wait("ticket", { ticket: "SEC-12", at: AT }), "Ticket SEC-12", "Waits on ticket SEC-12"],
    [wait("stalled", { at: AT }), "Nobody, since Dec 28", "Waits on nobody since"],
    [wait("none"), "No next check", "No next check"],
    [wait("unknown"), "Not known", "What it waits on is not known"],
  ])("draws %o in the list, on the card and on the page", (reading, cell, line) => {
    renderWithProviders(
      <>
        <CaseWaitsOnCell c={kase(reading)} ownerName={nobody} />
        <CaseWaitsOnLine c={kase(reading)} ownerName={nobody} />
      </>,
    );
    expect(screen.getByTestId("ctem-case-waits-on")).toHaveTextContent(cell);
    expect(screen.getByTestId("ctem-case-waits-on-line")).toHaveTextContent(line);
  });

  it("warns only when nobody will move the case", () => {
    for (const [kind, warns] of [["none", true], ["stalled", true], ["loop", false], ["ticket", false], ["unknown", false]] as const) {
      const { unmount } = renderWithProviders(<CaseWaitsOnCell c={kase(wait(kind, { at: AT }))} ownerName={nobody} />);
      expect(screen.getByTestId("ctem-case-waits-on").classList.contains("text-feedback-warning-primary")).toBe(warns);
      unmount();
    }
  });

  it("leaves an agent read and an armed reminder to their own lines, and a closed case empty", () => {
    renderWithProviders(
      <>
        <CaseWaitsOnLine c={kase(wait("read"))} ownerName={nobody} />
        <CaseWaitsOnLine c={kase(wait("check", { at: AT }))} ownerName={nobody} />
        <CaseWaitsOnLine c={kase(null, { state: "resolved" })} ownerName={nobody} />
        <CaseWaitsOnCell c={kase(null, { state: "resolved" })} ownerName={nobody} />
      </>,
    );
    expect(screen.queryByTestId("ctem-case-waits-on-line")).toBeNull();
    expect(screen.queryByTestId("ctem-case-waits-on")).toBeNull();
    expect(screen.getByText("-")).toBeInTheDocument();
  });

  it("sorts by the server's date and exports each reading", () => {
    expect(caseWaitsOnSort(kase(wait("check", { at: AT })))).toBe(AT);
    expect(caseWaitsOnSort(kase(wait("none")))).toBe("");
    expect(caseWaitsOnCsv(kase(wait("ticket", { ticket: "SEC-12" })), nobody, same)).toBe("ticket SEC-12");
    expect(caseWaitsOnCsv(kase(wait("loop")), nobody, same)).toBe("loop");
    expect(caseWaitsOnCsv(kase(wait("none")), nobody, same)).toBe("no next check");
    expect(caseWaitsOnCsv(kase(null), nobody, same)).toBe("");
  });

  it("says on the case page that a decision the viewer may not read is waited on, without a title or a link", () => {
    expect(caseLoopWait({ state: "remediating", gates: [], waitsOn: wait("decision", { at: AT }) })).toEqual({ kind: "decisions", count: 1, workItemId: null });
    expect(caseLoopWait({ state: "remediating", gates: [], waitsOn: wait("ticket") })).toEqual({ kind: "stage", state: "remediating" });
  });
});
