// The case asset table fits its box at 1080 in every language (B1 of UX round 1 on #6353, S2 retest clause h of #6345:
// fr drew 803 px in a 796 px wrapper). The Running version cell truncates with the shared tooltip, at 9rem under 56rem of
// table and at a wider cap above, so a device of many products never pushes the table past its box, and the "No data"
// reason stays beside its badge: one asset is one line (#6477).

import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const source = readFileSync(join(process.cwd(), "src/pages/xtm-one/ctem/CaseAssetsCard.tsx"), "utf8");

/** The text of one column object of the table, from its key to the next column. */
function column(key: string): string {
  const start = source.indexOf(`key: "${key}"`);
  expect(start, `column ${key}`).toBeGreaterThan(-1);
  const next = source.indexOf("key: ", start + 5);
  return source.slice(start, next === -1 ? undefined : next);
}

/** The JSX of the state badge button. */
function stateBadge(): string {
  const start = source.indexOf("function StateBadge");
  expect(start).toBeGreaterThan(-1);
  return source.slice(start, source.indexOf("\n}\n", start));
}

describe("CaseAssetsCard table width", () => {
  it("keeps the state badge and its 'No data' reason on one line at every width (#6477)", () => {
    const badge = stateBadge();
    expect(badge).toContain("whitespace-nowrap");
    expect(badge).not.toContain("flex-wrap");
  });

  it("truncates the Running version at 9rem under 56rem of table, and at a wider cap above", () => {
    const running = column("running");
    expect(running).toContain("<TruncatedText");
    expect(running).toMatch(/min-w-0 max-w-\[9rem\] @4xl:max-w-\[14rem\]/);
    // French takes 1011 px for the other columns: the cap and those stay within the table at 80rem and 90rem.
    for (const [from, cap] of [
      [80, /@7xl:max-w-\[(\d+)rem\]/],
      [90, /@min-\[90rem\]:max-w-\[(\d+)rem\]/],
    ] as const) {
      expect(1011 + Number(running.match(cap)?.[1] ?? Infinity) * 16).toBeLessThanOrEqual(from * 16);
    }
    expect(running).not.toContain("max-w-none");
    expect(running).not.toContain("max-w-[12rem]");
  });
});
