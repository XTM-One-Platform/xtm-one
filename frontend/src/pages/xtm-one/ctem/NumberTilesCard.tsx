// SPDX-License-Identifier: Apache-2.0

/**
 * The four number tiles of the home (#4492, Sam, 9 Dec 2026): one figure
 * each, a short context line, a small breakdown or trend, the change against
 * the period before, and the whole tile opens the filtered list it counts.
 * Only data the platform already reads: the cases list and overview
 * (`GET /ctem-cases`, `GET /ctem-cases/overview`) and the signal counts by day
 * (`GET /ctem-signals/counts`). Certificates and internet-facing services are
 * not read by the loop today, so no tile shows them.
 */
import { useId, useMemo } from "react";
import { Link } from "react-router-dom";

import { Card, CardContent } from "@/components/ui/card";
import { Tip } from "@/components/ui/tooltip";
import { CTEM_OPEN_CASE_STATES, useCtemCases, useCtemCasesOverview } from "@/hooks/api/useCtemCasesApi";
import { useCtemSignalCounts } from "@/hooks/api/useCtemSignalsApi";
import { useNow } from "@/hooks/useTick";
import { useFormatter } from "@/i18n";
import { BUTTON_ROLE_FOCUS_RING } from "@/lib/button-role";
import { exactCount, formatCount } from "@/lib/number-format";
import { cn } from "@/lib/utils";

import { caseDueFlags, casesListHref } from "./cases-due";
import { CASE_STATE_LABEL } from "./cases-shared";
import { STAGE_STATES } from "./exposure-funnel";
import { newSignalsHref, tileFigures } from "./number-tiles";

interface Segment {
  key: string;
  label: string;
  value: number;
  fill: string;
}

/** One number tile: shared with the signals configuration Overview (#4786), so the two dashboards read alike. */
export function Tile({
  id,
  title,
  value,
  exact,
  context,
  contextExact,
  contextWraps,
  delta,
  goodWhenDown,
  segments,
  spark,
  href,
  hint,
}: {
  id: string;
  title: string;
  /** What the figure counts, on hover of the title (#5598: the signals and findings tiles define themselves). */
  hint?: string;
  value: string;
  /** The whole figure behind a rounded `value`, on hover (#6876). */
  exact?: string;
  context: string;
  /** The context line with its whole figures, on hover when `context` rounds one. */
  contextExact?: string;
  /** The context line wraps instead of being cut (#5698 UX B1: the closed count at its end must stay visible in every language). */
  contextWraps?: boolean;
  delta?: number | null;
  goodWhenDown?: boolean;
  segments?: Segment[];
  spark?: number[];
  href: string;
}) {
  const { t_i18n, intl } = useFormatter();
  const hintId = useId();
  const total = segments?.reduce((a, s) => a + s.value, 0) ?? 0;
  const max = spark && spark.length ? Math.max(1, ...spark) : 1;
  // A delta of 1,000 or more is compact ("+26.6K"), its exact figure on hover and read aloud.
  const signed = (v: number, text: string) => (v > 0 ? `+${text}` : text);
  const deltaShort = delta == null ? "" : delta === 0 ? "±0" : signed(delta, formatCount(intl.locale, delta));
  const deltaExact = delta == null ? "" : signed(delta, exactCount(intl.locale, delta));
  return (
    <>
    <Link
      to={href}
      className={cn("flex min-w-0 flex-col gap-2 rounded-sm border border-elevation-subtle-soft p-4 hover:bg-elevation-hover", BUTTON_ROLE_FOCUS_RING)}
      aria-describedby={hint ? hintId : undefined}
      data-testid={`ctem-number-tile-${id}`}
    >
      <div className="flex items-center gap-2">
        {hint ? (
          <Tip content={hint}>
            <span className="truncate content-compact text-default-secondary underline decoration-dotted underline-offset-2" data-testid={`ctem-number-tile-${id}-hint`}>
              {title}
            </span>
          </Tip>
        ) : (
          <span className="truncate content-compact text-default-secondary">{title}</span>
        )}
        {delta != null && (
          <span
            className={cn(
              "rounded-sm px-1.5 content-caption tabular-nums",
              delta === 0
                ? "bg-elevation-hover text-default-secondary"
                : (delta < 0) === Boolean(goodWhenDown)
                  ? "bg-feedback-success-primary/15 text-feedback-success-primary"
                  : "bg-feedback-error-primary/15 text-feedback-error-primary",
            )}
            aria-label={t_i18n("{delta} against the period before", { delta: deltaExact })}
            data-testid={`ctem-number-tile-${id}-delta`}
          >
            {deltaShort !== deltaExact && delta !== 0 ? <Tip content={t_i18n("{delta} against the period before", { delta: deltaExact })}><span>{deltaShort}</span></Tip> : deltaShort}
          </span>
        )}
      </div>
      <span className="text-3xl font-semibold tabular-nums" title={exact === value ? undefined : exact} data-testid={`ctem-number-tile-${id}-value`}>
        {value}
      </span>
      <span
        className={cn("content-caption text-default-secondary", contextWraps ? "break-words" : "truncate")}
        title={contextExact === context ? undefined : contextExact}
        data-wraps={contextWraps ? "true" : undefined}
        data-testid={`ctem-number-tile-${id}-context`}
      >
        {context}
      </span>
      {segments && total > 0 && (
        <>
          <div className="flex h-1.5 overflow-hidden rounded-full bg-elevation-hover" aria-hidden="true">
            {segments.map((s) => (s.value > 0 ? <span key={s.key} style={{ flexGrow: s.value, background: s.fill }} /> : null))}
          </div>
          <ul className="flex flex-wrap gap-x-3 content-caption text-default-secondary">
            {segments
              .filter((s) => s.value > 0)
              .map((s) => (
                <li key={s.key} className="flex items-center gap-1">
                  <span className="h-1.5 w-1.5 rounded-full" style={{ background: s.fill }} aria-hidden="true" />
                  {s.label} <span className="tabular-nums">{s.value}</span>
                </li>
              ))}
          </ul>
        </>
      )}
      {spark && spark.length > 1 && (
        <div className="flex h-8 items-end gap-0.5" aria-hidden="true">
          {spark.map((v, i) => (
            <span key={i} className="flex-1 rounded-t-sm bg-accent/70" style={{ height: `${Math.max(4, (v / max) * 100)}%` }} />
          ))}
        </div>
      )}
    </Link>
    {/* The definition reaches a keyboard and a screen reader through the tile link itself (#5598 UX B3); outside the link so it is not read twice as its name. */}
    {hint && (
      <span id={hintId} className="sr-only" data-testid={`ctem-number-tile-${id}-definition`}>
        {hint}
      </span>
    )}
    </>
  );
}

