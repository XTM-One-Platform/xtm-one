/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

// The run's metrics: each metric's mean, coverage and contribution to the headlines.

import { Icon } from "@filigran/design-system";
import { useState, useMemo, type ReactNode } from "react";
import { useRunMetricsAggregate } from "@/hooks/api/useEvaluationApi";
import { CountBadge } from "@/components/ui/count-badge";
import { MetricName } from "@/components/evaluation/metric-name";
import { Card, CardContent } from "@/components/ui/card";
import { MaskedCost } from "@/components/ui/masked-cost";
import { naReason, performanceHeadline, qualityHeadline } from "@/lib/evaluation-headlines";
import { InfoLabel, InfoTip } from "@/components/ui/info-tip";
import { METRIC_COLUMN_DESCRIPTIONS, METRIC_MEAN_BASIS_LABELS, METRIC_MEAN_BASIS_NOTES } from "@/lib/evaluation-glossary";
import { cn } from "@/lib/utils";
import { useFormatter } from "@/i18n";
import { headlineColorClass, headlineDef } from "@/lib/constants";
import { formatRunMetricValue, isCostMetric } from "@/lib/run-metric-format";
import { type EvaluationRun, type KnownExclusionReason, type MetricAggregate, type MetricExclusion, type RunMetric, RUN_LEVEL_EXCLUSION_KEY } from "@/types";
import { useCostDataAvailability } from "@/hooks/useCostDataAvailability";

// ---------------------------------------------------------------------------
// Run Metrics panel: server-side per-metric stats, grouped by the headline each
// metric composes.
//
// Composition and measurement show together: the raw Mean does not reproduce the
// headline (quality penalises inconsistency, performance is normalised across the
// evaluation). The `Contribution` column is the missing term, read from persisted
// provenance, never recomputed here.
// ---------------------------------------------------------------------------

type MetricRowState =
  | "contributing"
  | "not_default"
  | "not_shared"
  | "not_applicable"
  | "failed"
  | "unclassified";

/** The state for a reason no consumer recognises. Named so the resolver and the
 * reachability check below cannot drift apart. */
const NEUTRAL_ROW_STATE = "unclassified" as const;

/** Exhaustive: an unrecognised reason must not fall through to a known state, since
 * a known state asserts a cause. Unknown reasons resolve to `NEUTRAL_ROW_STATE`.
 *
 * `satisfies` rather than a type annotation: a reason added to the vocabulary and not
 * mapped here fails to compile, and the literal value types `ReachableRowState` needs
 * are kept.
 */
const EXCLUSION_REASON_STATES = {
  failed: "failed",
  not_applicable: "not_applicable",
  not_a_default_contributor: "not_default",
  missing_from_other_runs: "not_shared",
  // Run-level: `buildMetricRows` drops them before any row is built. Mapped
  // only to satisfy the exhaustiveness check.
  no_performance_data: NEUTRAL_ROW_STATE,
  too_few_comparable_runs: NEUTRAL_ROW_STATE,
  no_metric_selected: NEUTRAL_ROW_STATE,
  only_opt_in_metrics_shared: NEUTRAL_ROW_STATE,
} as const satisfies Record<KnownExclusionReason, MetricRowState>;

function exclusionState(reason: string): MetricRowState {
  // Own-property check, not `??`: `EXCLUSION_REASON_STATES["toString"]` resolves up
  // the prototype chain to a function, which would skip the fallback.
  return Object.prototype.hasOwnProperty.call(EXCLUSION_REASON_STATES, reason)
    ? EXCLUSION_REASON_STATES[reason as KnownExclusionReason]
    : NEUTRAL_ROW_STATE;
}

/** Every state a row can actually be assigned: counted, mapped from a known reason, or
 * the neutral fallback. Keying the tables below on this rather than on `MetricRowState`
 * makes an unreachable state a compile error: an entry for a state no branch produces
 * is an excess property, and a reachable state with no entry is a missing one. */
type ReachableRowState =
  | "contributing"
  | (typeof EXCLUSION_REASON_STATES)[KnownExclusionReason]
  | typeof NEUTRAL_ROW_STATE;

/** Why a metric is in its state: distinct causes, each with a distinct remedy.
 *
 * `failed` may be recovered by a re-run, `not_applicable` never will be,
 * `not_default` is recovered by selecting the metric, and `not_shared` asks nothing
 * of this run: other runs lack the metric.
 *
 * There is no "de-selected" state: this page loads the run, not the evaluation, so it
 * cannot tell a de-selection from a metric of the other headline or an older run.
 * Those land in `unclassified`, which asserts no cause.
 *
 * The note under each state's badge, read by `t_i18n`: every value is a catalog key
 * `validate-i18n` checks. @i18n-keys
 */
