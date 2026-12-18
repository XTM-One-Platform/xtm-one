// SPDX-License-Identifier: Apache-2.0

/**
 * #6126 (UX round 1 on #6132): an edited accepted reason renders its previous words and the relaying
 * agent through the catalog, never the stored JSON or an agent id, and has its own history icon.
 */
import { describe, expect, it } from "vitest";
import type { CtemCaseEvent } from "@/hooks/api/useCtemCasesApi";
import { acceptedReasonFacts } from "./case-events";
import { caseEventIcon } from "./case-icons";

const t = (key: string, values?: Record<string, string | number>) =>
  Object.entries(values ?? {}).reduce((text, [k, v]) => text.replace(`{${k}}`, String(v)), `T:${key}`);

function event(evidence: string | null, extra: Partial<CtemCaseEvent> = {}): CtemCaseEvent {
  return { at: null, actor: "u", kind: "accepted_reason", issue: null, from: null, to: null, reason: "new", evidence, ...extra };
}

describe("acceptedReasonFacts (#6126)", () => {
  it("names the previous words through the catalog", () => {
    expect(acceptedReasonFacts(event('{"previous": "old words", "relayed_by": null}'), t)).toEqual(["T:Previous reason: old words"]);
  });

  it("names the relaying agent by name, never its id", () => {
    const facts = acceptedReasonFacts(event('{"previous": "old", "relayed_by": "a1b2"}', { relayed_by_name: "CTEM Loop" }), t);
    expect(facts).toEqual(["T:Previous reason: old", "T:Relayed by CTEM Loop"]);
    const hidden = acceptedReasonFacts(event('{"previous": "old", "relayed_by": "a1b2"}'), t) ?? [];
    expect(hidden.join(" ")).not.toContain("a1b2");
  });

  it("says when there was no previous reason, and ignores other kinds and unreadable evidence", () => {
    expect(acceptedReasonFacts(event('{"previous": null, "relayed_by": null}'), t)).toEqual(["T:No previous reason"]);
    expect(acceptedReasonFacts(event("not json"), t)).toBeNull();
    expect(acceptedReasonFacts({ ...event("{}"), kind: "note" }, t)).toBeNull();
  });

  it("has its own icon in the history", () => {
    expect(caseEventIcon("accepted_reason")).toBe("pencil");
  });
});
