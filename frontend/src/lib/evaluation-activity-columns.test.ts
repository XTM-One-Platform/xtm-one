import { test } from "node:test";
import assert from "node:assert/strict";

import {
  activityColumns,
  chosenActivityColumns,
  defaultActivityColumns,
  metricKeysToFetch,
  readActivityColumns,
  runMetricValue,
  shownColumns,
  writeActivityColumns,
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

test("a STIX evaluation offers its lead F1s first, then the overall scores, then its other quality metrics", () => {
  const keys = activityColumns("STIX_BUNDLE", STIX_CATALOG).map((c) => c.key);
  assert.deepEqual(keys, [
    "stix.bundle_f1",
    "stix.entity_prf",
    "stix.relationship_prf",
    "judge",
    "quality",
    "performance",
    "stix.entity_prf.aligned",
    "stix.semantic_validity",
  ]);
});

test("a derived metric is offered only when the catalogue holds both its parts", () => {
  const keys = activityColumns("STIX_BUNDLE", [metric("stix.entity_prf", "Entity F1")]).map((c) => c.key);
  assert.deepEqual(keys, ["stix.entity_prf", "judge", "quality", "performance"]);
});

test("a family that leads with no metric offers the overall scores first", () => {
  const keys = activityColumns("PROSE", [metric("prose.token_prf", "Word Overlap F1")]).map((c) => c.key);
  assert.deepEqual(keys, ["judge", "quality", "performance", "prose.token_prf"]);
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
  assert.deepEqual(metricKeysToFetch(["judge", "quality", "performance"], "STIX_BUNDLE"), []);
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

test("the pick is kept per family, and a storage that refuses keeps nothing", () => {
  const store = new Map<string, string>();
  const fake = {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => void store.set(k, v),
  };
  Object.defineProperty(globalThis, "localStorage", { value: fake, configurable: true });
  try {
    assert.equal(readActivityColumns("STIX_BUNDLE"), null);
    writeActivityColumns("STIX_BUNDLE", ["judge", "stix.entity_prf"]);
    assert.deepEqual(readActivityColumns("STIX_BUNDLE"), ["judge", "stix.entity_prf"]);
    assert.equal(readActivityColumns("PROSE"), null);
    store.set("copilot-evaluation-activity-columns:PROSE", "{not json");
    assert.equal(readActivityColumns("PROSE"), null);

    fake.setItem = () => {
      throw new Error("QuotaExceededError");
    };
    assert.doesNotThrow(() => writeActivityColumns("PROSE", ["judge"]));
  } finally {
    Reflect.deleteProperty(globalThis, "localStorage");
  }
});

test("a family set after the tab opened brings its own columns, and a pick counts only for its family", () => {
  const store = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", {
    value: { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => void store.set(k, v) },
    configurable: true,
  });
  try {
    // Opened on an evaluation that has no family yet: the three overall scores.
    assert.deepEqual(chosenActivityColumns(null, null, false), ["judge", "quality", "performance"]);
    // Its family is set while the tab stays open: STIX's F1s, not the seed of before.
    assert.deepEqual(chosenActivityColumns(null, "STIX_BUNDLE", false), defaultActivityColumns("STIX_BUNDLE", false));
    // A pick made before the family was set does not stand for the new one.
    const pick = { family: null, keys: ["judge"] };
    assert.deepEqual(chosenActivityColumns(pick, "STIX_BUNDLE", true), defaultActivityColumns("STIX_BUNDLE", true));
    // A pick for the current family wins over the kept one and the defaults.
    store.set("copilot-evaluation-activity-columns:STIX_BUNDLE", JSON.stringify(["quality"]));
    assert.deepEqual(chosenActivityColumns(null, "STIX_BUNDLE", false), ["quality"]);
    assert.deepEqual(chosenActivityColumns({ family: "STIX_BUNDLE", keys: ["performance"] }, "STIX_BUNDLE", false), ["performance"]);
  } finally {
    Reflect.deleteProperty(globalThis, "localStorage");
  }
});
