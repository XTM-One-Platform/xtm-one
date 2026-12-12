// SPDX-License-Identifier: Apache-2.0

// The drafted detection rules of a case (#5194): one named chip per rule,
// each opening the artifact dialog with the rule's source, and the card left
// out of the page while no rule is drafted.

import { describe, expect, it } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseDetectionRule } from "@/hooks/api/useCtemCasesApi";
import { CaseDetectionRules } from "./CaseDetectionRules";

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
    renderWithProviders(<CaseDetectionRules rules={[]} />);
    expect(screen.queryByTestId("ctem-case-detection-rules")).toBeNull();
  });

  it("lists every rule by name and opens one in the artifact dialog", () => {
    renderWithProviders(
      <CaseDetectionRules rules={[rule({}), rule({ key: "h2:T1003:no_rule", filename: "T1003.kql", language: "kql", text: "SecurityEvent | take 1" })]} />,
    );
    const chips = screen.getAllByTestId("ctem-case-detection-rule");
    expect(chips.map((c) => c.textContent)).toEqual(["T1059.001.sigma", "T1003.kql"]);
    fireEvent.click(screen.getByRole("button", { name: "Open T1003.kql" }));
    const dialog = screen.getByTestId("artifact-dialog");
    expect(dialog.textContent).toContain("SecurityEvent");
    expect(screen.queryByTestId("artifact-placement")).toBeNull();
  });
});
