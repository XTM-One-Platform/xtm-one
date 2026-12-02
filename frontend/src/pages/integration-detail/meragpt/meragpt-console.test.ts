import { test } from "node:test";
import assert from "node:assert/strict";
import { formatRequestCost, requestIdFrom } from "./meragpt-console.ts";

test("a request id is the id MeraGPT answers with, trimmed; anything else reads nothing", () => {
  assert.equal(requestIdFrom("  req_01HZX9-abc  "), "req_01HZX9-abc");
  for (const bad of ["", "   ", "req 1", "../keys", "req/1", "a".repeat(201)]) {
    assert.equal(requestIdFrom(bad), null, bad);
  }
});

test("a request's cost keeps the fractions of a cent MeraGPT bills", () => {
  assert.equal(formatRequestCost(0.0000075), "$0.0000075");
  assert.equal(formatRequestCost(0.000012345), "$0.000012");
  assert.equal(formatRequestCost(0.004), "$0.004");
  assert.equal(formatRequestCost(0.25), "$0.2500");
  assert.equal(formatRequestCost(0), "$0");
  assert.equal(formatRequestCost(null), "—");
  assert.equal(formatRequestCost(-1), "—");
});
