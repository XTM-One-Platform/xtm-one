// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";

import { DECISION_ROUTING_STEPS, parseFallback } from "./DecisionRoutingCard";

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
    expect(DECISION_ROUTING_STEPS[0]).toMatch(/^The case owner/);
    expect(DECISION_ROUTING_STEPS[3]).toMatch(/CTEM Operators/);
  });
});
