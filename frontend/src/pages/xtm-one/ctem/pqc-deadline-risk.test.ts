// A compliance deadline at risk on the case History and a gate's "Next step"
// (UX round 4 on #3981, B1): the stored `<requirement>:<status>` and reason read
// back as the requirement, at risk or overdue, the deadline and the endpoints.

import { describe, expect, it } from "vitest";

import {
  PQC_DEADLINE_RISK_LABELS,
  PQC_REQUIREMENT_DEADLINES,
  PQC_REQUIREMENT_LABELS,
  pqcDeadlineRiskFacts,
  pqcDeadlineRiskOf,
  pqcDeadlineRiskText,
} from "./pqc-compliance";

const say = (id: string, values?: Record<string, string | number>) =>
  Object.entries(values ?? {}).reduce(
    (text, [k, v]) =>
      text
        .replace(/\{count, plural, one \{# ([^}]*)\} other \{# ([^}]*)\}\}/, k === "count" ? `${v} ${v === 1 ? "$1" : "$2"}` : "$&")
        .replace(`{${k}}`, String(v)),
    id,
  );

describe("pqcDeadlineRiskOf", () => {
  it("reads the requirement, status, deadline and endpoints of the stored event", () => {
    const reason =
      "No ECDSA P-256 certificate authority in a presented chain (chrome-ecdsa-p256-ca), deadline 2027-03-15: at_risk, 99 days to the deadline, 3 endpoint(s) still owe it";
    expect(pqcDeadlineRiskOf({ kind: "deadline_risk", to: "chrome-ecdsa-p256-ca:at_risk", reason })).toEqual({
      requirement: "chrome-ecdsa-p256-ca",
      status: "at_risk",
      deadline: "2027-03-15",
      endpoints: 3,
    });
  });

  it("falls back to the catalog deadline and no count when the reason says neither", () => {
    expect(pqcDeadlineRiskOf({ kind: "deadline_risk", to: "nist-sp-800-52r2-tls:overdue", reason: null })).toEqual({
      requirement: "nist-sp-800-52r2-tls",
      status: "overdue",
      deadline: PQC_REQUIREMENT_DEADLINES["nist-sp-800-52r2-tls"],
      endpoints: null,
    });
  });

  it("gives nothing for another kind, an unknown requirement or status", () => {
    expect(pqcDeadlineRiskOf({ kind: "state", to: "chrome-ecdsa-p256-ca:at_risk" })).toBeNull();
    expect(pqcDeadlineRiskOf({ kind: "deadline_risk", to: "unknown:at_risk" })).toBeNull();
    expect(pqcDeadlineRiskOf({ kind: "deadline_risk", to: "chrome-ecdsa-p256-ca:ready" })).toBeNull();
    expect(pqcDeadlineRiskOf({ kind: "deadline_risk", to: null })).toBeNull();
  });

  it("names every requirement of the catalog with a deadline", () => {
    expect(Object.keys(PQC_REQUIREMENT_DEADLINES).sort()).toEqual(Object.keys(PQC_REQUIREMENT_LABELS).sort());
  });
});

describe("PQC_DEADLINE_RISK_LABELS", () => {
  it("labels an overdue deadline as overdue, never at risk (UX round 5 on #3981, B1)", () => {
    expect(PQC_DEADLINE_RISK_LABELS.overdue).toBe("Compliance deadline overdue");
    expect(PQC_DEADLINE_RISK_LABELS.at_risk).toBe("Compliance deadline at risk");
  });
});

describe("pqcDeadlineRiskText", () => {
  it("says the requirement, the deadline in the given format and the endpoints, without the status", () => {
    const text = pqcDeadlineRiskText(
      { requirement: "chrome-ecdsa-p256-ca", status: "overdue", deadline: "2027-03-15", endpoints: 1 },
      say,
      (iso) => `day ${iso}`,
    );
    expect(text).toBe("Chrome: no ECDSA P-256 certificate authority, day 2027-03-15, 1 endpoint");
  });

  it("leaves the endpoints out when the event does not carry them", () => {
    const text = pqcDeadlineRiskText(
      { requirement: "cnsa-2-0-web-cloud", status: "at_risk", deadline: "2033-12-31", endpoints: null },
      say,
      (iso) => iso,
    );
    expect(text).toBe("CNSA 2.0: quantum-resistant key exchange, 2033-12-31");
  });
});

describe("pqcDeadlineRiskFacts", () => {
  it("is the second line of a History row: the deadline and the endpoint count", () => {
    const risk = { requirement: "nist-sp-800-52r2-tls", status: "overdue", deadline: "2024-01-01", endpoints: 3 } as const;
    expect(pqcDeadlineRiskFacts(risk, say, (iso) => iso)).toBe("2024-01-01, 3 endpoints");
  });
});
