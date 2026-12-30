// #2523: an Unmatched signal names the software the gate tried, so a reader sees why nothing matched.

import { describe, expect, it } from "vitest";

import type { CtemDecisionRecord } from "@/hooks/api/useCtemSignalsApi";
import { decisionInputs, decisionSentence, gateStep, listSummary, lookupRetry, nextStepSentence, signalStateLabel } from "./DecisionReason";

const t = (id: string) => id;

function decision(over: Partial<CtemDecisionRecord>): CtemDecisionRecord {
  return {
    outcome: "to_validate",
    reason_code: "subject_unresolved",
    reconcile: { assets: [], lenses: ["world"], software_refs: ["Ivanti Connect Secure", "Fortinet FortiOS"] },
    ...over,
  } as CtemDecisionRecord;
}

describe("Software tried", () => {
  it("lists the software references of an unmatched decision", () => {
    const row = decisionInputs(decision({}), t).find((input) => input.key === "software_tried");
    expect(row?.label).toBe("Software tried");
    expect(row?.value).toBe("Ivanti Connect Secure, Fortinet FortiOS");
  });

  it("is left out once the subject resolved", () => {
    const rows = decisionInputs(decision({ outcome: "confirmed", reason_code: "in_scope" }), t);
    expect(rows.some((input) => input.key === "software_tried")).toBe(false);
  });

  it("is left out when nothing was tried", () => {
    const rows = decisionInputs(decision({ reconcile: { assets: [], software_refs: [] } }), t);
    expect(rows.some((input) => input.key === "software_tried")).toBe(false);
  });

  // UX r1 B1 on #2533: a long list reads the count, the first 3 names and "+N more", every name kept for the tooltip.
  it("draws a list of more than 3 names as a counted summary of software", () => {
    const names = ["Ivanti Connect Secure", "Fortinet FortiOS", "Citrix NetScaler", "F5 BIG-IP", "Apache Struts", "Oracle WebLogic Server"];
    const row = decisionInputs(decision({ reconcile: { assets: [], software_refs: names } }), t).find((input) => input.key === "software_tried");
    expect(row?.names).toEqual(names);
    expect(row?.noun).toBe("software");
    const tr = (id: string, values?: Record<string, unknown>) => (id.startsWith("{total}") ? `${values?.total} software names: ${values?.names}` : `+${values?.count} more`);
    expect(listSummary(row?.names ?? [], "en", tr as never, false, "software")).toBe(
      "6 software names: Ivanti Connect Secure, Fortinet FortiOS, Citrix NetScaler, +3 more",
    );
  });

  // UX r1 B2 on #2533: a lookup that never read OpenCTI says so, never an absent row.
  it.each([
    ["no OpenCTI access", "Not read: no OpenCTI access"],
    ["OpenCTI did not answer", "Not read: OpenCTI did not answer"],
  ])("shows %s as a named value when nothing was tried", (lookup, expected) => {
    const rows = decisionInputs(decision({ reconcile: { assets: [], software_refs: [], threat_lookup: lookup } }), t);
    expect(rows.find((input) => input.key === "software_tried")?.value).toBe(expected);
  });

  it("reads cve_lookup the same way", () => {
    const rows = decisionInputs(decision({ reconcile: { assets: [], cve_lookup: "no OpenCTI access" } }), t);
    expect(rows.find((input) => input.key === "software_tried")?.value).toBe("Not read: no OpenCTI access");
  });

  it("names the missed read next to the names tried from the evidence", () => {
    const rows = decisionInputs(decision({ reconcile: { assets: [], software_refs: ["Zimbra"], threat_lookup: "OpenCTI did not answer" } }), t);
    expect(rows.find((input) => input.key === "software_tried")?.value).toBe("Zimbra");
    expect(rows.find((input) => input.key === "software_not_read")?.value).toBe("Not read: OpenCTI did not answer");
  });

  it("stays quiet when the read went through or the subject resolved", () => {
    const read = decisionInputs(decision({ reconcile: { assets: [], software_refs: [], threat_lookup: "read" } }), t);
    expect(read.some((input) => input.key === "software_tried" || input.key === "software_not_read")).toBe(false);
    const resolved = decisionInputs(decision({ outcome: "confirmed", reason_code: "in_scope", reconcile: { assets: [], threat_lookup: "no OpenCTI access" } }), t);
    expect(resolved.some((input) => input.key === "software_tried")).toBe(false);
  });

  // #2542: "not needed" and "not applicable" settle the decision, so no "Not read" row.
  it.each(["not needed", "not applicable"])("stays quiet on %s", (lookup) => {
    const rows = decisionInputs(decision({ reconcile: { assets: [], software_refs: [], threat_lookup: lookup, cve_lookup: lookup } }), t);
    expect(rows.some((input) => input.key === "software_tried" || input.key === "software_not_read")).toBe(false);
  });
});

