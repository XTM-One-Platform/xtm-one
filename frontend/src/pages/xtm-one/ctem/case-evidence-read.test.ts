/**
 * The agent read an open case waits on is said in plain words, never as a person or a decision (#4849) - `yarn test`.
 */
import { describe, expect, it } from "vitest";
import { caseEvidenceRead, caseEvidenceReadSentence } from "./case-evidence-read";

const READ = { what: "Defender hunting hits", agent: "Remediation Coordinator", next_try_at: "2026-12-11T09:15:00+00:00", count: 1 };
const t = (key: string, values?: Record<string, string | number>) =>
  Object.entries(values ?? {}).reduce((text, [k, v]) => text.replace(`{${k}}`, String(v)), `[${key}]`);

describe("caseEvidenceRead", () => {
  it("reads the agent wait of an open case", () => {
    expect(caseEvidenceRead({ state: "analyzing", evidence_read: READ })).toEqual(READ);
  });
  it("is null on a closed case, a case a person owes an answer, or with no read", () => {
    expect(caseEvidenceRead({ state: "resolved", evidence_read: READ })).toBeNull();
    expect(caseEvidenceRead({ state: "waiting_decision", evidence_read: READ })).toBeNull();
    expect(caseEvidenceRead({ state: "analyzing", evidence_read: null })).toBeNull();
    expect(caseEvidenceRead({ state: "analyzing" })).toBeNull();
  });
});

describe("caseEvidenceReadSentence", () => {
  it("names the read, the next try before the agent, so a cut card line keeps the date", () => {
    expect(caseEvidenceReadSentence(READ, "11 Dec, 09:15", t)).toBe(
      "[Agent read, next try 11 Dec, 09:15, Remediation Coordinator: Defender hunting hits]",
    );
  });
  it("drops what it does not know", () => {
    expect(caseEvidenceReadSentence({ ...READ, next_try_at: null }, null, t)).toBe("[Agent read by Remediation Coordinator: Defender hunting hits]");
    expect(caseEvidenceReadSentence({ ...READ, agent: null }, "11 Dec", t)).toBe("[Agent read, next try 11 Dec: Defender hunting hits]");
    expect(caseEvidenceReadSentence({ ...READ, agent: null }, null, t)).toBe("[Agent read: Defender hunting hits]");
  });
});
