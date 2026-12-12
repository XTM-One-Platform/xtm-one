// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";

import { DECISION_FALLBACK_INFO, DECISION_ROUTING_STEPS, parseFallback } from "./DecisionRoutingCard";

describe("Decision routing card (#5151)", () => {
  it("reads a stored fallback as a person or a team, anything else as none", () => {
    const id = "00000000-0000-4000-8000-0000000000aa";
    expect(parseFallback(`user:${id}`)).toEqual({ kind: "user", id });
    expect(parseFallback(`group:${id.toUpperCase()}`)).toEqual({ kind: "group", id });
    expect(parseFallback("someone@example.com")).toBeNull();
    expect(parseFallback("")).toBeNull();
    expect(parseFallback(undefined)).toBeNull();
  });

  it("lists the four steps of the chain in order, the owner first and the CTEM Operators last", () => {
    expect(DECISION_ROUTING_STEPS).toHaveLength(4);
    // Each step has a name and a one-line source, as the Case owner routing card draws its steps (UX r1 B2 on #5195).
    expect(DECISION_ROUTING_STEPS.map((step) => step.name)).toEqual(["Case owner", "Owning team deciders", "Decision fallback", "CTEM Operators"]);
    expect(DECISION_ROUTING_STEPS[0].source).toMatch(/^The case owner/);
    expect(DECISION_ROUTING_STEPS[3].name).toBe("CTEM Operators");
  });

  it("explains the Decision fallback in its info bubble: what, an example, who reads it, when empty (UX r1 B3 on #5195)", () => {
    expect(DECISION_FALLBACK_INFO).toHaveLength(4);
    expect(DECISION_FALLBACK_INFO[1]).toMatch(/^Example: /);
    expect(DECISION_FALLBACK_INFO[2]).toMatch(/^Read by /);
    expect(DECISION_FALLBACK_INFO[3]).toMatch(/^Empty: the CTEM Operators decide/);
  });
});
