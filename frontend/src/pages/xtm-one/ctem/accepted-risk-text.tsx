// SPDX-License-Identifier: Apache-2.0

/** How an accepted risk (#6744) is written on its list, its page and its case: where it applies, when it ends. */
import { Badge } from "@/components/ui/badge";
import { ToneBadge } from "@/components/ui/tone-badge";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import type { AcceptedRisk } from "@/hooks/api/useCtemAcceptedRisksApi";
import { useFormatter } from "@/i18n";
import { formatEndDay } from "@/lib/accepted-risk-end-day";
import { exactCount, formatCount } from "@/lib/number-format";
import { cn } from "@/lib/utils";
import { RISK_VALUE_LABEL, daysLeft } from "./accepted-risks-model";

type Formatter = ReturnType<typeof useFormatter>;
type CoversOf = AcceptedRisk["covers"];

/** Where a risk applies in words, its figures written by `figure`; `rest` counts the places `name` leaves out. */
function coversText(covers: CoversOf, t_i18n: Formatter["t_i18n"], figure: (count: number) => string): { name: string; rest: string } {
  if (covers.kind === "everywhere") return { name: t_i18n("Everywhere"), rest: "" };
  if (covers.kind === "place") return { name: covers.names[0] ?? "-", rest: covers.count > 1 ? `+${figure(covers.count - 1)}` : "" };
  if (!covers.count) return { name: "-", rest: "" };
  return { name: t_i18n("{count, plural, one {{shown} device} other {{shown} devices}}", { count: covers.count, shown: figure(covers.count) }), rest: "" };
}

/** Where a risk applies, in one line of text with exact figures: the CSV and the sentence of its page. */
export function coversLine(covers: CoversOf, { t_i18n, intl }: Pick<Formatter, "t_i18n" | "intl">): string {
  const { name, rest } = coversText(covers, t_i18n, (count) => exactCount(intl.locale, count));
  return rest ? `${name} ${rest}` : name;
}

/** Where a risk applies, on one line. Its tooltip gives the exact count, the first names (the API lists no more) and how many others. */
export function RiskCovers({ covers }: { covers: CoversOf }) {
  const { t_i18n, intl } = useFormatter();
  const { name, rest } = coversText(covers, t_i18n, (count) => formatCount(intl.locale, count));
  const listed = covers.kind === "devices" ? covers.names.length > 0 : covers.kind === "place" && covers.count > 1;
  if (!listed) return <TruncatedText text={name} />;
  const more = covers.count - covers.names.length;
  return (
    <Tip
      content={
        <span className="block break-words">
          <span className="block font-medium">
            {covers.kind === "devices"
              ? t_i18n("{count, plural, one {# device} other {# devices}}", { count: covers.count })
              : t_i18n("{count, plural, one {# group or asset} other {# groups or assets}}", { count: covers.count })}
          </span>
          {covers.names.map((each) => (
            <span key={each} className="block">{each}</span>
          ))}
          {more > 0 && <span className="block">{t_i18n("and {count, plural, one {# more} other {# more}}", { count: more })}</span>}
        </span>
      }
    >
      <span className="flex w-fit max-w-full items-center gap-1" data-testid="ctem-accepted-risk-covers">
        <span className="min-w-0 truncate">{name}</span>
        {rest && <span className="shrink-0 text-default-secondary">{rest}</span>}
      </span>
    </Tip>
  );
}

/** The risks accepted on cases the reader cannot see, counted beside the total. */
export function HiddenRisks({ count }: { count: number }) {
  const { t_i18n, intl } = useFormatter();
  return (
    <Tip content={t_i18n("{count, plural, one {# risk was accepted on a case you cannot see.} other {# risks were accepted on cases you cannot see.}}", { count })}>
      <span tabIndex={0} className={cn("whitespace-nowrap content-compact text-default-secondary", TIP_WRAP_FOCUS_RING)} data-testid="ctem-accepted-risks-hidden">
        {t_i18n("{count, plural, one {{shown} hidden risk} other {{shown} hidden risks}}", { count, shown: formatCount(intl.locale, count) })}
      </span>
    </Tip>
  );
}

/** The day a risk ends, "No end date" when a person said it has none. */
export function endDayText(risk: Pick<AcceptedRisk, "expires_at">, { t_i18n, intl }: Pick<Formatter, "t_i18n" | "intl">): string {
  return risk.expires_at ? formatEndDay(intl, risk.expires_at) : t_i18n("No end date");
}

/** The day a risk ends and the days left while it is in force, in the warning colour once it ends soon. */
export function RiskEnds({ risk, now }: { risk: AcceptedRisk; now: number }) {
  const formatter = useFormatter();
  const { t_i18n, intl } = formatter;
  const left = risk.expires_at && risk.status === "active" ? daysLeft(risk.expires_at, now) : null;
  return (
    <span className="flex min-w-0 items-baseline gap-1.5 whitespace-nowrap">
      <span className={risk.ending_soon ? "text-feedback-warning-primary" : undefined}>{endDayText(risk, formatter)}</span>
      {left !== null && (
        <span className="truncate content-compact text-default-secondary">
          {t_i18n("{count, plural, one {{shown} day left} other {{shown} days left}}", { count: left, shown: formatCount(intl.locale, left) })}
        </span>
      )}
    </span>
  );
}

export function RiskStatusChip({ risk }: { risk: Pick<AcceptedRisk, "status" | "ending_soon"> }) {
  const { t_i18n } = useFormatter();
  if (risk.status !== "active") return <ToneBadge tone="neutral">{t_i18n(RISK_VALUE_LABEL.status[risk.status])}</ToneBadge>;
  return risk.ending_soon ? <ToneBadge tone="orange">{t_i18n("Ending soon")}</ToneBadge> : <ToneBadge tone="blue">{t_i18n("Active")}</ToneBadge>;
}

/** Whether the sources still report what a risk covers: "2 of 5 open", never "no" when it is not known. */
export function reportedText(read: { reported_open: number | null; reported_total: number | null }, { t_i18n }: Pick<Formatter, "t_i18n">): string {
  if (read.reported_open === null || read.reported_total === null) return t_i18n("Not known");
  return t_i18n("{open} of {total} open", { open: read.reported_open, total: read.reported_total });
}

/** The mark of a flaw known to be exploited, as beside a priority. */
export function KnownExploitedMark() {
  const { t_i18n } = useFormatter();
  return (
    <Tip content={t_i18n("Known exploited")}>
      <Badge variant="outline" className="shrink-0">{t_i18n("KEV")}</Badge>
    </Tip>
  );
}
