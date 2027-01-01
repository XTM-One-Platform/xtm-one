// The History words of a case event name what it is about (#4352): a member event its member, an
// evidence request what it asked, and a request the platform closed reads as closed, never asked.

import { createIntl } from "react-intl";
import { describe, expect, it } from "vitest";
import type { CtemCaseEvent } from "@/hooks/api/useCtemCasesApi";
import en from "@/i18n/lang/en.json";
import es from "@/i18n/lang/es.json";
import fr from "@/i18n/lang/fr.json";
import ja from "@/i18n/lang/ja.json";
import { exactCount, formatCount } from "@/lib/number-format";
import { OBSOLETE_EVIDENCE_REQUEST, caseEventLabel, caseEventSubject, evidenceRequestStep, personReference, setApartNote, setApartNoteText, validationReasonText } from "./case-events";
import { caseEventIcon } from "./case-icons";

const t = (key: string, values?: Record<string, string | number>) =>
  Object.entries(values ?? {}).reduce((text, [k, v]) => text.replace(`{${k}}`, String(v)), key);

const ID = "b4c4713e-62ec-427d-9013-cbc4822da4b4";

function ev(over: Partial<CtemCaseEvent>): CtemCaseEvent {
  return { at: "2026-12-08T10:00:00Z", actor: "system", kind: "issue_closed", issue: null, from: null, to: null, reason: null, evidence: null, ...over };
}

describe("member events name their member (#4352)", () => {
  it("names each issue closed in one pass by its CVE", () => {
    const first = ev({ issue: "opencti:CVE-2024-1111", issue_label: "CVE-2024-1111" });
    const second = ev({ issue: "opencti:CVE-2024-2222", issue_label: "CVE-2024-2222" });
    expect(caseEventLabel(first)).toBe("Closed an issue");
    expect(caseEventSubject(first, t, String)).toBe("CVE-2024-1111");
    expect(caseEventSubject(second, t, String)).toBe("CVE-2024-2222");
  });

  it("names a closed signal member by its name, else by its path", () => {
    expect(caseEventSubject(ev({ issue: `signal:${ID}`, issue_label: "Polkit privilege escalation" }), t, String)).toBe("Polkit privilege escalation");
    expect(caseEventSubject(ev({ issue: `signal:${ID}`, issue_label: null, issue_path_label: "Relevant new threat or actor" }), t, String)).toBe(
      "Signal: Relevant new threat or actor",
    );
  });

  it("names the member of an added, split or joined event too", () => {
    for (const kind of ["issue_added", "split", "signal"])
      expect(caseEventSubject(ev({ kind, issue: "opencti:CVE-2024-3333", issue_label: "CVE-2024-3333" }), t, String)).toBe("CVE-2024-3333");
  });

  it("names a joined signal whose label is missing by its path, and never by its id", () => {
    expect(caseEventSubject(ev({ kind: "signal", issue: `signal:${ID}`, issue_label: null, issue_path_label: "Exposed asset" }), t, String)).toBe(
      "Signal: Exposed asset",
    );
    expect(caseEventSubject(ev({ kind: "signal", issue: `signal:${ID}`, issue_label: ID, issue_path_label: null }), t, String)).toBeNull();
    expect(caseEventSubject(ev({ kind: "signal", issue: "Restricted" }), t, String)).toBeNull();
  });

  it("names the product and the version a person recorded (#7345)", () => {
    expect(caseEventSubject(ev({ kind: "fixed_version", evidence: "nginx", to: "1.27.4" }), t, String)).toBe("nginx 1.27.4");
  });

  it("words what the platform wrote of a person's validation, in each language, with its reference once (UX round 1 on #7374)", () => {
    const sent = ev({ kind: "state", to: "remediating", reason: "re-test failed: validation manual SEC-1: b: failed" });
    const pass = ev({ kind: "validation", evidence: "manual:Report 12", reason: "a passing test does not show that the fix is installed: record evidence_type remediation" });
    for (const catalog of [en, es, fr, ja] as Record<string, string>[]) {
      const said = (key: string, values?: Record<string, string | number>) => t(catalog[key], values);
      expect(validationReasonText(sent, said)).toBe(t(catalog["Still exposed, reference {ref}"], { ref: "SEC-1: b" }));
      expect(validationReasonText(pass, said)).toBe(catalog["A passing test does not show that the fix is installed."]);
    }
    expect(personReference(pass)).toBe("Report 12");
    expect(personReference(ev({ kind: "state", to: "resolved", evidence: "validation manual CHG-1: passed" }))).toBe("CHG-1");
    expect(personReference(ev({ kind: "validation", evidence: "openaev:run-1" }))).toBeNull();
    expect(validationReasonText(ev({ kind: "state", reason: "Fixed" }), t)).toBeNull();
    expect(caseEventIcon("fixed_version")).not.toBe(caseEventIcon("unheard of"));
  });

  it("gives no subject to an event about no member", () => {
    expect(caseEventSubject(ev({ kind: "state", to: "resolved" }), t, String)).toBeNull();
    expect(caseEventSubject(ev({ kind: "note", reason: "a note", issue: "opencti:CVE-2024-1111" }), t, String)).toBeNull();
  });
});

