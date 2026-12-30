// SPDX-License-Identifier: Apache-2.0

/**
 * The why of a case, at the top of its page (#5128, Sam 12 Dec 2026: "Header is all about the
 * why ... always relevant depending the type of case ... avoiding empty / non relevant").
 *
 * - One why line, built from the case's own data by its type (ctem/case-why.ts): what no tile
 *   shows, the threat, the control or the CVEs, joined in the viewer's language. Never a
 *   model's text, never markdown.
 * - The fact tiles of that type, each drawn only with a value: no "-", no 0, no "Not scored".
 *   A fact is said once, in the line or in a tile, never both (UX r4 B1); the severity is the
 *   header's priority chip, never a tile.
 * - One compact secondary line: opened, age, last change, due. What the case waits for stays in
 *   the status chip and the Decisions card, never here (no duplicate).
 *
 * - Why now, always (#5284, Sam 13 Dec 2026: "For some cases, there is just nothing ... not very
 *   understandable the why now"): one sentence of the reasons the case facts carry (exploited,
 *   likely exploited, exposure proven, relevant, primary assets, SLA), else the reason its type
 *   stands for. Never empty, never an id (case-header-text.ts guards every text drawn here).
 * - Tiles on the design-system radius (`rounded-sm`, the DS tile of StatsCoverageCard), never a pill.
 * - The Relevance tile opens the relevance panel when the case carries the structured record (#5355):
 *   factors, weights, the qualifying rule and the scorer. The why now names that rule and the decisive
 *   factor or PIR, never the tile's figures again.
 */
import { useState } from "react";
import type { IconName } from "@filigran/design-system";
import { Card, CardContent } from "@/components/ui/card";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import type { CtemCaseDetail } from "@/hooks/api/useCtemCasesApi";
import { isOpenCaseState } from "@/hooks/api/useCtemCasesApi";
import { useCtemRights } from "@/hooks/useCtemRights";
import { formatList } from "@/lib/format-list";
import { exactPercent, formatCount } from "@/lib/number-format";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { CasesBulkActions } from "./CasesBulkActions";
import { caseSignalTypeLabel } from "./cases-signal-type";
import { NEXT_ACTION_DIALOG } from "./CasesAttentionBand";
import { caseAttention, caseOpenedAt } from "./case-attention";
import { cvssCellText } from "./case-cvss-line";
import { CaseIcon } from "./case-icons";
import { CaseRelevancePanel } from "./CaseRelevancePanel";
import { CaseSameFlawCases } from "./CaseSameFlawCases";
import { RELEVANCE_FACTOR_LABEL } from "./relevance-factor-label";
import {
  type CaseMisconfigurationWhy,
  type CaseWhyFact,
  type CaseWhyNowReason,
  type CaseWhyType,
  type CasePirMatch,
  caseMisconfigurationWhy,
  caseNothingMatched,
  casePirMatch,
  caseUndetectedCount,
  caseWhyFacts,
  caseWhyLineFacts,
  caseWhyNowReasons,
  caseWhyTiles,
} from "./case-why";
import { CaseExposureTile } from "./CaseExposureRead";
import { CtemWidgetHeader } from "./CtemWidgetHeader";
import { CLICKABLE_FACT_TILE_CLASS, FACT_TILE_CLASS } from "./fact-tile";
import { useCaseAttentionWeights } from "./useCaseAttentionWeights";

const DAY_MS = 24 * 3600 * 1000;

/** The verdict of a scoping note, as the value of the Exposure tile (never its label again, UX r4 B1). @i18n-keys */
const EXPOSURE_VALUE = {
  "proven affected": "Proven (exposure)",
  "proven not affected": "Not affected (exposure)",
  unproven: "Not proven (exposure)",
} as const;

const FACT_ICON: Record<CaseWhyFact["key"], IconName> = {
  relevance: "radar",
  pir: "focus",
  exposure: "shield-check",
  kev: "triangle-alert",
  cvss: "thermometer",
  epss: "activity",
  assets: "server",
  primary_assets: "gem",
  cve: "bug",
  subject: "signpost",
  path: "signpost",
};

