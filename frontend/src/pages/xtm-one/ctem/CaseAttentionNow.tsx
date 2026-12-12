// SPDX-License-Identifier: Apache-2.0

/**
 * The why of a case, at the top of its page (#5128, Sam 12 Dec 2026: "Header is all about the
 * why ... always relevant depending the type of case ... avoiding empty / non relevant").
 *
 * - One why line, built from the case's own data by its type (ctem/case-why.ts): a threat
 *   names the threat, its relevance against the bar and whether exposure is proven; a
 *   vulnerability its CVEs, KEV, CVSS and assets; a misconfiguration its subject, severity and
 *   assets. Never a model's text, never markdown.
 * - The fact tiles of that type, each drawn only with a value: no "-", no 0, no "Not scored".
 * - One compact secondary line: opened, age, last change, due. What the case waits for stays in
 *   the status chip and the Decisions card, never here (no duplicate).
 *
 * A case with neither a why nor a tile shows the dates line alone.
 */
import type { IconName } from "@filigran/design-system";
import { Card, CardContent } from "@/components/ui/card";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import type { CtemCaseDetail } from "@/hooks/api/useCtemCasesApi";
import { isOpenCaseState } from "@/hooks/api/useCtemCasesApi";
import { useCtemRights } from "@/hooks/useCtemRights";
import { exactPercent, formatCount } from "@/lib/number-format";
import { useFormatter } from "@/i18n";
import { CasesBulkActions } from "./CasesBulkActions";
import { NEXT_ACTION_DIALOG } from "./CasesAttentionBand";
import { caseAttention, caseOpenedAt } from "./case-attention";
import { CaseIcon } from "./case-icons";
import { type CaseWhyFact, caseWhyFacts, caseWhyTiles } from "./case-why";
import { CtemWidgetHeader } from "./CtemWidgetHeader";
import { useCaseAttentionWeights } from "./useCaseAttentionWeights";

const DAY_MS = 24 * 3600 * 1000;

/** The verdict words of a scoping note, as the analysts write them. @i18n-keys */
const EXPOSURE_LABEL = {
  "proven affected": "Exposure proven",
  "proven not affected": "Proven not affected",
  unproven: "Exposure not proven",
} as const;

const FACT_ICON: Record<CaseWhyFact["key"], IconName> = {
  relevance: "radar",
  exposure: "shield-check",
  kev: "triangle-alert",
  cvss: "thermometer",
  epss: "activity",
  assets: "server",
  primary_assets: "server",
  severity: "flag",
  cve: "bug",
  subject: "signpost",
};

type Translate = (key: string, values?: Record<string, string | number>) => string;

function exposureText(value: string, t: Translate): string {
  return t(EXPOSURE_LABEL[value as keyof typeof EXPOSURE_LABEL] ?? "Exposure not proven");
}

// To one decimal: most EPSS are under 1%, which a whole percent would draw as 0% (#4442).
const percent = (value: number, locale: string): string => exactPercent(locale, value);

/** One fact as the why line says it, in words. */
function factPhrase(fact: CaseWhyFact, t: Translate, locale: string): string {
  const n = typeof fact.value === "number" ? fact.value : 0;
  switch (fact.key) {
    case "subject":
      return String(fact.value);
    case "cve":
      return fact.extra ? t("{cves} and {count, plural, one {# more} other {# more}}", { cves: String(fact.value), count: fact.extra }) : String(fact.value);
    case "relevance":
      return fact.extra != null
        ? t("relevant {score} over a bar of {bar}", { score: formatCount(locale, n), bar: String(fact.extra) })
        : t("relevance {score}", { score: formatCount(locale, n) });
    case "exposure":
      return exposureText(String(fact.value), t).toLowerCase();
    case "kev":
      return t("{count, plural, one {# KEV} other {# KEV}}", { count: n });
    case "cvss":
      return fact.extra ? t("CVSS {score} (v{version})", { score: n, version: String(fact.extra) }) : t("CVSS {score}", { score: n });
    case "epss":
      return t("EPSS {value}", { value: percent(n, locale) });
    case "assets":
      return t("{count, plural, one {on # asset} other {on # assets}}", { count: n });
    case "primary_assets":
      return t("{count, plural, one {incl. # primary asset} other {incl. # primary assets}}", { count: n });
    case "severity":
      return t("severity {severity}", { severity: String(fact.value) });
  }
}

/** One tile: its label and value, read from a fact that has one. */
function factTile(fact: CaseWhyFact, t: Translate, locale: string): { label: string; value: string } {
  const n = typeof fact.value === "number" ? fact.value : 0;
  switch (fact.key) {
    case "relevance":
      return {
        label: t("Relevance"),
        value: fact.extra != null ? t("{score} / {bar}", { score: formatCount(locale, n), bar: String(fact.extra) }) : formatCount(locale, n),
      };
    case "exposure":
      return { label: t("Exposure"), value: exposureText(String(fact.value), t) };
    case "kev":
      return { label: t("KEV"), value: formatCount(locale, n) };
    case "cvss":
      return { label: t("Max CVSS"), value: fact.extra ? t("{score} (v{version})", { score: n, version: String(fact.extra) }) : String(n) };
    case "epss":
      return { label: t("EPSS"), value: percent(n, locale) };
    case "assets":
      return { label: t("Assets"), value: formatCount(locale, n) };
    case "severity":
      return { label: t("Severity"), value: String(fact.value) };
    default:
      return { label: "", value: String(fact.value) };
  }
}

/** The why line: the facts in words, joined; the first word capitalised. */
function caseWhyLine(facts: readonly CaseWhyFact[], t: Translate, locale: string): string {
  const phrases = facts.map((fact) => factPhrase(fact, t, locale)).filter((p) => p.length > 0);
  const line = phrases.join(", ");
  return line ? line.charAt(0).toUpperCase() + line.slice(1) : "";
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
  // A CTEM viewer reads why, never gets the next action (#5130).
  const { decide } = useCtemRights();
  const dialog = open && decide ? NEXT_ACTION_DIALOG[attention.next] : undefined;
  const due = c.sla_provisional ? c.due_at : (c.sla_due_at ?? c.due_at);

  return (
    <Card data-testid="ctem-case-attention-now" data-case-type={type}>
      <CardContent className="flex flex-col gap-3 p-4">
        {why && (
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
            <p className="content-base min-w-0 break-words" data-testid="ctem-case-attention-why">
              {why}
            </p>
          </div>
        )}
        {tiles.length > 0 && (
          <ul className="flex min-w-0 flex-wrap gap-2" aria-label={t_i18n("Facts")} data-testid="ctem-case-why-tiles">
            {tiles.map((fact) => {
              const tile = factTile(fact, t_i18n, intl.locale);
              return (
                <li
                  key={fact.key}
                  className="flex min-w-0 items-center gap-2 rounded-md border border-elevation-subtle px-3 py-2"
                  data-testid={`ctem-case-why-tile-${fact.key}`}
                >
                  <CaseIcon name={FACT_ICON[fact.key]} className="text-default-secondary" />
                  <span className="content-caption text-default-secondary">{tile.label}</span>
                  <span className="content-base font-medium">{tile.value}</span>
                </li>
              );
            })}
          </ul>
        )}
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
              {t_i18n("Due date")} <DateTimeCell value={due} />
            </span>
          )}
        </p>
      </CardContent>
    </Card>
  );
}