const METRIC_ROW_NOTES = {
  contributing: "Counted: this metric contributed to the overall score above.",
  not_default: "Measured, but not counted: this metric is not counted by default, and this evaluation has not selected it. Select it under Overall Score Composition to count it.",
  not_shared: "Measured for this run, but not counted: some runs of this evaluation lack it, and Overall Performance counts only the metrics every run has.",
  not_applicable: "Not applicable to this run: a re-run cannot produce it.",
  failed: "The metric failed to compute for this run. A re-run may succeed.",
  unclassified: "Measured, but not counted towards the overall score above.",
} as const satisfies Record<ReachableRowState, string>;

/** The badge of each state, read by `t_i18n`: catalog keys too. Capitalized as the
 * badge shows them (`uppercase`): the lowercase `failed` key is a count suffix elsewhere
 * ("3 failed"). @i18n-keys */
const METRIC_ROW_LABELS = {
  contributing: "Counted",
  not_default: "Not counted",
  not_shared: "Not counted",
  not_applicable: "N/A",
  failed: "Failed",
  unclassified: "Not counted",
} as const satisfies Record<ReachableRowState, string>;

/** Each state's badge colours. Kept apart from the two tables above, whose every value is a catalog key. */
const METRIC_ROW_TONES: Record<ReachableRowState, string> = {
  contributing: "text-feedback-success-primary border-feedback-success-primary/25 bg-feedback-success-primary/10",
  not_default: "text-default-secondary border-elevation-subtle-soft bg-elevation-hover",
  not_shared: "text-default-secondary border-elevation-subtle-soft bg-elevation-hover",
  not_applicable: "text-default-secondary border-elevation-subtle-soft bg-elevation-hover",
  failed: "text-feedback-error-primary border-feedback-error-primary/25 bg-feedback-error-primary/10",
  unclassified: "text-default-secondary border-elevation-subtle-soft bg-elevation-hover",
};

interface MetricRow extends MetricAggregate {
  state: MetricRowState;
  contribution?: number;
}

function buildMetricRows(
  aggregates: MetricAggregate[],
  contributingKeys: string[],
  excluded: MetricExclusion[],
  contributions: Record<string, number>,
): MetricRow[] {
  const counted = new Set(contributingKeys);
  // Run-level exclusions describe a run, not a metric, so they never become a row.
  // Filtered explicitly rather than relying on the sentinel key never matching.
  const excludedByKey = new Map(
    excluded.filter((e) => e.key !== RUN_LEVEL_EXCLUSION_KEY).map((e) => [e.key, e]),
  );

  const rows: MetricRow[] = aggregates.map((a) => {
    const ex = excludedByKey.get(a.key);
    const state: MetricRowState = counted.has(a.key)
      ? "contributing"
      : ex
        ? exclusionState(ex.reason)
        : "unclassified";
    return { ...a, state, contribution: contributions[a.key] };
  });

  // A selected metric can be excluded without producing any aggregate; it still
  // gets a row, so the headline's disclosure covers the metric that yielded nothing.
  const measured = new Set(aggregates.map((a) => a.key));
  for (const e of excluded) {
    // Same guard as `excludedByKey`: otherwise the run-level sentinel renders as a
    // fake "__run__" metric with N=0.
    if (e.key === RUN_LEVEL_EXCLUSION_KEY) continue;
    if (measured.has(e.key)) continue;
    rows.push({
      key: e.key,
      half: null,
      mean: null,
      p50: null,
      p95: null,
      min: null,
      max: null,
      count: 0,
      state: exclusionState(e.reason),
    });
  }
  // One order whatever the state, so an unmeasured metric does not move to the end.
  // By code point, the order the aggregates arrive in.
  return rows.sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));
}

/** A column header that explains itself on focus or hover; `notes` are the
 * sentences only some tables need, each its own paragraph. */
function ColumnHeader({ column, className, notes = [], children }: { column: keyof typeof METRIC_COLUMN_DESCRIPTIONS; className: string; notes?: string[]; children: ReactNode }) {
  const { t_i18n } = useFormatter();
  const description = t_i18n(METRIC_COLUMN_DESCRIPTIONS[column]);
  return (
    <th className={cn("font-medium uppercase tracking-wider pb-2", className)}>
      <InfoLabel
        content={
          notes.length === 0 ? (
            description
          ) : (
            <span className="block space-y-1">
              {[description, ...notes].map((sentence) => (
                <span key={sentence} className="block">{sentence}</span>
              ))}
            </span>
          )
        }
      >
        {children}
      </InfoLabel>
    </th>
  );
}

type MeanBasis = keyof typeof METRIC_MEAN_BASIS_NOTES;

/** Whether the run's value is computed otherwise than the Mean column: the
 * package pools the entries' counts or macro-averages the classes. */