type Translate = (key: string, values?: Record<string, string | number>) => string;

/** Each why-now reason in plain words (#5284). @i18n-keys */
const WHY_NOW_REASON = {
  exploited: "exploited in the wild (why now)",
  likely_exploited: "likely to be exploited soon (why now)",
  exposure_proven: "our exposure is proven (why now)",
  exposure_read: "a version read proved our exposure (why now)",
  exposure_active: "an active check proved our exposure (why now)",
  exposure_checked: "a check proved our exposure (why now)",
  not_detected: "{count, plural, one {# attack technique ran undetected in a simulation} other {# attack techniques ran undetected in a simulation}} (why now)",
  not_stopped: "a simulated attack was not stopped (why now)",
  still_exposed: "a person recorded that it is still exposed (why now)",
  relevant: "relevant to us above the bar (why now)",
  relevant_score: "its relevance score reaches the bar, led by {factor} (why now)",
  relevant_pir: "the intelligence requirement {pir} qualifies it on its own (why now)",
  pir_match: "{entity} scores {score} in the intelligence requirement {pir}, at or above its bar of {bar} (why now)",
  relevant_exploited: "it is exploited in the wild with our exposure proven (why now)",
  primary_assets: "it reaches primary assets (why now)",
  sla_breached: "its SLA is past (why now)",
  sla_soon: "its SLA is close (why now)",
} as const satisfies Record<CaseWhyNowReason, string>;

/** The why-now of a case whose facts carry no reason yet: what its type stands for (#5284). @i18n-keys */
const WHY_NOW_FALLBACK = {
  threat: "A threat targeting organizations like ours: the loop checks whether we are exposed.",
  vulnerability: "A vulnerability on software we run: the loop checks which assets are exposed.",
  misconfiguration: "A security control drifted on our assets: the loop checks the impact.",
  other: "A new exposure signal: the loop checks whether it matters to us.",
} as const satisfies Record<CaseWhyType, string>;

/** The same for a misconfiguration, by what it was opened on (#6700): only a control says a control drifted. @i18n-keys */
const MISCONFIGURATION_WHY = {
  control_decay: "A security control drifted on our assets: the loop checks the impact.",
  mitigation_regression: "A security control drifted on our assets: the loop checks the impact.",
  new_exposure: "A new exposure was reported on our assets: the loop checks the impact.",
  blind_spot: "Some of our assets are not fully visible to our tools: the loop checks what is missing.",
  credential_leak: "A leaked credential was reported: the loop checks the impact.",
  stale_asset: "An asset may no longer be in use: the loop checks what to do with it.",
  surface_drift: "Something changed on our attack surface: the loop checks whether it exposes us.",
  internet_facing_asset: "A new internet-facing asset appeared: the loop checks what is reachable on it.",
  public_address_asset: "A new asset with a public address appeared: the loop checks whether it is exposed.",
  unknown_asset: "An asset that only runZero knows was found: the loop checks what it is.",
  new_host: "A new host appeared on our attack surface: the loop checks whether it is exposed.",
  new_port: "A new port was reported on our attack surface: the loop checks whether it is exposed.",
  tls_change: "The encryption of a service on our attack surface changed: the loop checks the impact.",
} as const satisfies Record<CaseMisconfigurationWhy, string>;

/**
 * One sentence: "Why now: a, b and c."; with no reason, the honest line when nothing matched yet
 * (scope addition 4: no asset, no score, no validation), else the fallback of the case type. Never empty.
 */