// #2542: an Unmatched decision taken while OpenCTI did not answer is not final.
describe("Lookup retry", () => {
  it("reads a failed lookup as a retry, never a final Unmatched", () => {
    const record = decision({ incomplete: true, reconcile: { assets: [], threat_lookup: "OpenCTI did not answer" } });
    expect(lookupRetry(record)).toBe("scheduled");
    expect(decisionSentence(record, t)).toBe("OpenCTI software not read, will retry");
    expect(nextStepSentence(record, t)).toBe("Decided again once OpenCTI answers");
    // UX r1 B1 on #2548: the chip and the trace Decision say the state, not Unmatched.
    expect(signalStateLabel("to_validate", record)).toBe("Waiting for OpenCTI");
    expect(gateStep("scope", "stopped", "to_validate", record, t)?.decision).toBe("Waiting for OpenCTI");
  });

  // #7323: nobody can read OpenCTI: the row says so, whichever read lacked the account, never that OpenCTI is silent.
  it.each([
    { cve_lookup: "no reader" },
    { threat_lookup: "no OpenCTI access" },
    { cve_lookup: "read", fix_lookup: "no reader" },
    { cve_lookup: "not applicable", vulnerability_lookup: "no reader" },
  ])("says no account can read OpenCTI on %o", (reconcile) => {
    const record = decision({ incomplete: true, reconcile: { assets: [], ...reconcile } });
    expect(decisionSentence(record, t)).toBe("No OpenCTI account");
    expect(nextStepSentence(record, t)).toBe("Decided again once an account can read OpenCTI");
  });

  it("reads a signal decided without a connected OpenCTI as decided", () => {
    const record = decision({ incomplete: false, reconcile: { assets: [], cve_lookup: "not connected" } });
    expect(lookupRetry(record)).toBeNull();
    expect(decisionSentence(record, t)).not.toMatch(/OpenCTI/);
  });

  // #6237: retries never stop: a record an older build marked exhausted still reads as a retry, never a give-up.
  it("never says retries stopped, whatever the attempts", () => {
    const record = decision({ incomplete: true, lookup_attempts: 144, reconcile: { assets: [], cve_lookup: "OpenCTI did not answer" } });
    expect(lookupRetry(record)).toBe("scheduled");
    expect(decisionSentence(record, t)).toBe("OpenCTI software not read, will retry");
    expect(nextStepSentence(record, t)).toBe("Decided again once OpenCTI answers");
    expect(signalStateLabel("to_validate", record)).toBe("Waiting for OpenCTI");
  });

  // #6237: a new signal waiting for OpenCTI reads New and "Waiting for reconcile" (no reason yet), nothing more.
  it("reads a new signal waiting for OpenCTI as New, waiting for reconcile", () => {
    const record = { incomplete: true, waiting_for: "opencti", lookup_attempts: 3, reconcile: { cve_lookup: "OpenCTI did not answer" } } as unknown as CtemDecisionRecord;
    expect(lookupRetry(record)).toBeNull();
    expect(signalStateLabel("new", record)).toBe("New");
    expect(decisionSentence(record, t)).toBe("Waiting for reconcile");
  });

  it("reads a record of an older build from its failed lookup", () => {
    expect(lookupRetry(decision({ reconcile: { assets: [], threat_lookup: "OpenCTI did not answer", cve_lookup: null } }))).toBe("scheduled");
    expect(lookupRetry(decision({ reconcile: { assets: [], threat_lookup: null } }))).toBeNull();
  });

  it("leaves a complete decision as it reads", () => {
    const record = decision({ incomplete: false, reconcile: { assets: [], threat_lookup: "read" } });
    expect(lookupRetry(record)).toBeNull();
    expect(decisionSentence(record, t)).toBe("Not in your inventory");
    expect(signalStateLabel("to_validate", record)).toBe("Unmatched");
  });
});
