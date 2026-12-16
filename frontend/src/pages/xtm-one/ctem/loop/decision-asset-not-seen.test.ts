// #5777 UX r1 B1/B2: the asset_not_seen sentence names its source as the product names it, never
// the stored key, and its threshold carries its unit.
import { describe, expect, it } from "vitest";

import { decisionSentence } from "./DecisionReason";

/** A translator that fills the plain and plural params the way the catalog does in English. */
const t = (id: string, values: Record<string, string | number> = {}) =>
  id
    .replace(/\{(\w+), plural, one \{# (\w+)\} other \{# (\w+)\}\}/g, (_m, key: string, one: string, other: string) => {
      const n = Number(values[key]);
      return `${n} ${n === 1 ? one : other}`;
    })
    .replace(/\{(\w+)\}/g, (_m, key: string) => String(values[key] ?? `{${key}}`));

const record = (source: string | undefined) => {
  const reason_params: Record<string, string | number> = { asset: "LAPTOP-042", days: 31, stale_after_days: 14 };
  if (source !== undefined) reason_params.source = source;
  return { reason_code: "asset_not_seen", outcome: "discarded", reason_params };
};

describe("asset_not_seen sentence (#5777)", () => {
  it("names a known source by its integration name", () => {
    expect(decisionSentence(record("microsoft_intune"), t)).toBe(
      "Not relevant: LAPTOP-042 not seen by Microsoft Intune for 31 days (threshold 14 days)",
    );
  });

  it("never draws an unknown source key", () => {
    const sentence = decisionSentence(record("csv"), t);
    expect(sentence).toBe("Not relevant: LAPTOP-042 not seen by its inventory source for 31 days (threshold 14 days)");
    expect(sentence).not.toContain("csv");
  });

  it("has its own sentence for an empty source", () => {
    expect(decisionSentence(record(""), t)).toBe(
      "Not relevant: LAPTOP-042 not seen by any inventory source for 31 days (threshold 14 days)",
    );
    expect(decisionSentence(record(undefined), t)).toBe(
      "Not relevant: LAPTOP-042 not seen by any inventory source for 31 days (threshold 14 days)",
    );
  });
});
