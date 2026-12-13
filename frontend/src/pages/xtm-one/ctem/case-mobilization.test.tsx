// The Remediation flow of a case page (#2061, one flow since #5346): the steps Fix chosen, Ticket, Production
// change and Re-test; one push is one tile; the detection rules shown once, drafted in Fix chosen until a push
// deployed them, then in Production change with their id and state; never a tool name; the four catalogs.
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import type { CtemCaseDetectionRule, CtemCaseEvent, CtemCaseTicket } from "@/hooks/api/useCtemCasesApi";
import en from "@/i18n/lang/en.json";
import es from "@/i18n/lang/es.json";
import fr from "@/i18n/lang/fr.json";
import ja from "@/i18n/lang/ja.json";
import { renderWithProviders } from "@/testing/providers";

import { CaseMobilization } from "./CaseMobilization";
import { CASE_EVENT_LABEL } from "./case-events";
import {
  APPLIED_CHANGE_KIND_LABEL,
  MOBILIZATION_MODE_LABEL,
  appliedChangeKindLabel,
  appliedChanges,
  deployedRules,
  draftedOnly,
  humanRevert,
  idsInWords,
  mobilizationMode,
} from "./case-mobilization";

function change(overrides: Partial<CtemCaseEvent> = {}): CtemCaseEvent {
  return {
    at: "2026-11-25T09:00:00Z",
    actor: "agent-1",
    kind: "applied_change",
    issue: null,
    from: "Microsoft Defender",
    to: "ioc_prevention",
    reason: "3 IPv4 indicators, action Block, all devices, expire in 30 days",
    evidence: JSON.stringify({ ids: ["ind-1", "ind-2", "ind-3"], rollback: "Delete the three indicators" }),
    ...overrides,
  };
}

const TICKET: CtemCaseTicket = { integration: "i1", key: "SEC-12", url: null, status: "open", at: "2026-11-25T08:00:00Z" };

function rule(technique: string): CtemCaseDetectionRule {
  return { key: `gap-${technique}`, filename: `${technique}.sigma`, language: "yaml", text: "title: r", technique, root_cause: null, proposed_at: null, outcome: null };
}

const RULES = [rule("T1070.004"), rule("T1486"), rule("T1133"), rule("T1110.004")];
const IDS = ["717", "718", "719", "720"];

/** The same push recorded twice: the coordinator's record and the integration's own write. */
const COORDINATOR = change({
  at: "2026-12-12T08:25:00Z",
  from: "Microsoft Defender XDR (Remediation Coordinator)",
  to: "detection_rule",
  reason:
    "Four custom detections, all onboarded Windows devices, enabled, hourly, alert only, 0 response actions: 717 T1486 encryption (high), 718 T1133 RDP recon (low), 719 T1110.004 loopback logon failures (medium), 720 T1070.004 DRM cleanup (medium). Read back by Defender at 2026-12-12 08:22 UTC.",
  evidence: JSON.stringify({ ids: IDS, rollback: "update_defender_detection_rule enabled=false, or delete_defender_detection_rule, on each of rule ids 717, 718, 719, 720" }),
});
const CONNECTOR = change({
  at: "2026-12-12T08:24:00Z",
  from: "Microsoft Defender XDR (defender) custom detection rules",
  to: "detection_rule",
  reason: "4 custom detection rules, ALERT ONLY: 717 T1486 PowerShell mass extension rename (high); 720 T1070.004 DRM cleanup (medium); 718 T1133 RDP recon building block (low); 719 T1110.004 loopback logon failures (medium).",
  evidence: JSON.stringify({ ids: ["717", "720", "718", "719"], rollback: "Per rule: update_defender_detection_rule rule_id=<id> enabled=false" }),
});

