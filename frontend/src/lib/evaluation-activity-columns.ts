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

// The pickable columns of an evaluation's Activity tab, its pure part: which ones it offers
// (the three overall scores, the run's cost and the family's quality metrics), which it shows before
// anyone picks (the metrics the family's pages lead with: STIX Bundle, Entity and
// Relationship F1), what it asks the runs list for, and the value a run shows in each.
// A pick is kept on the evaluation, the same for everyone who opens it.

import type { EvaluationRun, MetricCatalogEntry } from "../types/index.ts";
import { HEADLINE_METRICS } from "./evaluation-comparability.ts";
import { DERIVED_METRICS, pooled, type Counts } from "./evaluation-compare.ts";

/** The three overall scores, each a column of its own. */
const HEADLINE_COLUMNS = ["judge", "quality", "performance"] as const;
type HeadlineColumn = (typeof HEADLINE_COLUMNS)[number];

/** The run's estimated LLM cost: offered to every family, shown only once picked. */
export const COST_COLUMN = "cost";

export interface ActivityColumn {
  /** An overall score (`HeadlineColumn`), `COST_COLUMN` or a quality metric's key. */
  key: string;
  headline: boolean;
  /** A metric's English label from the catalogue, or a derived metric's own: the name
   *  shown when the platform's table names none. */
  label?: string;
}

function isHeadlineColumn(key: string): key is HeadlineColumn {
  return (HEADLINE_COLUMNS as readonly string[]).includes(key);
}

function leadMetrics(family: string | null | undefined): string[] {
  return (family && HEADLINE_METRICS[family]) || [];
}

function derivedMetrics(family: string | null | undefined) {
  return (family && DERIVED_METRICS[family]) || [];
}

/**
 * The columns the tab offers, in the order it draws them: the family's lead metrics,
 * the three overall scores, the cost, then the family's other quality metrics. A derived metric
 * (STIX Bundle F1) is offered when the catalogue holds both its parts.
 */
export function activityColumns(
  family: string | null | undefined,
  catalog: readonly MetricCatalogEntry[],
): ActivityColumn[] {
  const quality = catalog.filter((m) => m.kind === "quality");
  const metrics: ActivityColumn[] = [
    ...derivedMetrics(family)
      .filter((d) => d.parts.every((part) => quality.some((m) => m.key === part)))
      .map((d) => ({ key: d.key, headline: false, label: d.label })),
    ...quality.map((m) => ({ key: m.key, headline: false, label: m.label })),
  ];
  const lead = leadMetrics(family);
  const leading = lead
    .map((key) => metrics.find((m) => m.key === key))
    .filter((m): m is ActivityColumn => !!m);
  return [
    ...leading,
    ...HEADLINE_COLUMNS.map((key) => ({ key, headline: true })),
    { key: COST_COLUMN, headline: false },
    ...metrics.filter((m) => !lead.includes(m.key)),
  ];
}

/**
 * The columns shown before anyone picks: the family's lead metrics, the judge's
 * score when the judge is on, and Overall Performance (Overall Quality is the lead
 * metrics' mean). A family that leads with none shows the three overall scores.
 */
export function defaultActivityColumns(family: string | null | undefined, judgeOn: boolean): string[] {
  const lead = leadMetrics(family);
  if (!lead.length) return [...HEADLINE_COLUMNS];
  return [...lead, ...(judgeOn ? ["judge"] : []), "performance"];
}

/**
 * The chosen columns: the ones picked for the evaluation, shared by everyone who opens
 * it, else its family's defaults. Read on every render, so a family or a judge setting
 * that changes while the tab is open brings its own columns: a family change clears the
 * pick, which named the former family's metrics.
 */
export function chosenActivityColumns(
  picked: readonly string[] | null | undefined,
  family: string | null | undefined,
  judgeOn: boolean,
): string[] {
  return picked ? [...picked] : defaultActivityColumns(family, judgeOn);
}

/**
 * The columns after showing or hiding `key`. Given the columns the tab offers (once the
 * family's catalogue is in), the ones it no longer offers are dropped: a retired metric
 * or a key of another family does not stay in the evaluation's pick unseen.
 */
export function toggledColumns(current: readonly string[], key: string, offered?: readonly string[]): string[] {
  const kept = offered ? current.filter((k) => offered.includes(k)) : [...current];
  return kept.includes(key) ? kept.filter((k) => k !== key) : [...kept, key];
}

/** The offered columns that `chosen` names, in the tab's order. */
export function shownColumns(columns: readonly ActivityColumn[], chosen: readonly string[]): ActivityColumn[] {
  return columns.filter((column) => chosen.includes(column.key));
}

/** The quality metrics to ask the runs list for: each chosen metric, a derived one through
 *  its parts. Read from the choice alone, so it holds before the catalogue arrives; the
 *  server ignores a key that is not a quality metric. */
export function metricKeysToFetch(chosen: readonly string[], family: string | null | undefined): string[] {
  const keys = new Set<string>();
  for (const key of chosen) {
    if (isHeadlineColumn(key) || key === COST_COLUMN) continue;
    const derived = derivedMetrics(family).find((d) => d.key === key);
    for (const part of derived ? derived.parts : [key]) keys.add(part);
  }
  return [...keys].sort();
}

/**
 * A run's figure on a metric column (0-100, two decimals), or `null` when it has none.
 * A derived metric adds its parts' counts up into one F1, the comparison page's rule.
 */
export function runMetricValue(
  run: Pick<EvaluationRun, "metric_values" | "metric_counts">,
  key: string,
  family: string | null | undefined,
): number | null {
  const derived = derivedMetrics(family).find((d) => d.key === key);
  if (!derived) return run.metric_values?.[key] ?? null;
  const parts = derived.parts.map((part) => run.metric_counts?.[part]);
  if (parts.some((counts) => !counts)) return null;
  const value = pooled(parts as Counts[]);
  return value === null ? null : Math.round(value * 100) / 100;
}

/**
 * A run's cost as the tab shows it, or `null` when none of its counted entries has a
 * recorded one. `partial` when only some of them have: the total then adds up those.
 */
export function runCost(run: Pick<EvaluationRun, "llm_cost">): { total: number; priced: number; entries: number; partial: boolean } | null {
  const cost = run.llm_cost;
  if (!cost || cost.total === null) return null;
  return { total: cost.total, priced: cost.priced_entries, entries: cost.entries, partial: cost.priced_entries < cost.entries };
}
