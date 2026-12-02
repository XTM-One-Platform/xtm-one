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

// The score columns of an evaluation's Activity tab, its pure part: which ones it offers
// (the three overall scores and the family's quality metrics), which it shows before the
// viewer picks (the metrics the family's pages lead with: STIX Bundle, Entity and
// Relationship F1), what it asks the runs list for, and the value a run shows in each.

import type { EvaluationRun, MetricCatalogEntry } from "../types/index.ts";
import { HEADLINE_METRICS } from "./evaluation-comparability.ts";
import { DERIVED_METRICS, pooled, type Counts } from "./evaluation-compare.ts";

/** The three overall scores, each a column of its own. */
const HEADLINE_COLUMNS = ["judge", "quality", "performance"] as const;
type HeadlineColumn = (typeof HEADLINE_COLUMNS)[number];

export interface ActivityColumn {
  /** An overall score (`HeadlineColumn`) or a quality metric's key. */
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
 * the three overall scores, then the family's other quality metrics. A derived metric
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
    ...metrics.filter((m) => !lead.includes(m.key)),
  ];
}

/**
 * The columns shown before the viewer picks: the family's lead metrics, the judge's
 * score when the judge is on, and Overall Performance (Overall Quality is the lead
 * metrics' mean). A family that leads with none shows the three overall scores.
 */
export function defaultActivityColumns(family: string | null | undefined, judgeOn: boolean): string[] {
  const lead = leadMetrics(family);
  if (!lead.length) return [...HEADLINE_COLUMNS];
  return [...lead, ...(judgeOn ? ["judge"] : []), "performance"];
}

/** A pick the viewer made during this visit, with the family it was made for. */
export interface ActivityColumnPick {
  family: string | null;
  keys: string[];
}

/**
 * The chosen columns: the viewer's pick of this visit when it was made for the
 * evaluation's current family, else the pick kept for that family, else its defaults.
 * Read on every render, so a family or a judge setting that changes while the tab is
 * open brings its own columns instead of the ones seeded when it opened.
 */
export function chosenActivityColumns(
  pick: ActivityColumnPick | null,
  family: string | null | undefined,
  judgeOn: boolean,
): string[] {
  if (pick && pick.family === (family ?? null)) return pick.keys;
  return readActivityColumns(family) ?? defaultActivityColumns(family, judgeOn);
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
    if (isHeadlineColumn(key)) continue;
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

const STORAGE_PREFIX = "copilot-evaluation-activity-columns:";

/** The columns this viewer picked for a family's evaluations, or `null` when none was kept. */
export function readActivityColumns(family: string | null | undefined): string[] | null {
  try {
    const raw = globalThis.localStorage?.getItem(STORAGE_PREFIX + (family ?? ""));
    const parsed: unknown = raw ? JSON.parse(raw) : null;
    return Array.isArray(parsed) && parsed.every((key) => typeof key === "string") ? parsed : null;
  } catch {
    return null;
  }
}

/** Keeps the viewer's columns for a family's evaluations, on this browser. */
export function writeActivityColumns(family: string | null | undefined, keys: readonly string[]): void {
  try {
    globalThis.localStorage?.setItem(STORAGE_PREFIX + (family ?? ""), JSON.stringify(keys));
  } catch {
    // Storage refused (private window, quota): the pick holds for this visit only.
  }
}
