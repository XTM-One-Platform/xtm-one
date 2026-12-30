// SPDX-License-Identifier: Apache-2.0

/**
 * One of the two metric widgets of a CTEM phase page (#4492): the facts the
 * stage already computes (`phase-metrics.ts`), a percentage drawn as a bar, a
 * count as a figure, a fact the stage did not compute as "--" (never 0), and
 * one action line: connect the product that feeds the widget, or the gap the
 * facts show, with the link that fixes it.
 */
import { useMemo } from "react";
import { Link } from "react-router-dom";

import { Card, CardContent } from "@/components/ui/card";
import { useCtemCases, useCtemLoopMeasures } from "@/hooks/api/useCtemCasesApi";
import { useAuth } from "@/hooks/useAuth";
import { useNow } from "@/hooks/useTick";
import { useFormatter } from "@/i18n";
import { BUTTON_ROLE_FOCUS_RING } from "@/lib/button-role";
import { CTEM_PRODUCT_INFO } from "@/lib/constants";
import { formatCount } from "@/lib/number-format";
import { cn } from "@/lib/utils";
import type { CtemFact } from "@/types";

import { caseDueFlags, casesListHref } from "./cases-due";
import type { ContextGap } from "./context-gaps";
import {
  phaseMetricAction,
  phaseMetricRows,
  type PhaseMetricRow,
  type PhaseMetricSpec,
  type PhaseProduct,
} from "./phase-metrics";

const LINK = cn("rounded-sm text-accent hover:underline", BUTTON_ROLE_FOCUS_RING);

function Row({ row }: { row: PhaseMetricRow }) {
  const { t_i18n, intl } = useFormatter();
  const value = row.value == null ? "--" : row.share ? `${Math.round(row.value)}%` : formatCount(intl.locale, row.value);
  return (
    <li className="flex flex-col gap-1" data-testid="ctem-phase-metric-row">
      <div className="flex items-baseline justify-between gap-3">
        <span className="truncate content-compact text-default-secondary">{t_i18n(row.label)}</span>
        <span className={cn("font-semibold tabular-nums", row.value == null && "text-default-secondary")}>{value}</span>
      </div>
      {row.share && (
        <div className="h-1.5 overflow-hidden rounded-full bg-elevation-hover" aria-hidden="true">
          <span className="block h-full rounded-full bg-accent" style={{ width: `${Math.min(100, Math.max(0, row.value ?? 0))}%` }} />
        </div>
      )}
    </li>
  );
}

/** The loop speed widget of Remediation: the medians of `GET /ctem-cases/measures` and the overdue cases. */
function LoopRows() {
  const { t_i18n, intl } = useFormatter();
  const now = useNow();
  const { data } = useCtemLoopMeasures();
  const { data: cases } = useCtemCases({ throwOnError: false });
  const overdue = useMemo(() => (cases?.cases ?? []).filter((c) => caseDueFlags(c, now).includes("overdue")).length, [cases, now]);
  const m = data?.measures;
  const hours = (h: number | null | undefined) =>
    h == null ? "--" : h < 48 ? t_i18n("{hours} h", { hours: Math.max(1, Math.round(h)) }) : t_i18n("{days} d", { days: Math.round(h / 24) });
  const proof = m?.closed_on_proof.share;
  const rows: { label: string; value: string }[] = [
    { label: t_i18n("Signal to case (median)"), value: hours(m?.signal_to_case.median_hours) },
    { label: t_i18n("Case to decision (median)"), value: hours(m?.case_to_decision.median_hours) },
    { label: t_i18n("Case to passing retest (median)"), value: hours(m?.case_to_passing_retest.median_hours) },
    { label: t_i18n("Closed on proof"), value: proof == null ? "--" : `${Math.round(proof * 100)}%` },
    { label: t_i18n("Cases past their SLA"), value: formatCount(intl.locale, overdue) },
  ];
  return (
    <>
      <ul className="flex flex-col gap-2.5">
        {rows.map((r) => (
          <li key={r.label} className="flex items-baseline justify-between gap-3" data-testid="ctem-phase-metric-row">
            <span className="truncate content-compact text-default-secondary">{r.label}</span>
            <span className="font-semibold tabular-nums">{r.value}</span>
          </li>
        ))}
      </ul>
      {overdue > 0 && (
        <Link to={casesListHref({ due: "overdue" })} className={cn(LINK, "content-compact")} data-testid="ctem-phase-metric-action">
          {t_i18n("{count, plural, one {# case is past its SLA: open it} other {# cases are past their SLA: open them}}", { count: overdue })}
        </Link>
      )}
    </>
  );
}

export function PhaseMetricCard({
  spec,
  facts,
  connected,
  gaps = [],
  waitingForResult = false,
  onConnect,
}: {
  spec: PhaseMetricSpec;
  facts: readonly CtemFact[];
  connected: Record<PhaseProduct, boolean>;
  /** The organization context gaps of the stage (`contextGaps`): one link each, for administrators. */
  gaps?: readonly ContextGap[];
  /** The stage waits for a simulation result (#7354): the missing OpenAEV figures are not measured, not unread. */
  waitingForResult?: boolean;
  onConnect: (product: PhaseProduct) => void;
}) {
  const { t_i18n, intl } = useFormatter();
  const { isAdmin } = useAuth();
  const rows = phaseMetricRows(spec, facts);
  const action = spec.loop ? null : phaseMetricAction(spec, rows, connected, isAdmin);
  const contextGaps = spec.context && isAdmin ? gaps : [];
  return (
    <Card className="h-full overflow-hidden" data-testid={`ctem-phase-metric-${spec.id}`}>
      <CardContent className="flex h-full flex-col gap-4 p-5">
        <div>
          <h2 className="content-base font-semibold">{t_i18n(spec.title)}</h2>
          <p className="content-compact text-default-secondary">{t_i18n(spec.question)}</p>
        </div>
        {spec.loop ? (
          <LoopRows />
        ) : (
          <>
            <ul className="flex flex-col gap-2.5">
              {rows
                .filter((row) => row.value != null)
                .map((row) => (
                  <Row key={row.label} row={row} />
                ))}
            </ul>
            {/* The figures the stage did not compute yet: one muted line, never a column of dashes. */}
            {rows.some((row) => row.value == null) && (
              <p className="content-caption text-default-secondary" data-testid="ctem-phase-metric-unread">
                {t_i18n(waitingForResult && spec.product === "openaev" ? "Not measured yet: {labels}" : "Not read yet: {labels}", {
                  labels: rows
                    .filter((row) => row.value == null)
                    .map((row) => t_i18n(row.label))
                    .join(", "),
                })}
              </p>
            )}
            <div className="mt-auto flex flex-col gap-1.5 content-compact">
              {action?.kind === "connect" && (
                <button type="button" className={cn(LINK, "text-left")} onClick={() => onConnect(action.product)} data-testid="ctem-phase-metric-action">
                  {t_i18n("Connect {name} to read these figures", { name: CTEM_PRODUCT_INFO[action.product]?.name ?? action.product })}
                </button>
              )}
              {action?.kind === "gap" && (
                <Link to={action.href} className={LINK} data-testid="ctem-phase-metric-action">
                  {action.count == null ? t_i18n(action.text) : `${t_i18n(action.text)}: ${formatCount(intl.locale, action.count)}`}
                </Link>
              )}
              {contextGaps.map((gap) => (
                <Link key={gap.field} to={gap.href} className={LINK} data-testid="ctem-phase-metric-context">
                  {t_i18n(gap.action)}
                </Link>
              ))}
            </div>
          </>
        )}
      </CardContent>
    </Card>
  );
}
