import { describe, expect, it } from "vitest";

import { WAITING_LABEL_MAX_CHARS, plainWaitingLabel } from "./waiting-label";

// The text an agent wrote on a CTEM gate item, seen on a home dashboard (#6243).
const SEEN =
  "Gate ctem.validation.non_readonly for CTEM case 2fdb6f0f-fbaf-4a80-9ab7-e7407b4f3940. " +
  "Scenario 3fc7246b-...; injects 2ae858ea-... (Nmap TCP connect, OpenAEV assets 0d6d6af3-... + " +
  "control cb0e9f51-...) and 41a8cbe6-... (Nuclei panel scan). Sibling cases a43fef072-... and " +
  "c8479871b-... closed not exposed 18 Dec 2026. Run a390ef58-...";

const ID_LIKE = /[0-9a-f]{7,}|[0-9a-f]{8}-|\b\w+\.\w+_\w+|\b[a-z]+:[a-z0-9-]+/;

describe("plainWaitingLabel", () => {
  it("keeps no id, gate key or run id of the text seen on the home dashboard, on one capped line", () => {
    const out = plainWaitingLabel(SEEN);
    expect(out).not.toBeNull();
    expect(out).not.toMatch(ID_LIKE);
    expect(out).not.toContain("\n");
    expect(out!.length).toBeLessThanOrEqual(WAITING_LABEL_MAX_CHARS);
    expect(out!.startsWith("Gate for CTEM case.")).toBe(true);
  });

  it.each([
    ["Pick a tier", "Pick a tier"],
    ["Approve the scan of 12 assets on the DMZ?", "Approve the scan of 12 assets on the DMZ?"],
    ["Approve the 2026 budget", "Approve the 2026 budget"],
    ["Approve the 1500000 EUR payment?", "Approve the 1500000 EUR payment?"],
    ["Renew before 20261218", "Renew before 20261218"],
    ["Check commit ff4fdda8 first", "Check commit first"],
    ["Should we deploy 1.261219.0 to production?", "Should we deploy 1.261219.0 to production?"],
    ["Review dev:xtm-one-6242 now", "Review now"],
    ["Run the active scan on case 2fdb6f0f-fbaf-4a80-9ab7-e7407b4f3940?", "Run the active scan on case?"],
    ["Gate ctem.validation.non_readonly", "Gate"],
    ["line one\n\nline two", "line one line two"],
    ["Valider l'analyse active ?", "Valider l'analyse active ?"],
  ])("%s -> %s", (text, expected) => {
    expect(plainWaitingLabel(text)).toBe(expected);
  });

  it.each([null, undefined, "", "   ", "a390ef58-...", "2fdb6f0f-fbaf-4a80-9ab7-e7407b4f3940"])(
    "answers null when nothing readable is left (%s)",
    (text) => {
      expect(plainWaitingLabel(text)).toBeNull();
    },
  );

  it("cuts a long label with an ellipsis", () => {
    const out = plainWaitingLabel("word ".repeat(100));
    expect(out).toHaveLength(WAITING_LABEL_MAX_CHARS);
    expect(out!.endsWith("\u2026")).toBe(true);
  });
});
