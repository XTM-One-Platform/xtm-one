import { test } from "node:test";
import assert from "node:assert/strict";
import { isOfferable, KIND_HINTS, KIND_LABELS } from "./ovhcloud-ai-endpoints-console.ts";

test("only a chat model is offered to the platform provider", () => {
  assert.equal(isOfferable("chat"), true);
  assert.equal(isOfferable("embedding"), false);
  assert.equal(isOfferable("other"), false);
});

test("every kind has a label and a hint", () => {
  assert.deepEqual(Object.keys(KIND_LABELS).sort(), ["chat", "embedding", "other"]);
  assert.deepEqual(Object.keys(KIND_HINTS).sort(), Object.keys(KIND_LABELS).sort());
});
