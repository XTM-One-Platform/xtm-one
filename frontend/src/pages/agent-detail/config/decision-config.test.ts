/**
 * A decision agent's labels on the General card - `yarn test:unit`.
 *
 * The draft is checked with the server's rules (`services/decision_agent.py`)
 * so Save is blocked on what the API would refuse, and it is written back into
 * `config.decision` without touching the agent's other config keys.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import { bundleLabelExamples, configWithDecision, decisionDraftErrors, decisionDraftFromConfig, type DecisionDraft } from "./decision-config.ts";

const stored = {
  other: { kept: true },
  decision: {
    choices: [
      { label: "still_malicious", description: "Still active" },
      { label: "not_confirmed", description: "No evidence" },
    ],
    confidence_floor: 0.8,
    model: "typesafe/jev-1.13",
    provider_id: "11111111-1111-1111-1111-111111111111",
  },
};

function draft(labels: string[], confidenceFloor = "", bundle: Partial<DecisionDraft> = {}): DecisionDraft {
  return {
    choices: labels.map((label) => ({ label, description: "" })),
    confidenceFloor,
    output: "json",
    labelPrefix: "",
    labelTypes: [],
    ...bundle,
  };
}

const onBundle = (labels: string[], labelPrefix = "", labelTypes: string[] = []) =>
  draft(labels, "", { output: "bundle_label", labelPrefix, labelTypes });

const codes = (d: DecisionDraft) => decisionDraftErrors(d).map((e) => e.code);

test("an agent without decision settings starts with two empty labels and no floor", () => {
  assert.deepEqual(decisionDraftFromConfig(null), draft(["", ""]));
  assert.deepEqual(decisionDraftFromConfig({ decision: "nonsense" }), draft(["", ""]));
});

test("the stored settings read into the draft", () => {
  const d = decisionDraftFromConfig(stored);
  assert.deepEqual(d.choices.map((c) => c.label), ["still_malicious", "not_confirmed"]);
  assert.equal(d.confidenceFloor, "0.8");
});

test("an untouched draft writes back the stored config unchanged", () => {
  assert.deepEqual(configWithDecision(stored, decisionDraftFromConfig(stored)), stored);
  assert.equal(
    JSON.stringify(configWithDecision(stored, decisionDraftFromConfig(stored))),
    JSON.stringify(stored),
    "same key order, so the General card is not dirty",
  );
});

test("an edit replaces the decision key only, keeping the other config keys and the decision model", () => {
  const next = configWithDecision(stored, { ...draft([" a ", "b"]), choices: [{ label: " a ", description: " first " }, { label: "b", description: "" }] });
  assert.deepEqual(next.other, { kept: true });
  assert.deepEqual(next.decision, {
    choices: [{ label: "a", description: "first" }, { label: "b", description: "" }],
    model: "typesafe/jev-1.13",
    provider_id: "11111111-1111-1111-1111-111111111111",
  });
});

test("a floor is written as a number, an empty one is left out", () => {
  assert.equal((configWithDecision(null, draft(["a", "b"], "0.65")).decision as { confidence_floor: number }).confidence_floor, 0.65);
  assert.ok(!("confidence_floor" in (configWithDecision(stored, draft(["a", "b"])).decision as object)));
});

test("a valid draft has no error", () => {
  assert.deepEqual(codes(draft(["still_malicious", "not-confirmed", "v1.2"], "0.8")), []);
  assert.deepEqual(codes(draft(["a", "b"], "")), []);
  assert.deepEqual(codes(draft(["a", "b"], "0")), []);
  assert.deepEqual(codes(draft(["a", "b"], "1")), []);
});

test("the label count is between 2 and 16", () => {
  assert.deepEqual(codes(draft(["a"])), ["count"]);
  assert.deepEqual(codes(draft(Array.from({ length: 17 }, (_, i) => `l${i}`))), ["count"]);
  assert.deepEqual(codes(draft(Array.from({ length: 16 }, (_, i) => `l${i}`))), []);
});

test("a label is named, well formed, unique and never 'uncertain'", () => {
  assert.deepEqual(codes(draft(["", "b"])), ["empty"]);
  assert.deepEqual(codes(draft(["has space", "b"])), ["invalid"]);
  assert.deepEqual(codes(draft(["_lead", "b"])), ["invalid"]);
  assert.deepEqual(codes(draft(["x".repeat(65), "b"])), ["invalid"]);
  assert.deepEqual(codes(draft(["Uncertain", "b"])), ["uncertain"]);
  const duplicate = decisionDraftErrors(draft(["a", "a"]));
  assert.deepEqual(duplicate, [{ code: "duplicate", values: { label: "a" }, index: 1 }]);
});

test("a description is at most 1000 characters", () => {
  const d: DecisionDraft = { ...draft([]), choices: [{ label: "a", description: "x".repeat(1001) }, { label: "b", description: "y".repeat(1000) }] };
  assert.deepEqual(decisionDraftErrors(d), [{ code: "description", values: { label: "a", max: 1000 }, index: 0 }]);
});

test("the floor is a number between 0 and 1", () => {
  assert.deepEqual(codes(draft(["a", "b"], "1.5")), ["floor"]);
  assert.deepEqual(codes(draft(["a", "b"], "-0.1")), ["floor"]);
  assert.deepEqual(codes(draft(["a", "b"], "abc")), ["floor"]);
});

test("an agent without an answer mode answers JSON, with no bundle fields", () => {
  const d = decisionDraftFromConfig(stored);
  assert.equal(d.output, "json");
  assert.equal(d.labelPrefix, "");
  assert.deepEqual(d.labelTypes, []);
});

test("the bundle answer mode reads and writes back unchanged", () => {
  const bundled = {
    decision: { ...stored.decision, output: "bundle_label", label_prefix: "decay-", label_types: ["indicator"] },
  };
  const d = decisionDraftFromConfig(bundled);
  assert.equal(d.output, "bundle_label");
  assert.equal(d.labelPrefix, "decay-");
  assert.deepEqual(d.labelTypes, ["indicator"]);
  assert.equal(JSON.stringify(configWithDecision(bundled, d)), JSON.stringify(bundled));
});

test("json writes no output key; bundle_label writes it, and the prefix and types only when set", () => {
  const json = configWithDecision({ decision: { output: "json" } }, draft(["a", "b"])).decision as Record<string, unknown>;
  assert.ok(!("output" in json));
  assert.ok(!("label_prefix" in json));
  assert.ok(!("label_types" in json));
  const bare = configWithDecision(null, onBundle(["a", "b"])).decision as Record<string, unknown>;
  assert.equal(bare.output, "bundle_label");
  assert.ok(!("label_prefix" in bare));
  assert.ok(!("label_types" in bare));
  const full = configWithDecision(null, onBundle(["a", "b"], " decay- ", ["indicator", "observed-data"])).decision as Record<string, unknown>;
  assert.equal(full.label_prefix, "decay-");
  assert.deepEqual(full.label_types, ["indicator", "observed-data"]);
});

test("switching back to json keeps the prefix and types for later", () => {
  const back = configWithDecision(null, draft(["a", "b"], "", { labelPrefix: "decay-", labelTypes: ["indicator"] })).decision as Record<string, unknown>;
  assert.ok(!("output" in back));
  assert.equal(back.label_prefix, "decay-");
  assert.deepEqual(back.label_types, ["indicator"]);
});

test("the bundle labels example carries the prefix and uncertain", () => {
  assert.deepEqual(bundleLabelExamples(onBundle(["still_malicious", "not_confirmed"], "decay-")), [
    "decay-still_malicious",
    "decay-not_confirmed",
    "decay-uncertain",
  ]);
  assert.deepEqual(bundleLabelExamples(onBundle(["a", ""])), ["a", "uncertain"]);
});

test("the bundle fields follow the server's rules in bundle_label mode only", () => {
  assert.deepEqual(codes(onBundle(["a", "b"], "decay:v1.-_", ["indicator", "x-opencti-text"])), []);
  assert.deepEqual(codes(onBundle(["a", "b"], "has space")), ["prefix"]);
  assert.deepEqual(codes(onBundle(["a", "b"], "x".repeat(33))), ["prefix"]);
  assert.deepEqual(decisionDraftErrors(onBundle(["a", "b"], "", ["Indicator"])), [{ code: "type", values: { type: "Indicator" } }]);
  assert.deepEqual(codes(onBundle(["a", "b"], "", Array.from({ length: 21 }, (_, i) => `t${i}`))), ["types"]);
  assert.deepEqual(codes(draft(["a", "b"], "", { labelPrefix: "has space", labelTypes: ["Indicator"] })), []);
});