describe("case Remediation flow (#2061, #5346)", () => {
  it("reads every applied change from the history, newest first, with its ids and rollback", () => {
    const older = change({ at: "2026-11-24T09:00:00Z", to: "detection_rule", reason: "Sigma rule as a SIEM query", evidence: JSON.stringify({ ids: ["r-9"], rollback: "Disable the rule" }) });
    const read = appliedChanges([older, change(), { ...change(), kind: "note" }]);
    expect(read.map((c) => c.kind)).toEqual(["ioc_prevention", "detection_rule"]);
    expect(read[0]).toMatchObject({ integration: "Microsoft Defender", ids: ["ind-1", "ind-2", "ind-3"], rollback: "Delete the three indicators" });
  });

  it("reads evidence that is not the JSON object as no ids and no rollback, an unknown kind as none", () => {
    const [read] = appliedChanges([change({ evidence: "not json", to: "teleport" })]);
    expect(read).toMatchObject({ kind: null, ids: [], rollback: "" });
  });

  it("makes one change of two records of the same push, keyed on the kind and the returned ids (#5346)", () => {
    const read = appliedChanges([CONNECTOR, COORDINATOR]);
    expect(read).toHaveLength(1);
    expect(read[0].integration).toBe("Microsoft Defender XDR (Remediation Coordinator)");
    // Two pushes of other ids stay two changes.
    expect(appliedChanges([COORDINATOR, change({ to: "detection_rule", evidence: JSON.stringify({ ids: ["900"] }) })])).toHaveLength(2);
  });

  it("names the kind of an applied change for the History Action text and its CSV (UX round 1 on #2076, B1)", () => {
    expect(appliedChangeKindLabel(change())).toBe("Indicators blocked");
    expect(appliedChangeKindLabel(change({ to: "detection_rule" }))).toBe("Detection rule deployed");
    expect(appliedChangeKindLabel(change({ to: "teleport" }))).toBeNull();
    expect(appliedChangeKindLabel({ kind: "note", to: "ioc_prevention" })).toBeNull();
  });

  it("names the mode from the tickets and the applied changes", () => {
    const changes = appliedChanges([change()]);
    expect(mobilizationMode([], undefined)).toBeNull();
    expect(mobilizationMode([], [TICKET])).toBe("ticket");
    expect(mobilizationMode(changes, [])).toBe("applied_change");
    expect(mobilizationMode(changes, [TICKET])).toBe("both");
  });

  it("reads each deployed rule's technique and severity from the push and finds its drafted rule", () => {
    const [push] = appliedChanges([COORDINATOR]);
    const deployed = deployedRules(push, RULES);
    expect(deployed.map((d) => [d.id, d.technique, d.severity, d.rule?.filename])).toEqual([
      ["717", "T1486", "high", "T1486.sigma"],
      ["718", "T1133", "low", "T1133.sigma"],
      ["719", "T1110.004", "medium", "T1110.004.sigma"],
      ["720", "T1070.004", "medium", "T1070.004.sigma"],
    ]);
    expect(draftedOnly(RULES, deployed)).toEqual([]);
    expect(draftedOnly(RULES, []).map((r) => r.filename)).toHaveLength(4);
  });

  it("matches a drafted rule whose technique carries its name, and lists the rules in id order (UX R1 B1, A1)", () => {
    const named = [
      { ...rule("T1486"), technique: "T1486 Data Encrypted for Impact" },
      { ...rule("T1133"), technique: "T1133 External Remote Services" },
      { ...rule("T1110.004"), technique: "t1110.004 Credential Stuffing" },
      { ...rule("T1070.004"), technique: null },
    ];
    const [push] = appliedChanges([CONNECTOR]);
    const deployed = deployedRules(push, named);
    expect(deployed.map((d) => [d.id, d.rule?.filename])).toEqual([
      ["717", "T1486.sigma"],
      ["718", "T1133.sigma"],
      ["719", "T1110.004.sigma"],
      ["720", "T1070.004.sigma"],
    ]);
    expect(draftedOnly(named, deployed)).toEqual([]);
  });

  it("writes ids as a range and never draws a revert that names a tool", () => {
    expect(idsInWords(IDS)).toBe("717-720");
    expect(idsInWords(["a", "b"])).toBe("a, b");
    expect(humanRevert("update_defender_detection_rule enabled=false")).toBeNull();
    expect(humanRevert("Delete the three indicators")).toBe("Delete the three indicators");
  });

  it("shows drafted rules in Fix chosen while nothing was pushed (#5346)", () => {
    renderWithProviders(<MemoryRouter><CaseMobilization caseId="c1" history={[]} tickets={[]} rules={RULES} /></MemoryRouter>);
    expect(screen.getByTestId("ctem-case-flow-fix")).toHaveTextContent("Drafted");
    expect(screen.getAllByTestId("ctem-case-detection-rule")).toHaveLength(4);
    expect(screen.queryByTestId("ctem-case-flow-production")).toBeNull();
  });

  it("shows each pushed rule once, in Production change, with its id and state, and no drafted copy (#5346)", () => {
    renderWithProviders(<MemoryRouter><CaseMobilization caseId="c1" history={[COORDINATOR, CONNECTOR]} tickets={[TICKET]} rules={RULES} /></MemoryRouter>);
    expect(screen.queryByTestId("ctem-case-detection-rules")).toBeNull();
    expect(screen.getAllByTestId("ctem-case-applied-change")).toHaveLength(1);
    expect(screen.getAllByTestId("ctem-case-deployed-rule")).toHaveLength(4);
    expect(screen.getAllByTestId("ctem-case-detection-rule")).toHaveLength(4);
    expect(screen.getAllByTestId("ctem-case-deployed-rule-id").map((n) => n.textContent)).toEqual(["Rule 717", "Rule 718", "Rule 719", "Rule 720"]);
    expect(screen.getByTestId("ctem-case-flow-production")).toHaveTextContent("Alert only");
    expect(screen.getByTestId("ctem-case-applied-change-rollback")).toHaveTextContent("To undo: Disable or delete rules 717-720 in Microsoft Defender XDR");
    const page = screen.getByTestId("ctem-case-mobilization").textContent ?? "";
    expect(page).not.toMatch(/update_defender|delete_defender|Read back by|Pushed|Returned ids/);
    expect(screen.getByTestId("ctem-case-applied-change-integration")).toHaveTextContent("Microsoft Defender XDR");
  });

  it("orders the steps Ticket then Production change then Re-test", () => {
    const retest: CtemCaseEvent = { at: "2026-12-13T09:00:00Z", actor: "agent-1", kind: "retest_requested", issue: null, from: null, to: null, reason: null, evidence: null };
    renderWithProviders(<MemoryRouter><CaseMobilization caseId="c1" history={[COORDINATOR, retest]} tickets={[TICKET]} rules={RULES} /></MemoryRouter>);
    const steps = Array.from(screen.getByTestId("ctem-case-mobilization").querySelectorAll("[data-testid^='ctem-case-flow-']")).map((n) => n.getAttribute("data-testid"));
    expect(steps).toEqual(["ctem-case-flow-ticket", "ctem-case-flow-production", "ctem-case-flow-retest"]);
  });

  it("shows 8 ids then +N more on a push that is not rules", () => {
    const ids = Array.from({ length: 11 }, (_, i) => `id-${i}`);
    renderWithProviders(<MemoryRouter><CaseMobilization caseId="c1" history={[change({ evidence: JSON.stringify({ ids, rollback: "r" }) })]} tickets={[]} /></MemoryRouter>);
    expect(screen.getByTestId("ctem-case-applied-change-ids").querySelectorAll("code")).toHaveLength(8);
    expect(screen.getByTestId("ctem-case-applied-change-more")).toHaveTextContent("+3 more");
  });

  it("is left out of the page while no step has anything (#2786)", () => {
    renderWithProviders(<MemoryRouter><CaseMobilization caseId="c1" history={[]} tickets={[]} /></MemoryRouter>);
    expect(screen.queryByTestId("ctem-case-mobilization")).toBeNull();
  });

  it("shows the Ticket step as soon as a ticket is filed (#2786)", () => {
    renderWithProviders(<MemoryRouter><CaseMobilization caseId="c1" history={[]} tickets={[TICKET]} /></MemoryRouter>);
    expect(screen.getByTestId("ctem-case-flow-ticket")).toBeTruthy();
  });

  it("draws the flow in French", () => {
    renderWithProviders(<MemoryRouter><CaseMobilization caseId="c1" history={[change()]} tickets={[]} /></MemoryRouter>, { locale: "fr" });
    expect(screen.getByTestId("ctem-case-applied-change-kind")).toHaveTextContent("Indicateurs bloqués");
  });

  it("has every word of the flow in the four catalogs", () => {
    const keys = [
      ...Object.values(MOBILIZATION_MODE_LABEL),
      ...Object.values(APPLIED_CHANGE_KIND_LABEL),
      CASE_EVENT_LABEL.applied_change,
      "Remediation",
      "Fix chosen",
      "Ticket",
      "Production change",
      "Re-test",
      "Drafted",
      "Deployed rules",
      "Alert only",
      "Enabled",
      "Rule {id}",
      "Disable or delete rules {ids} in {system}",
      "To undo: {revert}",
      "Decision taken",
      "Applied changes",
      "+{count} more",
      "Medium severity",
    ];
    // A medium severity is no time horizon (UX R1 B2).
    expect([fr["Medium severity"], es["Medium severity"], ja["Medium severity"]]).toEqual(["Moyenne", "Media", "中"]);
    for (const catalog of [en, fr, es, ja] as Record<string, string>[])
      for (const key of keys) expect(catalog[key], `${key} is in every catalog`).toBeTruthy();
  });
});
