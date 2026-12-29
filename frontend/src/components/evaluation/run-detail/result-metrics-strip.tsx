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

// An entry's own metric values, grouped by the headline each one feeds.

import { Icon } from "@filigran/design-system";
import { useState, useMemo } from "react";
import { useResultMetrics } from "@/hooks/api/useEvaluationApi";
import { Badge } from "@/components/ui/badge";
import { MetricName } from "@/components/evaluation/metric-name";
import { InfoLabel, InfoTip } from "@/components/ui/info-tip";
import { cn, formatPercentValue, formatMetricValue as formatCountValue } from "@/lib/utils";
import { useFormatter } from "@/i18n";
import { metricEntryDisplayName, headlineDef } from "@/lib/constants";
import { formatRunMetricValue } from "@/lib/run-metric-format";
import type { PersistedMetricResult, RunMetric, StixByTypePrfDetail, StixPerTypeEntry, StixPrfDetail } from "@/types";
import { RunMetricValue } from "./run-metrics-panel";

// Per-result metrics strip: scalar metrics for one result
// ---------------------------------------------------------------------------

/** The three buckets an entry's metrics fall into, in the run panel's order.
 *
 * Named after the headline each metric feeds: an entry has no headline of its own.
 * The headlines are computed across entries (and, for performance, across runs), so
 * a value here is one input to them, not a copy, and averaging the columns by eye
 * does not give the headline.
 */
const RESULT_METRIC_GROUPS: {
  id: keyof typeof RESULT_METRIC_GROUP_COPY;
  half: "quality" | "performance" | null;
}[] = [
  { id: "quality", half: "quality" },
  { id: "performance", half: "performance" },
  { id: "execution", half: null },
];

/** Each group's title and note, read by `t_i18n`: catalog keys `validate-i18n` checks,
 * kept apart from the colours above. @i18n-keys */
const RESULT_METRIC_GROUP_COPY = {
  quality: {
    title: "Quality",
    note: "Measured on this entry. Overall Quality is aggregated over the counted entries, from these and from the metrics only the run's Metrics panel shows.",
  },
  performance: {
    title: "Performance",
    note: "Measured on this entry, in native units. Overall Performance is aggregated over the counted entries, then normalised across this evaluation's runs.",
  },
  execution: {
    title: "Execution",
    note: "Execution telemetry. Composes neither headline.",
  },
} as const;

// PRF metric breakdown — precision/recall and TP/FP/FN read from the
// outcome's persisted `detail`, never recomputed and never combined across
// results.
// ---------------------------------------------------------------------------

type MetricDetailKind =
  | { kind: "diagnostic" }
  | { kind: "by_type"; detail: StixByTypePrfDetail }
  | { kind: "prf"; detail: StixPrfDetail }
  | { kind: "none" };

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

/** `typeof [] === "object"`, so an array would otherwise be read as a record:
 *  an array `classes` classifies as by-type and renders rows keyed "0", "1". */
function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Decide which breakdown shape a metric outcome's `detail` carries.
 *
 * The diagnostic shape is tested first: a malformed STIX prediction is persisted
 * as `status: "scored"` with value 0.0, so the `status !== "scored"` guard
 * does not exclude it, and it would otherwise reach a PRF renderer.
 *
 * Detection is structural, never keyed on the metric id: payload shape is a package
 * fact, and a list of known keys would misfile a metric named differently. Each
 * branch verifies every field it renders, so a partial payload yields no disclosure
 * instead of a half-empty one.
 */
function classifyMetricDetail(detail: unknown): MetricDetailKind {
  if (!isPlainObject(detail)) return { kind: "none" };
  const d = detail;
  if (typeof d.reason === "string") return { kind: "diagnostic" };
  if (!isFiniteNumber(d.precision) || !isFiniteNumber(d.recall) || !isFiniteNumber(d.f1)) {
    return { kind: "none" };
  }
  // Per-class counts are `classes`, `per_type` on an older result.
  const perClass = d.classes !== undefined ? d.classes : d.per_type;
  if (perClass !== undefined) {
    if (!isPlainObject(perClass)) return { kind: "none" };
    const entries = Object.values(perClass);
    // Each class must carry its own F1 to be listed: a macro breakdown without one
    // (classification's) shows its overall scores only.
    const complete =
      entries.length > 0 &&
      entries.every(
        (entry) =>
          isPlainObject(entry) &&
          isFiniteNumber(entry.tp) &&
          isFiniteNumber(entry.fp) &&
          isFiniteNumber(entry.fn) &&
          isFiniteNumber(entry.f1),
      );
    return complete
      ? {
          kind: "by_type",
          detail: {
            precision: d.precision,
            recall: d.recall,
            f1: d.f1,
            classes: perClass as Record<string, StixPerTypeEntry>,
          },
        }
      : { kind: "none" };
  }
  if (isFiniteNumber(d.tp) && isFiniteNumber(d.fp) && isFiniteNumber(d.fn)) {
    return { kind: "prf", detail: d as unknown as StixPrfDetail };
  }
  return { kind: "none" };
}