function caseWhyNowSentence(
  type: CaseWhyType,
  reasons: readonly CaseWhyNowReason[],
  t: Translate,
  locale: string,
  facts: { undetected: number; nothingMatched: boolean; factor: string; pir: string; match: CasePirMatch | null; found: CaseMisconfigurationWhy | null },
): string {
  if (reasons.length === 0) {
    // Opened on something seen on our side, never "on intelligence alone", an asset matched or not (#6700).
    if (facts.found) return t(MISCONFIGURATION_WHY[facts.found]);
    if (facts.nothingMatched) return t("Nothing matched on our assets yet and its relevance is not scored: opened on intelligence alone, the loop is still checking.");
    return t(WHY_NOW_FALLBACK[type]);
  }
  const words = reasons.map((reason) => {
    if (reason === "not_detected") return t(WHY_NOW_REASON[reason], { count: facts.undetected });
    if (reason === "relevant_score") return t(WHY_NOW_REASON[reason], { factor: facts.factor });
    if (reason === "relevant_pir") return facts.pir ? t(WHY_NOW_REASON[reason], { pir: facts.pir }) : t("an intelligence requirement qualifies it on its own (why now)");
    if (reason === "pir_match") return pirMatchPhrase(facts.match, t, locale);
    return t(WHY_NOW_REASON[reason]);
  });
  return t("Why now: {reasons}.", { reasons: formatList(words, locale) });
}

/**
 * The PIR match in words (#6024): the entity, its score, the PIR by name and its bar; each part left out
 * when the case read does not carry it, never an id. Above or under the bar, said as it is.
 */
function pirMatchPhrase(match: CasePirMatch | null, t: Translate, locale: string): string {
  if (!match) return t("an intelligence requirement qualifies it on its own (why now)");
  const score = formatCount(locale, match.score);
  const bar = formatCount(locale, match.bar);
  const above = match.score >= match.bar;
  if (match.entity && match.name) {
    return above
      ? t(WHY_NOW_REASON.pir_match, { entity: match.entity, score, pir: match.name, bar })
      : t("{entity} scores {score} in the intelligence requirement {pir}, under its bar of {bar} (why now)", { entity: match.entity, score, pir: match.name, bar });
  }
  if (match.name) {
    return above
      ? t("it scores {score} in the intelligence requirement {pir}, at or above its bar of {bar} (why now)", { score, pir: match.name, bar })
      : t("it scores {score} in the intelligence requirement {pir}, under its bar of {bar} (why now)", { score, pir: match.name, bar });
  }
  return above
    ? t("it scores {score} in an intelligence requirement, at or above its bar of {bar} (why now)", { score, bar })
    : t("it scores {score} in an intelligence requirement, under its bar of {bar} (why now)", { score, bar });
}

function exposureText(value: string, t: Translate): string {
  return t(EXPOSURE_VALUE[value as keyof typeof EXPOSURE_VALUE] ?? "Not proven (exposure)");
}

// To one decimal: most EPSS are under 1%, which a whole percent would draw as 0% (#4442).
const percent = (value: number, locale: string): string => exactPercent(locale, value);

/** One fact of the why line, in words: the trigger path by its label, the subject, or the CVEs joined in the viewer's language. */
function factPhrase(fact: CaseWhyFact, t: Translate, locale: string): string {
  if (fact.key === "path") {
    const label = caseSignalTypeLabel(String(fact.value));
    return label ? t(label) : "";
  }
  if (fact.key !== "cve") return String(fact.value);
  const shown = fact.items ?? [String(fact.value)];
  // One list, one conjunction (UX r6 B1): "a, b and 1 more", never "a and b and 1 more".
  const more = fact.extra ? [t("{count, plural, one {# more} other {# more}}", { count: fact.extra })] : [];
  return formatList([...shown, ...more], locale);
}

