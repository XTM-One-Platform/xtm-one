// SPDX-License-Identifier: Apache-2.0

/**
 * The case header never draws an id or an internal step of the loop (#5284) - `yarn test`.
 */
import { describe, expect, it } from "vitest";
import { DESTINATION_STATE_LABEL, DESTINATION_STATE_TONE } from "./loop/signals-configuration";
import { caseEvidenceReadSentence } from "./case-evidence-read";
import texts from "../../../../tests_e2e/fixtures/case-header-texts.json";
import { cleanHeaderText, headerFullText, headerText, shortenNameLists, VALUE_WORDS } from "./case-header-text";

const more = (count: number) => `and ${count} more`;
const UUID_RE = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
const t = (key: string, values?: Record<string, string | number>) =>
  Object.entries(values ?? {}).reduce((text, [k, v]) => text.replace(`{${k}}`, String(v)), key);

describe("cleanHeaderText", () => {
  it("drops a case id in brackets and the internal package lead", () => {
    expect(cleanHeaderText("CTEM threat package - APT28 against Filigran (case d5180942-4edf-4ae6-b992-552c967342e8)")).toBe(
      "APT28 against Filigran",
    );
  });
  it("drops a CTEM id-prefix lead", () => {
    expect(cleanHeaderText("CTEM e68b82dc: CVE-2026-124194 classic Outlook NTLM hash leak")).toBe("CVE-2026-124194 classic Outlook NTLM hash leak");
  });
  it("drops a bare UUID or hex id anywhere, keeps CVE ids and versions", () => {
    const out = cleanHeaderText("Rescore 4f3a9b21c0 on host 7d2e5c11-aaaa-bbbb-cccc-0123456789ab, CVE-2024-3400, nginx 1.25.3");
    expect(out).not.toMatch(UUID_RE);
    expect(out).not.toContain("4f3a9b21c0");
    expect(out).toContain("CVE-2024-3400");
    expect(out).toContain("1.25.3");
  });
  it("is empty for nothing", () => {
    expect(cleanHeaderText(null)).toBe("");
    expect(cleanHeaderText("  (case 7d2e5c11-aaaa-bbbb-cccc-0123456789ab) ")).toBe("");
  });
});

describe("shortenNameLists", () => {
  it("cuts a host list of more than three names", () => {
    expect(shortenNameLists("Re-read lapt-fili-0085, desktop-365p30m, lapt-fili-9260, newksurf in Defender", more)).toBe(
      "Re-read lapt-fili-0085, desktop-365p30m and 2 more in Defender",
    );
  });
  it("cuts a bracketed product list, names of several words included", () => {
    expect(
      shortenNameLists("none of the products (Rejetto HFS, Ivanti Connect Secure, Openfire, ManageEngine ADSelfService Plus, Log4j) runs", more),
    ).toBe("none of the products (Rejetto HFS, Ivanti Connect Secure and 3 more) runs");
  });
  it("keeps a short list", () => {
    expect(shortenNameLists("on a, b and c", more)).toBe("on a, b and c");
  });
});

describe("headerText", () => {
  it("is null for an internal step, so the line keeps its date alone", () => {
    expect(headerText("collect the task result and record it", more)).toBeNull();
  });

  it.each(texts.cases)("reads the shared list as the server does: $why (#6700)", ({ raw, text }) => {
    expect(headerFullText(raw)).toBe(text);
  });

  it("draws a text the server already cleaned as it is (#6700)", () => {
    for (const { text } of texts.cases) if (text !== null) expect(headerFullText(text)).toBe(text);
  });

  it("knows the same values as the server", () => {
    expect(VALUE_WORDS).toEqual(texts.values);
  });
});

describe("the agent read line through the guard", () => {
  it("never says an internal step; says the read in plain words", () => {
    const read = { what: "collect the task result", agent: "Threat Relevance Analyst", next_try_at: null, count: 1 };
    expect(caseEvidenceReadSentence(read, null, t)).toBe("Agent read by {agent}".replace("{agent}", "Threat Relevance Analyst"));
  });
});

describe("destination state tones (#5284)", () => {
  it("On is green, Off is grey, every state has a tone", () => {
    expect(DESTINATION_STATE_TONE.on).toBe("green");
    expect(DESTINATION_STATE_TONE.off).toBe("neutral");
    expect(Object.keys(DESTINATION_STATE_TONE).sort()).toEqual(Object.keys(DESTINATION_STATE_LABEL).sort());
  });
});