/** The names of a precision/recall breakdown's figures, read by `t_i18n`. @i18n-keys */
const PRF_LABELS = {
  precision: "Precision",
  recall: "Recall",
  f1: "F1",
  tp: "TP",
  fp: "FP",
  fn: "FN",
} as const;

/** What each figure of a precision/recall breakdown means, read by `t_i18n`. @i18n-keys */
const PRF_NOTES = {
  precision: "The share of the items in the answer that are expected.",
  recall: "The share of the expected items that the answer contains.",
  f1: "Precision and recall combined into one score (their harmonic mean): high only when both are.",
  tp: "True positives: expected items the answer contains.",
  fp: "False positives: items in the answer that are not expected.",
  fn: "False negatives: expected items the answer misses.",
  perClass: "One class on this entry (an entity type or a label): its own F1, then its true positives, false positives and false negatives.",
} as const;

function PrfScoreGrid({ precision, recall, f1 }: { precision: number; recall: number; f1: number }) {
  const { t_i18n } = useFormatter();
  const scores: ["precision" | "recall" | "f1", number][] = [
    ["precision", precision],
    ["recall", recall],
    ["f1", f1],
  ];
  return (
    <div className="grid grid-cols-3 gap-1">
      {scores.map(([label, value]) => (
        <div key={label} className="rounded-sm border border-elevation-subtle-soft bg-elevation-hover px-2 py-1">
          <p className="text-[9px] font-medium uppercase tracking-wider text-default-secondary">
            <InfoLabel content={t_i18n(PRF_NOTES[label])}>{t_i18n(PRF_LABELS[label])}</InfoLabel>
          </p>
          <p className="text-[11px] font-mono-plex">{formatPercentValue(value)}</p>
        </div>
      ))}
    </div>
  );
}

// The design system's feedback tokens, which read in both themes.
const PRF_COUNT_STYLE: Record<"tp" | "fp" | "fn", string> = {
  tp: "border-feedback-success-primary/30 text-feedback-success-primary",
  fp: "border-feedback-warning-primary/30 text-feedback-warning-primary",
  fn: "border-feedback-error-primary/30 text-feedback-error-primary",
};

function PrfCounts({ tp, fp, fn }: { tp: number; fp: number; fn: number }) {
  const { t_i18n } = useFormatter();
  const counts: ["tp" | "fp" | "fn", number][] = [
    ["tp", tp],
    ["fp", fp],
    ["fn", fn],
  ];
  return (
    <div className="flex items-center gap-1.5">
      {counts.map(([label, value]) => (
        <InfoLabel key={label} content={t_i18n(PRF_NOTES[label])}>
          <Badge variant="outline" className={cn("text-[9px]", PRF_COUNT_STYLE[label])}>
            {t_i18n(PRF_LABELS[label])} {formatCountValue(value)}
          </Badge>
        </InfoLabel>
      ))}
    </div>
  );
}

function ByTypePrfRows({ perType }: { perType: Record<string, StixPerTypeEntry> }) {
  const { t_i18n } = useFormatter();
  // Arrival order: the backend already sorts the classes, and reordering here would
  // not match the stored payload.
  return (
    <div className="space-y-1">
      {Object.entries(perType).map(([stixType, entry]) => (
        <div
          key={stixType}
          className="flex items-center gap-2 rounded-sm border border-elevation-subtle-soft bg-elevation-hover px-2 py-1"
        >
          <InfoLabel content={t_i18n(PRF_NOTES.perClass)} className="text-[11px] font-mono-plex break-all">{stixType}</InfoLabel>
          <span className="ml-auto text-[11px] font-mono-plex">{formatPercentValue(entry.f1)}</span>
          <PrfCounts tp={entry.tp} fp={entry.fp} fn={entry.fn} />
        </div>
      ))}
    </div>
  );
}