describe("a set-apart note reads from its content (#7056)", () => {
  const REASON = "set apart #4331: no affected product read on these members";
  const note = (to: string | null) => ev({ kind: "note", to, reason: REASON, headline: REASON });
  const said = (catalog: Record<string, string>) => (key: string, values?: Record<string, string | number>) => t(catalog[key], values);

  it("names the devices set apart, in each language, never the stored reason", () => {
    for (const catalog of [en, es, fr, ja] as Record<string, string>[]) {
      const text = setApartNoteText(note("lab-reported, lab-silent"), said(catalog));
      expect(text).toContain("lab-reported, lab-silent");
      expect(text).not.toContain("#4331");
    }
    expect(setApartNoteText(note("lab-silent"), said(en))).toBe("Set apart because the inventory lists no affected product on these devices: lab-silent");
  });

  it("says no device is set apart any more once the list is empty", () => {
    expect(setApartNoteText(note("none"), said(en))).toBe("No device is set apart any more");
    expect(setApartNoteText(note("none"), said(fr))).toBe("Plus aucun appareil n’est mis à part");
    expect(setApartNote(note("none"), t)?.names).toBeNull();
  });

  it("marks a list stored at the column width as cut", () => {
    expect(setApartNote(note("a".repeat(300)), t)?.names).toBe(`${"a".repeat(300)}…`);
  });

  it("leaves any other note to its own words", () => {
    expect(setApartNoteText(ev({ kind: "note", to: "none", reason: "Patch window agreed" }), t)).toBeNull();
    expect(setApartNoteText(ev({ kind: "state", to: "resolved", reason: REASON }), t)).toBeNull();
  });
});

describe("the signals a close set aside (#7548)", () => {
  const event = (to: string | null) => ev({ kind: "signals_set_aside", from: "opencrq/no_source", to });

  it("gives how many, in each language, compact from 1,000 and exact where asked, never the stored cause key", () => {
    expect(caseEventLabel(event("20"))).toBe("Set aside the waiting signals of the same cause");
    for (const [catalog, locale, one, many, compact, exact] of [
      [en, "en-us", "1 signal", "20 signals", "1.2K signals", "1,234 signals"],
      [fr, "fr-fr", "1 signal", "20 signaux", "1,2 k signaux", "1 234 signaux"],
      [es, "es-es", "1 señal", "20 señales", "1,2 mil señales", "1234 señales"],
      [ja, "ja-jp", "1 件のシグナル", "20 件のシグナル", "1,200 件のシグナル", "1,234 件のシグナル"],
    ] as [Record<string, string>, string, string, string, string, string][]) {
      const intl = createIntl({ locale, messages: catalog });
      const said = (to: string, write: typeof formatCount) =>
        caseEventSubject(event(to), (id, values) => intl.formatMessage({ id }, values), (value) => write(locale, value))?.replace(/\s/g, " ");
      expect(said("1", formatCount)).toBe(one);
      expect(said("20", formatCount)).toBe(many);
      expect(said("1234", formatCount)).toBe(compact);
      expect(said("1234", exactCount)).toBe(exact);
    }
    for (const catalog of [en, es, fr, ja] as Record<string, string>[]) expect(catalog["Set aside the waiting signals of the same cause"]).toBeTruthy();
    expect(caseEventIcon("signals_set_aside")).not.toBe(caseEventIcon("unheard of"));
  });
});

