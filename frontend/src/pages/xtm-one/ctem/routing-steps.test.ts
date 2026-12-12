// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";

import caseRouting from "./CaseRoutingCard.tsx?raw";
import decisionRouting from "./DecisionRoutingCard.tsx?raw";

/**
 * One routing chain, one component (#5151, UX r1 B2 on #5195): the Case owner routing and the Decision routing cards
 * draw their steps through RoutingSteps, never a list of their own.
 */
describe("routing cards draw their chain through RoutingSteps", () => {
  for (const [name, source] of [
    ["CaseRoutingCard.tsx", caseRouting],
    ["DecisionRoutingCard.tsx", decisionRouting],
  ] as const) {
    it(`${name} renders no <ol> of its own`, () => {
      expect(source).toContain("<RoutingSteps");
      expect(source).not.toMatch(/<ol[\s>]/);
    });
  }
});