function MetricCell({ metric, detail }: { metric: RunMetric; detail: unknown }) {
  const { t_i18n } = useFormatter();
  const [open, setOpen] = useState(false);
  const classified = useMemo(() => classifyMetricDetail(detail), [detail]);

  const label = (
    <MetricName metricKey={metric.key} entryLabel={metric.entry_label} className="text-[11px] text-default-secondary break-all" />
  );
  const value = (
    <span className="text-[11px] font-mono-plex break-all text-right">
      <RunMetricValue metricKey={metric.key} value={metric.value} unit={metric.unit} />
    </span>
  );

  if (classified.kind !== "prf" && classified.kind !== "by_type") {
    return (
      <div className="flex items-baseline justify-between gap-2 rounded-sm border border-elevation-subtle-soft bg-elevation-hover px-2.5 py-1.5">
        {label}
        {value}
      </div>
    );
  }

  return (
    <div
      className={cn(
        "rounded-sm border border-elevation-subtle-soft bg-elevation-hover",
        // Full row while open: squeezed into one column of the two-column grid,
        // the breakdown is unreadable.
        open && "sm:col-span-2",
      )}
    >
      {/* The name stays outside the toggle: it explains itself on focus, and a
          focusable element inside a button is unreachable. */}
      <div className="flex w-full items-baseline justify-between gap-2 px-2.5 py-1.5">
        {label}
        <button
          type="button"
          onClick={() => setOpen(!open)}
          aria-expanded={open}
          aria-label={t_i18n("{value}: show the precision, recall and counts of {metric}", {
            value: formatRunMetricValue(metric.key, metric.value, metric.unit),
            metric: metricEntryDisplayName(metric.key, t_i18n, metric.entry_label),
          })}
          className="flex items-baseline gap-1.5 rounded-sm focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-focus"
        >
          {value}
          {open ? (
            <Icon name="chevron-down" className="h-3 w-3 shrink-0 text-default-secondary" />
          ) : (
            <Icon name="chevron-right" className="h-3 w-3 shrink-0 text-default-secondary" />
          )}
        </button>
      </div>
      {open && (
        <div className="space-y-1.5 border-t border-elevation-subtle-soft px-2.5 py-2">
          <PrfScoreGrid
            precision={classified.detail.precision}
            recall={classified.detail.recall}
            f1={classified.detail.f1}
          />
          {classified.kind === "prf" ? (
            <PrfCounts tp={classified.detail.tp} fp={classified.detail.fp} fn={classified.detail.fn} />
          ) : (
            <ByTypePrfRows perType={classified.detail.classes} />
          )}
        </div>
      )}
    </div>
  );
}

export function ResultMetricsStrip({
  runId,
  resultId,
  metricResults,
}: {
  runId: string;
  resultId: string;
  metricResults?: Record<string, PersistedMetricResult> | null;
}) {
  const { t_i18n } = useFormatter();
  const { data } = useResultMetrics(runId, resultId);
  // A metric whose entry value means nothing on its own stays at run level: the
  // package says so, the page does not decide by key.
  const metrics = useMemo(() => (data || []).filter((m) => m.shown_on_entry !== false), [data]);

  // Same split as the run-level Metrics panel, from the same server-side
  // classification, so the reader sees which metrics feed each headline.
  //
  // Falsy rather than `=== null` for the last bucket, as in the run panel: a metric
  // whose half cannot be read must land somewhere rather than vanish.
  const groups = useMemo(
    () =>
      RESULT_METRIC_GROUPS.map((g) => ({
        ...g,
        rows: metrics.filter((m) => (g.half === null ? !m.half : m.half === g.half)),
      })).filter((g) => g.rows.length > 0),
    [metrics],
  );

  if (metrics.length === 0) return null;

  // Exact key match only: the strip iterates the rows, so an orphaned payload key
  // cannot be adopted by a neighbouring metric.
  const detailFor = (key: string): unknown =>
    metricResults && Object.prototype.hasOwnProperty.call(metricResults, key)
      ? metricResults[key]?.detail
      : undefined;

  return (
    <div className="rounded-sm border border-elevation-subtle-soft bg-elevation-hover px-3 py-2">
      <div className="flex items-center gap-2 mb-2 content-compact font-medium text-default-secondary uppercase tracking-wider">
        <Icon name="chart-column" className="h-3.5 w-3.5 text-accent" />
        {t_i18n("Metrics")}
      </div>
      {/* A boxed cell per metric, like the Parameters panel: the border marks
          where one metric ends. */}
      <div className="space-y-4">
        {groups.map((g) => (
          <div key={g.id} className="space-y-1.5">
            <div className="flex items-center gap-1.5">
              {/* The headline's own colour marks the group it feeds; execution feeds none. */}
              <span
                className={cn(
                  "content-caption font-medium uppercase tracking-wider",
                  g.half === null ? "text-default-secondary" : headlineDef(g.half).textClass,
                )}
              >
                {t_i18n(RESULT_METRIC_GROUP_COPY[g.id].title)}
              </span>
              <InfoTip
                content={t_i18n(RESULT_METRIC_GROUP_COPY[g.id].note)}
                label={t_i18n("What the {group} group shows", { group: t_i18n(RESULT_METRIC_GROUP_COPY[g.id].title) })}
              />
            </div>
            <div className="grid gap-1 sm:grid-cols-2">
              {g.rows.map((m) => (
                <MetricCell key={m.key} metric={m} detail={detailFor(m.key)} />
              ))}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