/** One tile: its label and value, read from a fact that has one. */
function factTile(fact: CaseWhyFact, t: Translate, locale: string): { label: string; value: string } {
  const n = typeof fact.value === "number" ? fact.value : 0;
  switch (fact.key) {
    case "relevance":
      return {
        label: t("Relevance"),
        value:
          fact.extra != null && typeof fact.extra === "number"
            ? t("{score} / {bar}", { score: formatCount(locale, n), bar: formatCount(locale, fact.extra) })
            : formatCount(locale, n),
      };
    case "pir":
      return {
        label: t("PIR match"),
        value: typeof fact.extra === "number" ? t("{score} / {bar}", { score: formatCount(locale, n), bar: formatCount(locale, fact.extra) }) : formatCount(locale, n),
      };
    case "exposure":
      return { label: t("Exposure (case fact)"), value: exposureText(String(fact.value), t) };
    case "kev":
      return { label: t("KEV"), value: formatCount(locale, n) };
    case "cvss":
      // Localized as the Affected assets table draws it ("8,8" in fr, UX r4 B2).
      return { label: t("Max CVSS"), value: cvssCellText(n, fact.extra ? String(fact.extra) : null, locale, t) ?? "" };
    case "epss":
      return { label: t("EPSS"), value: percent(n, locale) };
    case "assets":
      return { label: t("Assets (case fact)"), value: formatCount(locale, n) };
    case "primary_assets":
      return { label: t("Primary assets (case fact)"), value: formatCount(locale, n) };
    default:
      return { label: "", value: String(fact.value) };
  }
}

/** The why line: the facts no tile shows, in words, joined in the viewer's language (UX r4 B2). */
function caseWhyLine(facts: readonly CaseWhyFact[], t: Translate, locale: string): string {
  const line = caseWhyLineFacts(facts);
  const path = line.find((fact) => fact.key === "path");
  const pathText = path ? factPhrase(path, t, locale) : "";
  const phrases = line
    .filter((fact) => fact.key !== "path")
    .map((fact) => factPhrase(fact, t, locale))
    .filter((p) => p.length > 0);
  const rest = phrases.length > 0 ? formatList(phrases, locale) : "";
  // A misconfiguration says how it was found, then the control (UX r5 B1): "Control or evidence decay: MFA policy".
  if (pathText && rest) return t("{label}: {detail}", { label: pathText, detail: rest });
  return pathText || rest;
}

