// SPDX-License-Identifier: Apache-2.0

/**
 * The shared severity and integration chips of the CTEM surface (#5363, Sam 13 Dec 2026): a CTEM page never
 * draws a severity or an integration as a raw CaseFactChip (no tone, a generic network icon), it draws
 * CaseSeverityChip and CaseIntegrationChip. Read from the source, so a new page that regresses fails here.
 */
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { providerOfSystem } from "./integration-provider";

const ROOTS = ["src/pages/xtm-one/ctem", "src/pages/xtm-one"];

function sources(): { file: string; text: string }[] {
  const out: { file: string; text: string }[] = [];
  for (const root of ROOTS) {
    const dir = join(process.cwd(), root);
    for (const name of readdirSync(dir)) {
      if (!name.endsWith(".tsx") || name.endsWith(".test.tsx")) continue;
      if (root === "src/pages/xtm-one" && !name.startsWith("Ctem")) continue;
      out.push({ file: `${root}/${name}`, text: readFileSync(join(dir, name), "utf8") });
    }
  }
  return out;
}

/** Each `<CaseFactChip ...>...</CaseFactChip>` (or self-closed) of a source, its props and children. */
function factChips(text: string): string[] {
  return [...text.matchAll(/<CaseFactChip\b[\s\S]*?(?:\/>|<\/CaseFactChip>)/g)].map((m) => m[0]);
}

describe("CTEM shared chips (#5363)", () => {
  it("never draws a severity as a raw fact chip", () => {
    const offenders = sources().flatMap(({ file, text }) =>
      factChips(text)
        .filter((chip) => /severity|SEVERITY|\b(Critical|High|Medium severity|Low)\b/.test(chip))
        .map(() => file),
    );
    expect(offenders).toEqual([]);
  });

  it("never draws an integration as a raw fact chip with the generic network icon", () => {
    const offenders = sources().flatMap(({ file, text }) =>
      factChips(text)
        .filter((chip) => /icon="network"|integration|system/i.test(chip))
        .map(() => file),
    );
    expect(offenders).toEqual([]);
  });

  it("resolves a system name to its provider logo, longest name first, else null", () => {
    expect(providerOfSystem("Microsoft Defender XDR")).toBe("defender");
    expect(providerOfSystem("Microsoft Defender XDR (detection desk)")).toBe("defender");
    expect(providerOfSystem("defender")).toBe("defender");
    expect(providerOfSystem("Jira")).toBe("jira");
    expect(providerOfSystem("Some in-house tool")).toBeNull();
    expect(providerOfSystem("")).toBeNull();
  });
});
