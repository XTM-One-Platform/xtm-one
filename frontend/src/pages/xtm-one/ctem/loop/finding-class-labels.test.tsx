// SPDX-License-Identifier: Apache-2.0
// #4557 UX r1: the OpenAEV finding class gate is drawn in words. Every policy rule the scope gate
// appends to `policy_checks` has a label (B1, never a raw rule key), the finding_class check reads
// "Note, not a weakness" (never "note < weakness"), and a note's OpenAEV output type is translated (B2).

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { screen, within } from "@testing-library/react";

import type { CtemSignal } from "@/hooks/api/useCtemSignalsApi";
import { renderWithProviders } from "@/testing/providers";
import { decisionSentence, findingClassLabel, findingTypeLabel, policyRuleLabel } from "./DecisionReason";
import { PolicyFunnel } from "./PolicyFunnel";

const t = (id: string, values?: Record<string, string | number>) =>
  id.replace(/\{(\w+)\}/g, (_, k: string) => String(values?.[k] ?? `{${k}}`));

const GATE = resolve(process.cwd(), "../backend/app/services/ctem/scoping/scope_gate.py");

describe("OpenAEV finding class in words (#4557 UX r1)", () => {
  it("labels every rule the scope gate appends to policy_checks", () => {
    const source = readFileSync(GATE, "utf8");
    const rules = new Set([...source.matchAll(/"rule":\s*"([a-z_]+)"/g)].map((m) => m[1]));
    // The CVSS and EPSS checks name their rule through a loop variable.
    for (const m of source.matchAll(/\(\("(\w+_min)", "\w+", policy\.\w+\), \("(\w+_min)"/g)) {
      rules.add(m[1]);
      rules.add(m[2]);
    }
    expect(rules.has("finding_class")).toBe(true);
    expect(rules.has("cvss_min")).toBe(true);
    const unlabelled = [...rules].filter((rule) => policyRuleLabel(rule, t) === rule);
    expect(unlabelled).toEqual([]);
  });

  it("draws the finding class in words, never as a level comparison", async () => {
    const decision = {
      outcome: "watchlist",
      reason_code: "finding_note",
      reason_params: { type: "text" },
      policy_checks: [{ rule: "finding_class", value: "note", threshold: "weakness", passed: false }],
    } as unknown as CtemSignal["decision"];
    renderWithProviders(<PolicyFunnel state="watchlist" decision={decision} />);
    const step = within(await screen.findByTestId("ctem-policy-funnel")).getAllByRole("listitem")[0];
    expect(step).toHaveTextContent("OpenAEV finding type");
    expect(step).toHaveTextContent("Note, not a weakness");
    expect(step).not.toHaveTextContent("<");
    expect(step).not.toHaveTextContent("finding_class");
  });

  // UX r2 B1: only a note is "not a weakness"; an unread finding's check did not run, never "Failed".
  it.each([
    ["passive", "Passive observation", "Failed"],
    ["orphan", "Linked to nothing", "Failed"],
    ["unlinked", "Host to review", "Failed"],
    ["unread", "Finding not read yet", "Not checked"],
  ])("draws the %s class alone, never 'not a weakness'", async (value, label, status) => {
    const decision = {
      outcome: "watchlist",
      reason_code: `finding_${value}`,
      policy_checks: [{ rule: "finding_class", value, threshold: "weakness", passed: false }],
    } as unknown as CtemSignal["decision"];
    renderWithProviders(<PolicyFunnel state="watchlist" decision={decision} />);
    const step = within(await screen.findByTestId("ctem-policy-funnel")).getAllByRole("listitem")[0];
    expect(within(step).getByTestId("ctem-policy-funnel-value")).toHaveTextContent(new RegExp(`^${label}$`));
    expect(step).not.toHaveTextContent("not a weakness");
    expect(step).toHaveTextContent(status);
    if (value === "unread") {
      expect(step).not.toHaveTextContent("Failed");
      expect(step).toHaveAttribute("data-passed", "not-run");
    }
  });

  it("names every class and translates the note's output type", () => {
    for (const [value, label] of [
      ["note", "Note"],
      ["passive", "Passive observation"],
      ["orphan", "Linked to nothing"],
      ["unlinked", "Host to review"],
      ["unread", "Finding not read yet"],
      ["weakness", "Weakness"],
    ]) {
      expect(findingClassLabel(value, t)).toBe(label);
    }
    expect(findingTypeLabel("portscan", t)).toBe("Port scan");
    expect(findingTypeLabel("TEXT", t)).toBe("Text");
    expect(findingTypeLabel("expectation_signature", t)).toBe("Other output");
    const fr: Record<string, string> = { Text: "Texte", "OpenAEV note ({type}): context, not a weakness": "Note OpenAEV ({type}) : contexte" };
    const tFr = (id: string, values?: Record<string, string | number>) => t(fr[id] ?? id, values);
    const decision = { outcome: "watchlist", reason_code: "finding_note", reason_params: { type: "text" } } as CtemSignal["decision"];
    expect(decisionSentence(decision, tFr)).toBe("Note OpenAEV (Texte) : contexte");
  });
});
