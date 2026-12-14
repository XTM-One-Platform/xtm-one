// SPDX-License-Identifier: Apache-2.0

// The drafted detection rules of a case (#5194; in the Fix chosen step since #5346): one named chip per rule,
// each opening the artifact dialog with the rule's source, and the card left
// out of the page while no rule is drafted.

import { describe, expect, it } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseDetectionRule } from "@/hooks/api/useCtemCasesApi";
import { CaseDraftedRules as CaseDetectionRules } from "./CaseDetectionRules";

function rule(over: Partial<CtemCaseDetectionRule>): CtemCaseDetectionRule {
  return {
    key: "h1:T1059.001:no_rule",
    filename: "T1059.001.sigma",
    language: "sigma",
    text: "title: encoded powershell\ndetection:\n  condition: selection",
    technique: "T1059.001",
    root_cause: "no_rule",
    proposed_at: "2026-12-12T10:00:00Z",
    outcome: null,
    ...over,
  };
}

describe("CaseDetectionRules", () => {
  it("is left out of the page while no rule is drafted", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseDetectionRules rules={[]} />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId("ctem-case-detection-rules")).toBeNull();
  });

  it("lists every rule by name and opens one in the artifact dialog", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseDetectionRules rules={[rule({}), rule({ key: "h2:T1003:no_rule", filename: "T1003.kql", language: "kql", text: "SecurityEvent | take 1" })]} />
      </MemoryRouter>,
    );
    const chips = screen.getAllByTestId("ctem-case-detection-rule");
    // #5363: a rule reads by what it detects (its own title), its file name only when it names none.
    expect(chips.map((c) => c.textContent)).toEqual(["encoded powershell", "T1003.kql"]);
    expect(screen.getByTestId("ctem-case-detection-rules")).toHaveTextContent("Drafted");
    fireEvent.click(screen.getByRole("button", { name: "Open T1003.kql" }));
    const dialog = screen.getByTestId("artifact-dialog");
    expect(dialog.textContent).toContain("SecurityEvent");
    expect(screen.queryByTestId("artifact-placement")).toBeNull();
    // Slice 9: the rule's dialog offers the Chat action.
    expect(screen.getByRole("button", { name: "Chat about T1003.kql" })).toBeTruthy();
  });

  it("keeps two drafted rules that share a title distinguishable, the suffix outside the cut (#5368, UX r1 B1 on #5370)", () => {
    const generic = "title: suspicious process\ndetection:\n  condition: selection";
    renderWithProviders(
      <MemoryRouter>
        <CaseDetectionRules
          rules={[
            // The backend's own file names: "<title> (<technique>).sigma", then " 2" on a second rule of the same pair.
            rule({ key: "h1:T1486:no_rule", filename: "suspicious process (T1486).sigma", technique: "T1486 Data Encrypted for Impact", text: generic }),
            rule({ key: "h2:T1003:no_rule", filename: "suspicious process (T1003).sigma", technique: "T1003", text: generic }),
            rule({ key: "h3:T1003:no_rule", filename: "suspicious process (T1003) 2.sigma", technique: "T1003", text: generic }),
            rule({}),
          ]}
        />
      </MemoryRouter>,
    );
    const chips = screen.getAllByTestId("ctem-case-detection-rule");
    // Title and technique: the technique tells them apart; both collide: an ordinal; a unique title is unchanged.
    expect(chips.map((c) => c.getAttribute("aria-label"))).toEqual([
      "Open suspicious process (T1486)",
      "Open suspicious process (T1003, 1)",
      "Open suspicious process (T1003, 2)",
      "Open encoded powershell",
    ]);
    // The suffix is its own span that never shrinks; only the title is cut (with its tooltip).
    const suffixes = chips.map((c) => c.querySelector("[data-testid='ctem-case-detection-rule-suffix']"));
    expect(suffixes.map((s) => s?.textContent ?? null)).toEqual(["(T1486)", "(T1003, 1)", "(T1003, 2)", null]);
    // The suffix sits beside the cut title, its sibling, never inside the title's truncated box.
    for (const suffix of suffixes.slice(0, 3)) {
      const title = suffix?.previousElementSibling;
      expect(title?.textContent).toBe("suspicious process");
      expect(title?.contains(suffix ?? null)).toBe(false);
    }
    // No chip falls back to the file name, which repeats the title and would be cut with it.
    for (const chip of chips) expect(chip.textContent).not.toContain(".sigma");
  });

  it("reads the suffix's brackets and comma from the locale's catalog (UX r2 B1 on #5370)", () => {
    const generic = "title: suspicious process\ndetection:\n  condition: selection";
    renderWithProviders(
      <MemoryRouter>
        <CaseDetectionRules
          rules={[
            rule({ key: "h1:T1486:no_rule", filename: "a.sigma", technique: "T1486", text: generic }),
            rule({ key: "h2:T1003:no_rule", filename: "b.sigma", technique: "T1003", text: generic }),
            rule({ key: "h3:T1003:no_rule", filename: "c.sigma", technique: "T1003", text: generic }),
            rule({ key: "h4:none:no_rule", filename: "d.sigma", technique: "", text: generic }),
            rule({ key: "h5:none:no_rule", filename: "e.sigma", technique: "", text: generic }),
          ]}
        />
      </MemoryRouter>,
      { locale: "ja" },
    );
    const chips = screen.getAllByTestId("ctem-case-detection-rule");
    const suffixes = chips.map((c) => c.querySelector("[data-testid='ctem-case-detection-rule-suffix']")?.textContent ?? null);
    expect(suffixes).toEqual(["（T1486）", "（T1003、1）", "（T1003、2）", "（1）", "（2）"]);
    expect(chips[1].getAttribute("aria-label")).toBe("suspicious process（T1003、1） を開く");
  });
});