export function CaseAttentionNow({ c, now, onChanged }: { c: CtemCaseDetail; now: number; onChanged: () => void }) {
  const { t_i18n, intl } = useFormatter();
  const attention = caseAttention(c, now, useCaseAttentionWeights());
  const open = isOpenCaseState(c.state);
  const opened = caseOpenedAt(c);
  const days = opened ? Math.max(0, Math.floor((now - Date.parse(opened)) / DAY_MS)) : null;
  const { type, facts } = caseWhyFacts(c);
  const why = caseWhyLine(facts, t_i18n, intl.locale);
  const tiles = caseWhyTiles(facts);
  const relevance = c.scoping?.relevance ?? null;
  const [relevanceOpen, setRelevanceOpen] = useState(false);
  const whyNow = caseWhyNowSentence(type, caseWhyNowReasons(c, now), t_i18n, intl.locale, {
    undetected: caseUndetectedCount(c),
    nothingMatched: caseNothingMatched(c),
    factor: relevance?.decisive ? t_i18n(RELEVANCE_FACTOR_LABEL[relevance.decisive]) : "",
    pir: relevance?.pir?.name ?? "",
    match: casePirMatch(c),
    found: caseMisconfigurationWhy(c),
  });
  // A CTEM viewer reads why, never gets the next action (#5130).
  const { decide } = useCtemRights();
  const dialog = open && decide ? NEXT_ACTION_DIALOG[attention.next] : undefined;
  // One date on every page (#6869): `due_at`, and what it is. An indicative SLA is named by the header chip alone.
  const due = c.due_at;
  const dueLabel =
    c.due_source === "chosen" ? t_i18n("Due date (chosen)") : c.due_source === "sla" && !c.sla_provisional ? t_i18n("Due date (SLA)") : t_i18n("Due date");
  const slaBeside = c.due_source === "chosen" && !c.sla_provisional ? c.sla_due_at : null;

  return (
    <Card data-testid="ctem-case-attention-now" data-case-type={type}>
      <CardContent className="flex flex-col gap-3 p-4">
        {/* The why is always there (#5284): the subject when known, and why now in one sentence. */}
        <div className="flex min-w-0 flex-col gap-1">
            {/* The shared section title of the CTEM pages, h3 in the case page outline (UX r1 B1). */}
            <CtemWidgetHeader
              level={3}
              title={t_i18n("Why this case needs attention now")}
              testId="ctem-case-attention-title"
              actions={
                dialog ? (
                  <div data-testid="ctem-case-attention-next">
                    <CasesBulkActions cases={[c]} only={dialog} onDone={onChanged} />
                  </div>
                ) : undefined
              }
            />
            {why && (
              <p className="content-base min-w-0 break-words font-medium" data-testid="ctem-case-attention-why">
                {why}
              </p>
            )}
            <p className="content-base min-w-0 break-words text-default-secondary" data-testid="ctem-case-attention-why-now">
              {whyNow}
            </p>
          </div>
        {tiles.length > 0 && (
          <ul className="flex min-w-0 flex-wrap gap-2" aria-label={t_i18n("Facts")} data-testid="ctem-case-why-tiles">
            {tiles.map((fact) => {
              const tile = factTile(fact, t_i18n, intl.locale);
              const face = (
                <>
                  <CaseIcon name={FACT_ICON[fact.key]} className="text-default-secondary" />
                  <span className="content-caption text-default-secondary">{tile.label}</span>
                  <span className="content-base font-medium">{tile.value}</span>
                </>
              );
              // The Relevance tile explains itself when the record is structured (#5355).
              if (fact.key === "relevance" && relevance) {
                return (
                  <li key={fact.key} className="min-w-0">
                    <button
                      type="button"
                      onClick={() => setRelevanceOpen(true)}
                      aria-haspopup="dialog"
                      aria-label={t_i18n("{label} {value}: see why", { label: tile.label, value: tile.value })}
                      className={CLICKABLE_FACT_TILE_CLASS}
                      data-testid={`ctem-case-why-tile-${fact.key}`}
                    >
                      {face}
                      <CaseIcon name="chevron-right" className="text-default-secondary" />
                    </button>
                  </li>
                );
              }
              // The Exposure tile opens what was read for its verdict (#5355).
              if (fact.key === "exposure") {
                return (
                  <li key={fact.key} className="flex min-w-0" data-testid={`ctem-case-why-tile-${fact.key}`}>
                    <CaseExposureTile read={c.exposure_read} label={tile.label}>
                      {face}
                    </CaseExposureTile>
                  </li>
                );
              }
              return (
                <li
                  key={fact.key}
                  className={cn("flex min-w-0 items-center gap-2 px-3 py-2", FACT_TILE_CLASS)}
                  data-testid={`ctem-case-why-tile-${fact.key}`}
                >
                  {face}
                </li>
              );
            })}
          </ul>
        )}
        <CaseSameFlawCases cases={c.same_flaw_cases} />
        <p className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 content-compact text-default-secondary" data-testid="ctem-case-dates">
          {/* One word for this date, as the cases list says it (UX r1 B2). */}
          <span data-testid="ctem-case-created">
            {t_i18n("Opened")} <DateTimeCell value={opened} />
          </span>
          {days !== null && (
            <span data-testid="ctem-case-age">{t_i18n("{days, plural, =0 {Today} one {# day} other {# days}}", { days })}</span>
          )}
          <span data-testid="ctem-case-last-change">
            {t_i18n("Last change")} <DateTimeCell value={c.updated_at ?? c.state_since} />
          </span>
          {/* The case due date; an unproven case's indicative SLA stays in the header chip (#4312, UX r1 B2). */}
          {due && (
            <span data-testid="ctem-case-due">
              {dueLabel} <DateTimeCell value={due} />
            </span>
          )}
          {slaBeside && (
            <span data-testid="ctem-case-due-sla">
              {t_i18n("SLA")} <DateTimeCell value={slaBeside} />
            </span>
          )}
        </p>
        {relevance && (
          <CaseRelevancePanel
            open={relevanceOpen}
            onOpenChange={setRelevanceOpen}
            score={c.scoping?.score ?? null}
            bar={c.scoping?.bar ?? null}
            relevance={relevance}
            caseId={c.id}
          />
        )}
      </CardContent>
    </Card>
  );
}