const STATE_FILL: Record<string, string> = {
  new: "var(--color-feedback-warning-primary)",
  analyzing: "var(--color-feedback-info-primary)",
  waiting_decision: "var(--color-feedback-error-primary)",
  remediating: "#60a5fa",
  validating: "#2dd4bf",
};

const HOUR_MS = 3600 * 1000;

export function NumberTilesCard() {
  const { t_i18n, intl } = useFormatter();
  const now = useNow();
  const { data: cases } = useCtemCases({ throwOnError: false });
  const { data: overview } = useCtemCasesOverview();
  // The last 7 days only, from the start of an hour so the query key holds for the hour.
  const since = new Date(Math.floor(now / HOUR_MS) * HOUR_MS - 7 * 24 * HOUR_MS).toISOString();
  const { data: byHour } = useCtemSignalCounts(["recorded_hour", "state"], since);
  const n = (v: number) => formatCount(intl.locale, v);

  const figures = useMemo(
    () => tileFigures({ cases: cases?.cases ?? [], hourRows: byHour?.rows ?? [], now, inScope: STAGE_STATES.in_scope ?? [], dueFlags: caseDueFlags }),
    [cases, byHour, now],
  );
  const waiting = overview?.waiting;
  const waitingAge =
    waiting?.oldest_hours == null
      ? null
      : waiting.oldest_hours < 48
        ? t_i18n("{hours} h", { hours: Math.max(1, Math.round(waiting.oldest_hours)) })
        : t_i18n("{days} d", { days: Math.round(waiting.oldest_hours / 24) });

  return (
    <Card className="h-full overflow-hidden" data-testid="ctem-number-tiles">
      <CardContent className="grid h-full grid-cols-1 gap-3 p-4 @container sm:grid-cols-2 xl:grid-cols-4">
        <Tile
          id="waiting"
          title={t_i18n("Waiting for your decision")}
          value={n(waiting?.count ?? 0)}
          context={waitingAge ? t_i18n("open cases, the oldest waits {age}", { age: waitingAge }) : t_i18n("open cases wait on a decision")}
          href={casesListHref({ state: "waiting_decision" })}
        />
        <Tile
          id="overdue"
          title={t_i18n("Cases past their SLA")}
          value={n(figures.overdue.total)}
          context={t_i18n("{count, plural, one {of # open case} other {of # open cases}}", { count: overview?.open ?? 0 })}
          goodWhenDown
          segments={CTEM_OPEN_CASE_STATES.map((s) => ({
            key: s,
            label: t_i18n(CASE_STATE_LABEL[s]),
            value: figures.overdue.byState[s] ?? 0,
            fill: STATE_FILL[s],
          }))}
          href={casesListHref({ due: "overdue" })}
        />
        <Tile
          id="new-signals"
          title={t_i18n("New signals in scope (72 h)")}
          value={n(figures.newSignals.current)}
          context={t_i18n("{count, plural, one {of # signal received in 72 h} other {of # signals received in 72 h}}", { count: figures.newSignals.received })}
          delta={figures.newSignals.current - figures.newSignals.previous}
          goodWhenDown
          spark={figures.newSignals.daily}
          href={newSignalsHref(now)}
        />
        <Tile
          id="resolved"
          title={t_i18n("Cases resolved since yesterday")}
          value={n(figures.resolved.lastDay)}
          context={t_i18n("{count} in the last {days, plural, one {# day} other {# days}}", {
            count: n(overview?.funnel.resolved_recent ?? figures.resolved.window),
            days: overview?.funnel.resolved_window_days ?? 30,
          })}
          delta={figures.resolved.lastDay - figures.resolved.dayBefore}
          href={casesListHref({ state: "resolved" })}
        />
      </CardContent>
    </Card>
  );
}