function meanBasis(row: MetricAggregate): MeanBasis | null {
  return row.macro ? "macro" : row.pooled ? "pooled" : null;
}

/** A metric's value on the run page; a cost reads "--$" where cost data is masked. */
export function RunMetricValue({ metricKey, value, unit }: { metricKey: string; value: number | null; unit?: RunMetric["unit"] }) {
  const costDataAvailable = useCostDataAvailability();
  if (!costDataAvailable && isCostMetric(metricKey, unit)) return <MaskedCost />;
  return <>{formatRunMetricValue(metricKey, value, unit)}</>;
}

/** `showState` is off for telemetry, which composes no overall score: a "Not counted"
 * badge on each of its rows would say nothing the group's caption does not. */
function MetricRowsTable({ rows, showContribution, showState = true }: { rows: MetricRow[]; showContribution: boolean; showState?: boolean }) {
  const { t_i18n } = useFormatter();
  // Said once on the Mean header, for the kinds this table holds, rather than beside
  // each value, where it read as "this value is wrong".
  const bases = new Set(rows.map(meanBasis));
  const meanNotes = (Object.keys(METRIC_MEAN_BASIS_NOTES) as MeanBasis[])
    .filter((basis) => bases.has(basis))
    .map((basis) => t_i18n(METRIC_MEAN_BASIS_NOTES[basis]));
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-[11px]">
        <thead>
          <tr className="text-default-secondary text-left">
            <th className="font-medium uppercase tracking-wider pb-2 pr-3">{t_i18n("Metric")}</th>
            {showContribution && (
              <ColumnHeader column="contribution" className="px-3 text-right">{t_i18n("Contribution")}</ColumnHeader>
            )}
            <ColumnHeader column="mean" className="px-3 text-right" notes={meanNotes}>{t_i18n("Mean")}</ColumnHeader>
            <ColumnHeader column="p50" className="px-3 text-right">P50</ColumnHeader>
            <ColumnHeader column="p95" className="px-3 text-right">P95</ColumnHeader>
            <ColumnHeader column="min" className="px-3 text-right">{t_i18n("Min")}</ColumnHeader>
            <ColumnHeader column="max" className="px-3 text-right">{t_i18n("Max")}</ColumnHeader>
            <ColumnHeader column="n" className="pl-3 text-right">N</ColumnHeader>
          </tr>
        </thead>
        <tbody className="font-mono-plex">
          {rows.map((r) => {
            const basis = meanBasis(r);
            return (
              <tr key={r.key} className="border-t border-elevation-subtle-soft">
                <td className="py-1.5 pr-3 font-sans-plex">
                  <span className="flex items-center gap-1.5">
                    <MetricName metricKey={r.key} className={cn(r.state === "contributing" ? "text-default-primary" : "text-default-secondary")} />
                    {showState && (
                      <InfoLabel
                        content={t_i18n(METRIC_ROW_NOTES[r.state])}
                        className={cn("text-[9px] uppercase tracking-wider border rounded-sm px-1 py-px", METRIC_ROW_TONES[r.state])}
                      >
                        {t_i18n(METRIC_ROW_LABELS[r.state])}
                      </InfoLabel>
                    )}
                    {/* Plain text: the Mean header says what it means. */}
                    {basis && (
                      <span className="text-[9px] uppercase tracking-wider text-default-secondary">
                        {t_i18n(METRIC_MEAN_BASIS_LABELS[basis])}
                      </span>
                    )}
                  </span>
                </td>
                {showContribution && (
                  <td className={cn("py-1.5 px-3 text-right", r.contribution === undefined ? "text-default-secondary" : "text-feedback-success-primary")}>
                    {r.contribution === undefined ? "—" : r.contribution.toFixed(2)}
                  </td>
                )}
                <td className="py-1.5 px-3 text-right"><RunMetricValue metricKey={r.key} value={r.mean} unit={r.unit} /></td>
                <td className="py-1.5 px-3 text-right"><RunMetricValue metricKey={r.key} value={r.p50} unit={r.unit} /></td>
                <td className="py-1.5 px-3 text-right"><RunMetricValue metricKey={r.key} value={r.p95} unit={r.unit} /></td>
                <td className="py-1.5 px-3 text-right"><RunMetricValue metricKey={r.key} value={r.min} unit={r.unit} /></td>
                <td className="py-1.5 px-3 text-right"><RunMetricValue metricKey={r.key} value={r.max} unit={r.unit} /></td>
                <td className="py-1.5 pl-3 text-right text-default-secondary">{r.count}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

export function RunMetricsPanel({ run }: { run: EvaluationRun }) {
  const { t_i18n } = useFormatter();
  const { data, isLoading } = useRunMetricsAggregate(run.id);
  const [open, setOpen] = useState(false);

  const aggregates = useMemo(() => data?.aggregates || [], [data]);

  // Grouped by headline, never flattened: which metrics produced a number
  // has a different answer for each headline.
  const groups = useMemo(() => {
    const halves = [
      {
        half: "quality" as const,
        headline: qualityHeadline(run),
        keys: run.quality_metric_keys ?? [],
        excluded: run.quality_aggregation_excluded ?? [],
        contributions: run.quality_contributions ?? {},
      },
      {
        half: "performance" as const,
        headline: performanceHeadline(run),
        keys: run.performance_metric_keys ?? [],
        excluded: run.performance_aggregation_excluded ?? [],
        contributions: run.performance_contributions ?? {},
      },
    ].map((g) => ({
      ...g,
      rows: buildMetricRows(
        aggregates.filter((a) => a.half === g.half),
        g.keys,
        g.excluded,
        g.contributions,
      ),
      // Older runs have no persisted contributions. The column is omitted rather
      // than shown all "—" or fabricated here.
      hasContributions: Object.keys(g.contributions).length > 0,
      // Runs the comparison basis set aside. Performance only: quality is
      // absolute and per-run.
      setAside:
        g.half === "performance"
          ? (
              g.excluded.find(
                (e) =>
                  e.key === RUN_LEVEL_EXCLUSION_KEY &&
                  e.reason === "no_performance_data",
              )?.run_ids ?? []
            ).length
          : 0,
    }));
    return halves.filter((g) => g.rows.length > 0);
  }, [aggregates, run]);

  // Execution telemetry composing neither headline: kept visible for debugging,
  // but apart, so it is not mistaken for a metric left out of a headline.
  //
  // Falsy rather than `=== null`: a row whose `half` is `undefined` (dropped at the
  // serialisation boundary) must still land somewhere instead of vanishing.
  const otherRows = useMemo(
    () => buildMetricRows(aggregates.filter((a) => !a.half), [], [], {}),
    [aggregates],
  );

  if (isLoading || aggregates.length === 0) return null;

  return (
    <Card className="layer-1 bg-elevation-default backdrop-blur-sm border-elevation-subtle-soft">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center gap-2 px-4 py-3 text-left content-base font-semibold"
      >
        {open ? <Icon name="chevron-down" className="h-4 w-4 text-default-secondary" /> : <Icon name="chevron-right" className="h-4 w-4 text-default-secondary" />}
        <Icon name="chart-column" className="h-4 w-4 text-accent" />
        {t_i18n("Metrics")}
        <CountBadge variant="outline">{aggregates.length}</CountBadge>
      </button>
      {open && (
        <CardContent className="pt-0 space-y-5">
          {groups.map(({ headline, keys, rows, hasContributions, setAside }) => (
            <div key={headline.id} className="space-y-2">
              {/* The headline value sits on its group, so the rows below read as
                  the explanation of that number. */}
              <div className="flex items-baseline gap-2 flex-wrap">
                <span aria-hidden className="inline-block w-2 h-2 rounded-full self-center" style={{ backgroundColor: headlineDef(headline.id).color }} />
                <p className="content-compact font-semibold">{t_i18n(headline.label)}</p>
                <span className={cn("content-base font-bold font-sans-geologica", headlineColorClass(headline.value))}>
                  {headline.value === null ? t_i18n("N/A") : headline.value}
                </span>
                <span className="content-caption text-default-secondary">
                  {headline.value === null
                    ? run.predates_headlines
                      ? t_i18n(naReason(headline.id, run.status, run))
                      : t_i18n("no metric contributed")
                    : t_i18n("mean of {count} {metrics}", {
                        count: keys.length,
                        metrics: keys.length === 1 ? t_i18n("metric") : t_i18n("metrics"),
                      })}
                </span>
                <InfoTip content={t_i18n(headline.note)} label={t_i18n("What {score} is", { score: t_i18n(headline.label) })} />
              </div>
              {/* Shown on a scored run too, not only when the headline is N/A: the
                  comparison behind the number excluded runs. */}
              {setAside > 0 && (
                <p className="content-caption text-default-secondary">
                  {t_i18n(
                    "{count, plural, one {# run} other {# runs}} recorded no performance metric and were left out of this comparison.",
                    { count: setAside },
                  )}
                </p>
              )}
              <MetricRowsTable rows={rows} showContribution={hasContributions} />
            </div>
          ))}
          {otherRows.length > 0 && (
            <div className="space-y-2">
              <div className="flex items-baseline gap-2">
                <p className="content-compact font-semibold text-default-secondary">{t_i18n("Execution Telemetry")}</p>
                <span className="content-caption text-default-secondary">
                  {t_i18n("composes no overall score")}
                </span>
              </div>
              <MetricRowsTable rows={otherRows} showContribution={false} showState={false} />
            </div>
          )}
        </CardContent>
      )}
    </Card>
  );
}
