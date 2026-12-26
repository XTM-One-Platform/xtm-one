// SPDX-License-Identifier: Apache-2.0

/**
 * Brackets around a translated phrase are part of the phrase: Japanese writes them full width with no space
 * before, so a pair typed in a component is wrong there (UX r1 B2 on #6710). Write
 * t_i18n("{sentence} (after SLA)", { sentence }) instead of `{sentence} ({t_i18n("after SLA")})`.
 */
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const FOLDER = join(__dirname);

/** Files written before the rule, with their count: a file that drops one lowers it here, nothing is added. */
const PENDING: Record<string, number> = { "CtemScoreTip.tsx": 1, "InventorySourcesCard.tsx": 1 };

const TYPED_BRACKETS = /[> ]\(\{[a-zA-Z0-9_.]+(?:\([^\n]*)?\}\)(?=<|\s*$)|\(\$\{t_i18n\(/gm;

const count = (source: string) => source.match(TYPED_BRACKETS)?.length ?? 0;

describe("brackets around a translated phrase", () => {
  it("sees both ways of typing them", () => {
    expect(count("<> ({afterSla})</>")).toBe(1);
    expect(count('<span>({t_i18n("after SLA")})</span>')).toBe(1);
    expect(count('` (${t_i18n("never merges")})`')).toBe(1);
    expect(count('t_i18n("{sentence} (after SLA)", { sentence })')).toBe(0);
    expect(count("rows.map((row) => ({ id: row.id }))")).toBe(0);
  });

  it("belongs to the catalog in every CTEM component", () => {
    const found = Object.fromEntries(
      readdirSync(FOLDER)
        .filter((name) => name.endsWith(".tsx") && !name.endsWith(".test.tsx"))
        .map((name) => [name, count(readFileSync(join(FOLDER, name), "utf8"))] as const)
        .filter(([, hits]) => hits > 0),
    );
    expect(found).toEqual(PENDING);
  });
});
