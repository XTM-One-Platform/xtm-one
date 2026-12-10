/**
 * Which size the payload notice states. Run with `yarn test:unit`.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import { payloadSizeBytes } from "./payload-size.ts";

test("a loaded chained prompt states the rebuilt prompt's size, not the stored delta's", () => {
  assert.equal(payloadSizeBytes({ loaded: true, metaSize: 3_000, loadedSize: 200_000 }), 200_000);
});

test("before loading, the row's size is stated", () => {
  assert.equal(payloadSizeBytes({ loaded: false, metaSize: 3_000, envelopeSize: 9_000, loadedSize: undefined }), 3_000);
  assert.equal(payloadSizeBytes({ loaded: false, metaSize: null, envelopeSize: 9_000 }), 9_000);
});

test("a loaded payload without a size falls back to the row's", () => {
  assert.equal(payloadSizeBytes({ loaded: true, metaSize: 3_000, loadedSize: null }), 3_000);
});
