/**
 * What the Enterprise upsell says it unlocks - `yarn test`.
 *
 * Integration configuration and setup are Community Edition (#5155): the
 * upsell's unlock list (`UNLOCKS` in `enterprise-upsell.tsx`) must never name
 * integrations as an Enterprise feature again (UX round 1 B1 on #5158).
 */
import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";

// vitest runs from frontend/ (CI and `yarn test`), as enterprise-cta-guard.test.ts.
const SOURCE = readFileSync(join(process.cwd(), "src", "components", "ui", "enterprise-upsell.tsx"), "utf8");

function unlockLabels(): string[] {
  const block = SOURCE.match(/const UNLOCKS = \[([\s\S]*?)\] as const;/);
  expect(block, "UNLOCKS list found in enterprise-upsell.tsx").not.toBeNull();
  return [...(block?.[1] ?? "").matchAll(/label: "([^"]+)"/g)].map((m) => m[1]);
}

describe("Enterprise upsell unlock list", () => {
  it("never names integrations, which Community Edition configures and sets up", () => {
    const labels = unlockLabels();
    expect(labels.length).toBeGreaterThan(0);
    expect(labels.filter((label) => /integration/i.test(label))).toEqual([]);
  });
});