describe("a signal the case held never reads as joined (#6714)", () => {
  const held = (to: string | null) => ev({ kind: "signal", to, issue: `signal:${ID}`, issue_label: "Polkit privilege escalation" });

  it("tells a join, a hold on a closed case and a hold on an accepted risk apart", () => {
    expect(caseEventLabel(held(null))).toBe("A signal joined the case");
    expect(caseEventLabel(held("held_closed"))).toBe("Seen again, the case stays closed");
    expect(caseEventLabel(held("held_accepted"))).toBe("Seen again, the risk stays accepted");
  });

  it("still names the signal", () => {
    expect(caseEventSubject(held("held_closed"), t, String)).toBe("Polkit privilege escalation");
  });

  it("reads the value on a signal event only", () => {
    expect(caseEventLabel(ev({ kind: "note", to: "held_closed" }))).toBe("Added a note");
  });

  it("has its words in every language", () => {
    for (const key of ["Seen again, the case stays closed", "Seen again, the risk stays accepted"])
      for (const catalog of [en, es, fr, ja]) expect((catalog as Record<string, string>)[key]).toBeTruthy();
  });
});

describe("evidence request events read by their step (#4352)", () => {
  const asked = ev({ kind: "evidence_request", to: "open", reason: "confirm polkit version", evidence: "39 Linux servers" });
  const received = ev({ kind: "evidence_request", to: "answered", reason: "confirm polkit version", evidence: "polkit 0.105 on all" });
  const closed = ev({ kind: "evidence_request", to: "answered", reason: "confirm polkit version", evidence: OBSOLETE_EVIDENCE_REQUEST });

  it("tells the ask, the answer and the close apart", () => {
    expect(evidenceRequestStep(asked)).toBe("open");
    expect(evidenceRequestStep(received)).toBe("answered");
    expect(evidenceRequestStep(closed)).toBe("closed");
    expect(evidenceRequestStep(ev({ kind: "issue_closed" }))).toBeNull();
  });

  it("never reads a closed request as asked", () => {
    expect(caseEventLabel(asked)).toBe("Asked for evidence");
    expect(caseEventLabel(received)).toBe("Evidence received");
    expect(caseEventLabel(closed)).toBe("Evidence request closed");
    expect(caseEventSubject(asked, t, String)).toBe("confirm polkit version");
    expect(caseEventSubject(received, t, String)).toBe("confirm polkit version");
    expect(caseEventSubject(closed, t, String)).toBe("Case closed by the platform");
  });

  it("reads the gate record's next event the same way", () => {
    expect(caseEventLabel({ kind: "evidence_request", to: "answered" })).toBe("Evidence received");
    expect(caseEventLabel({ kind: null })).toBeNull();
    expect(caseEventLabel({ kind: "unknown_kind" })).toBeNull();
  });

});

describe("catalogs (#4352)", () => {
  it("has every new word in the four catalogs", () => {
    for (const catalog of [en, fr, es, ja] as Record<string, string>[])
      for (const key of ["Evidence request closed", "Case closed by the platform", "Asked for evidence", "Evidence received", "{label}: {detail}"])
        expect(catalog[key], `${key} is in every catalog`).toBeTruthy();
  });
});
