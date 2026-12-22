// The case asset table fits its box at 1080 in every language (B1 of UX round 1 on #6353, S2 retest clause h of #6345:
// fr drew 803 px in a 796 px wrapper). Below 56rem of table the "No data" reason wraps under its badge and the Running
// version cell truncates at 9rem with the shared tooltip; at 56rem and wider the badge keeps one line and the cell a wider
// cap, so a device of many products never pushes the table past its box (#6477).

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
  it("lets the state badge put its 'No data' reason on a second line under 56rem of table", () => {
    const badge = stateBadge();
    expect(badge).toContain("flex-wrap");
    expect(badge).toContain("@4xl:flex-nowrap");
  });

  it("truncates the Running version at 9rem under 56rem of table, and at a wider cap above", () => {
    const running = column("running");
    expect(running).toContain("<TruncatedText");
    expect(running).toMatch(/min-w-0 max-w-\[9rem\] @4xl:max-w-\[\d+rem\] @7xl:max-w-\[\d+rem\]/);
    expect(running).not.toContain("max-w-none");
    expect(running).not.toContain("max-w-[12rem]");
  });
});
