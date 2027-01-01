// #5183: every `reason_code` the scope gate and the case loop write has its sentence in
// DecisionReason.tsx, so no signal falls back to "Reason not available in this version".
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

import { decisionSentence, nextStepSentence } from "./DecisionReason";
import { heldUntilRestored } from "./held-decision";

const t = (id: string) => id;
const UNKNOWN = "Reason not available in this version";

/** The reason codes the backend sources write: `code="x"`, `*_CODE = "x"`, `code = "x" if ... else "y"`, the tuple returns and the class map. */
function backendReasonCodes(...files: string[]): Set<string> {
  // vitest runs from frontend/: the backend services sit beside it.
  const source = files.map((file) => readFileSync(join(process.cwd(), "..", "backend", "app", "services", file), "utf8")).join("\n");
  const codes = new Set<string>();
  const patterns = [
    /\bcode="([a-z_]+)"/g,
    /^[A-Z_]+_CODE = "([a-z_]+)"/gm,
    /^\s+code = "([a-z_]+)" if .+ else "([a-z_]+)"/gm,
    // `_vulnerability_checks` returns (reason, code, params): the code line is followed by its params dict.
    /^\s+"([a-z_]+)",\n\s+\{/gm,
    /^\s+"[a-z]+": "(finding_[a-z_]+)",$/gm,
  ];
  for (const pattern of patterns) {
    for (const match of source.matchAll(pattern)) {
      for (const code of match.slice(1)) if (code) codes.add(code);
    }
  }
  return codes;
}

describe("reason codes of the loop (#5183)", () => {
  const gate = backendReasonCodes("ctem/scoping/scope_gate.py", "ctem/scoping/exposure_codes.py");
  const caseLoop = backendReasonCodes("ctem/scoping/admission.py", "ctem/cases/case_open.py");
  const acceptance = backendReasonCodes("ctem/risks/accepted_device.py");
  const person = backendReasonCodes("ctem/scoping/person_choice.py");
  const held = backendReasonCodes("ctem/scoping/dismissal_codes.py");

  it("reads the codes of both writers", () => {
    expect(gate).toContain("in_scope");
    expect(gate).toContain("dev_dependency");
    expect(gate).toContain("below_severity_floor");
    expect(gate).toContain("finding_note");
    expect(gate).toContain("pir_desk_hunt");
    expect(gate).toContain("pir_desk_hits_no_case");
    expect(gate).toContain("no_open_port");
    expect(caseLoop).toContain("joined_open_case");
    expect(caseLoop).toContain("upgrade_asset_not_running_product");
    expect(acceptance).toContain("accepted_same_devices");
    expect(person).toContain("opened_by_person");
    expect(person).toContain("joined_by_person");
    expect([...held].sort()).toEqual(["dismissed_by_user", "set_aside_by_platform"]);
  });

  it("has a sentence for every code the backend writes", () => {
    const missing = [...gate, ...caseLoop, ...acceptance, ...person, ...held].filter((code) => decisionSentence({ reason_code: code }, t) === UNKNOWN);
    expect(missing).toEqual([]);
  });

  it("reads every code only a restore lifts as held, and no other (#7548)", () => {
    for (const reason_code of held) {
      expect(heldUntilRestored({ reason_code })).toBe(true);
      expect(nextStepSentence({ reason_code, outcome: "discarded" }, t)).toBe("Restore it to send it through the loop again");
    }
    for (const decision of [null, undefined, {}, { reason_code: "subject_unresolved" }]) expect(heldUntilRestored(decision)).toBe(false);
  });

  it("says why the platform set a signal aside, never that someone dismissed it (#7548)", () => {
    const said = (why?: string) => decisionSentence({ reason_code: "set_aside_by_platform", outcome: "discarded", reason_params: why ? { why } : {} }, t);
    expect(said("case_closed")).toBe("Set aside by the platform: a person closed the coverage case of its cause with no action");
    expect(said("covered_by_inventory")).toBe("Set aside by the platform: your inventory holds the OS version from another source");
    expect(said("version_read")).toBe("Set aside by the platform: OpenCRQ now reads the OS version");
    for (const why of [undefined, "a later reason"]) expect(said(why)).toBe("Set aside by the platform");
  });

  it("tells a signal a person added to an open case from one whose case they opened (#7337)", () => {
    expect(decisionSentence({ reason_code: "opened_by_person" }, t)).toBe("Case opened by {by}: {reason}");
    expect(decisionSentence({ reason_code: "joined_by_person" }, t)).toBe("Added to an open case by {by}: {reason}");
  });

  it("says what PIR desk hits with no open case wait for", () => {
    expect(nextStepSentence({ reason_code: "pir_desk_hits_no_case", outcome: "to_validate" }, t)).toBe(
      "Joins the case of the threat once that case is open",
    );
  });

  it("says what opens a case for a silent computer whose case was closed (#7440)", () => {
    const record = { reason_code: "same_silence", outcome: "watchlist", reason_params: { case_id: "c1", resolved: "2026-12-01" } };
    expect(decisionSentence(record, t)).toBe("Not seen active since its case was closed");
    expect(nextStepSentence(record, t)).toBe("Becomes a case if it is seen active again, then goes silent");
  });

  it("states the CVSS and EPSS steps a settled not relevant key opens on (#5926 UX r1 B2)", () => {
    const seen: Record<string, unknown>[] = [];
    const tp = (id: string, values?: Record<string, unknown>) => {
      if (values) seen.push(values);
      return id;
    };
    const record = {
      reason_code: "settled_not_relevant",
      outcome: "watchlist",
      reason_params: { case_id: "c1", score: 32, bar: 50, resolved: "2026-12-01", cvss_step: 1.0, epss_step: 0.1 },
    };
    expect(nextStepSentence(record, tp)).toBe(
      "Becomes a case if it is known exploited, matches a PIR, is proven exploitable, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
    );
    expect(seen[seen.length - 1]).toMatchObject({ cvss_step: 1, epss_step: 0.1 });
  });

  it("says what opens a case for a flaw closed as not relevant, by what holds it (#6685)", () => {
    const step = (reason_code: string, known_exploited = 0) =>
      nextStepSentence({ reason_code, outcome: "watchlist", reason_params: { cvss_step: 1.0, epss_step: 0.1, known_exploited } }, t) ?? "";
    for (const code of ["not_relevant_same_devices", "not_relevant_several_cases"]) {
      expect(step(code)).toMatch(/reported on another device, is known exploited/);
      expect(step(code, 1)).toMatch(/reported on another device, matches a PIR/);
    }
    expect(step("settled_not_relevant")).not.toMatch(/another device/);
    expect(step("settled_not_relevant", 1)).toMatch(/or an affected version is verified on another device$/);
    expect(step("settled_not_relevant", 1)).not.toMatch(/known exploited/);
  });

  it("says what opens a case past a person's decision, by what holds it (#6703)", () => {
    const step = (reason_code: string, known_exploited = 0) =>
      nextStepSentence({ reason_code, outcome: "watchlist", reason_params: { until: "2027-06-30", known_exploited } }, t) ?? "";
    for (const code of ["decided_same_devices", "accepted_same_devices"]) {
      expect(decisionSentence({ reason_code: code }, t)).toMatch(/on the same devices/);
      expect(step(code)).toMatch(/reported on another device, is known exploited/);
      expect(step(code, 1)).toMatch(/reported on another device, matches a PIR/);
    }
    for (const code of ["decided_no_new_fact", "accepted_no_new_fact"]) {
      expect(step(code)).not.toMatch(/another device/);
      expect(step(code, 1)).not.toMatch(/known exploited/);
    }
    // The policy acceptance, and the acceptance of the signal's own device, hold until they end.
    expect(step("accepted_risk")).toBe("Becomes a case when the accepted risk ends on {until}");
  });

  it("writes whole sentences for an accepted risk with no end date (#6744 UX round 1 B2)", () => {
    for (const code of ["accepted_risk", "accepted_same_devices", "accepted_no_new_fact"]) {
      for (const known_exploited of [0, 1]) {
        const held = { reason_code: code, outcome: "watchlist", reason_params: { owner: "CISO", until: "", known_exploited } };
        expect(decisionSentence(held, t)).toMatch(/with no end date$/);
        expect(nextStepSentence(held, t)).toMatch(/^Becomes a case if /);
        for (const sentence of [decisionSentence(held, t), nextStepSentence(held, t)]) expect(sentence).not.toMatch(/until|ends on/);
      }
    }
    // The same facts as with a date: a flaw already known exploited, a device not compared.
    const step = (reason_code: string, known_exploited: number) =>
      nextStepSentence({ reason_code, outcome: "watchlist", reason_params: { until: "", known_exploited } }, t) ?? "";
    expect(step("accepted_same_devices", 1)).toMatch(/another device, matches a PIR/);
    expect(step("accepted_no_new_fact", 0)).toMatch(/is known exploited/);
    expect(step("accepted_no_new_fact", 1)).not.toMatch(/known exploited|another device/);
  });
});
