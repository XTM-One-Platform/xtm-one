// The path page's table fits its box at 1080 in every language (B4 of UX round 3 on #4753: fr drew 883 px in an
// 800 px box). The Source cell truncates its name with the shared tooltip instead of holding a nowrap width, and the
// Last finding column steps aside under 56rem of table, as the other CTEM tables' secondary columns do.

import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const source = readFileSync(join(process.cwd(), "src/pages/xtm-one/ctem/loop/SignalPathPage.tsx"), "utf8");

/** The text of one column object of the table, from its key to the next column. */
function column(key: string): string {
  const start = source.indexOf(`key: "${key}"`);
  expect(start, `column ${key}`).toBeGreaterThan(-1);
  const next = source.indexOf("key: ", start + 5);
  return source.slice(start, next === -1 ? undefined : next);
}

describe("SignalPathPage table width", () => {
  it("lets the Source column take the free width and truncate the name with the shared tooltip", () => {
    const name = column("name");
    expect(name).toContain("fill: true");
    expect(name).toContain("<TruncatedText text={addedSourceName(r)}");
    expect(name).not.toContain("whitespace-nowrap");
  });

  it("hides the Last finding column under 56rem of table", () => {
    expect(column("last_seen")).toMatch(/hideBelow: "4xl"/);
  });
});
