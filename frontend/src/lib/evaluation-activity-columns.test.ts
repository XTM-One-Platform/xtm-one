import { test } from "node:test";
import assert from "node:assert/strict";

import {
  activityColumns,
  chosenActivityColumns,
  defaultActivityColumns,
  metricKeysToFetch,
  runCost,
  runMetricValue,
  shownColumns,
  toggledColumns,
} from "./evaluation-activity-columns.ts";
import type { MetricCatalogEntry } from "../types/index.ts";

const metric = (key: string, label: string, kind: "quality" | "performance" = "quality"): MetricCatalogEntry => ({
  key,
  label,
  kind,
  direction: "higher_is_better",
  default_contributor: false,
});

const STIX_CATALOG = [
  metric("stix.entity_prf", "Entity F1"),
  metric("stix.entity_prf.aligned", "Entity F1, Aligned"),
  metric("stix.relationship_prf", "Relationship F1"),
  metric("stix.semantic_validity", "Valid STIX 2.1"),
  metric("performance.latency.wall_clock", "Wall clock", "performance"),
];

test("a STIX evaluation offers its lead F1s first, then the overall scores and the cost, then its other quality metrics", () => {
  const keys = activityColumns("STIX_BUNDLE", STIX_CATALOG).map((c) => c.key);
  assert.deepEqual(keys, [
    "stix.bundle_f1",
    "stix.entity_prf",
    "stix.relationship_prf",
    "judge",
    "quality",
    "performance",
    "cost",
    "stix.entity_prf.aligned",
    "stix.semantic_validity",
  ]);
});

test("a derived metric is offered only when the catalogue holds both its parts", () => {
  const keys = activityColumns("STIX_BUNDLE", [metric("stix.entity_prf", "Entity F1")]).map((c) => c.key);
  assert.deepEqual(keys, ["stix.entity_prf", "judge", "quality", "performance", "cost"]);
});

test("a family that leads with no metric offers the overall scores first", () => {
  const keys = activityColumns("PROSE", [metric("prose.token_prf", "Word Overlap F1")]).map((c) => c.key);
  assert.deepEqual(keys, ["judge", "quality", "performance", "cost", "prose.token_prf"]);
});

test("a STIX evaluation shows its F1s by default, with the judge only when it is on", () => {
  assert.deepEqual(defaultActivityColumns("STIX_BUNDLE", false), [
    "stix.bundle_f1",
    "stix.entity_prf",
    "stix.relationship_prf",
    "performance",
  ]);
  assert.ok(defaultActivityColumns("STIX_BUNDLE", true).includes("judge"));
  assert.deepEqual(defaultActivityColumns("PROSE", false), ["judge", "quality", "performance"]);
  assert.deepEqual(defaultActivityColumns(null, true), ["judge", "quality", "performance"]);
});

test("the shown columns keep the tab's order, not the order they were picked in, and drop what is not offered", () => {
  const columns = activityColumns("STIX_BUNDLE", STIX_CATALOG);
  const shown = shownColumns(columns, ["judge", "stix.relationship_prf", "gone.metric", "stix.bundle_f1"]);
  assert.deepEqual(shown.map((c) => c.key), ["stix.bundle_f1", "stix.relationship_prf", "judge"]);
});

test("the runs list is asked for each chosen metric, a derived one through its parts", () => {
  assert.deepEqual(
    metricKeysToFetch(["stix.bundle_f1", "judge", "stix.entity_prf", "stix.semantic_validity"], "STIX_BUNDLE"),
    ["stix.entity_prf", "stix.relationship_prf", "stix.semantic_validity"],
  );
  assert.deepEqual(metricKeysToFetch(["judge", "quality", "performance", "cost"], "STIX_BUNDLE"), []);
});

test("Bundle F1 adds the entity and relationship counts up into one F1", () => {
  const run = {
    metric_values: { "stix.entity_prf": 90.91, "stix.relationship_prf": 25 },
    metric_counts: { "stix.entity_prf": [10, 11] as [number, number], "stix.relationship_prf": [1, 4] as [number, number] },
  };
  // 11 of 15: relationships weigh by their number, not as half the score.
  assert.equal(runMetricValue(run, "stix.bundle_f1", "STIX_BUNDLE"), 73.33);
  assert.equal(runMetricValue(run, "stix.entity_prf", "STIX_BUNDLE"), 90.91);
});

test("a figure the run does not have is null, never 0", () => {
  const run = { metric_values: { "stix.entity_prf": 90.91 }, metric_counts: { "stix.entity_prf": [10, 11] as [number, number] } };
  assert.equal(runMetricValue(run, "stix.relationship_prf", "STIX_BUNDLE"), null);
  assert.equal(runMetricValue(run, "stix.bundle_f1", "STIX_BUNDLE"), null);
  assert.equal(runMetricValue({}, "stix.entity_prf", "STIX_BUNDLE"), null);
});

test("the columns picked for the evaluation stand before the family's defaults, which follow its current family", () => {
  // Opened on an evaluation that has no family yet: the three overall scores.
  assert.deepEqual(chosenActivityColumns(null, null, false), ["judge", "quality", "performance"]);
  // Its family is set while the tab stays open: STIX's F1s, not the seed of before.
  assert.deepEqual(chosenActivityColumns(undefined, "STIX_BUNDLE", false), defaultActivityColumns("STIX_BUNDLE", false));
  // A pick, even of no column at all, is shown as it was made.
  assert.deepEqual(chosenActivityColumns(["quality"], "STIX_BUNDLE", true), ["quality"]);
  assert.deepEqual(chosenActivityColumns([], "STIX_BUNDLE", true), []);
});

test("a pick shows or hides one column, and drops the ones the tab no longer offers once it knows them", () => {
  assert.deepEqual(toggledColumns(["judge", "stix.entity_prf"], "quality"), ["judge", "stix.entity_prf", "quality"]);
  assert.deepEqual(toggledColumns(["judge", "stix.entity_prf"], "judge"), ["stix.entity_prf"]);
  // A retired metric left in the pick: kept while the catalogue is not in, dropped after.
  assert.deepEqual(toggledColumns(["gone.metric", "judge"], "quality"), ["gone.metric", "judge", "quality"]);
  const offered = activityColumns("STIX_BUNDLE", STIX_CATALOG).map((c) => c.key);
  assert.deepEqual(toggledColumns(["gone.metric", "judge"], "quality", offered), ["judge", "quality"]);
  // A pick made only of retired metrics is recovered by the next one.
  assert.deepEqual(toggledColumns(["gone.metric"], "stix.bundle_f1", offered), ["stix.bundle_f1"]);
});

test("a run's cost says when it adds up only part of its entries, and a run without one has none, never 0", () => {
  assert.deepEqual(runCost({ llm_cost: { total: 0.42, priced_entries: 10, entries: 10 } }), { total: 0.42, priced: 10, entries: 10, partial: false });
  assert.equal(runCost({ llm_cost: { total: 0.1, priced_entries: 8, entries: 10 } })?.partial, true);
  // A recorded zero (a free model) is a cost; an unpriced run has none.
  assert.equal(runCost({ llm_cost: { total: 0, priced_entries: 2, entries: 2 } })?.total, 0);
  assert.equal(runCost({ llm_cost: { total: null, priced_entries: 0, entries: 2 } }), null);
  assert.equal(runCost({}), null);
});
