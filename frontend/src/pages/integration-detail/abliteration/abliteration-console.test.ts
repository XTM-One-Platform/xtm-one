import { test } from "node:test";
import assert from "node:assert/strict";
import { chartRows, parsedAmount, parsedPercent, spendShare } from "./abliteration-console.ts";

test("a spend limit is a positive amount with at most 6 decimals, as the API takes it", () => {
  assert.equal(parsedAmount("250"), 250);
  assert.equal(parsedAmount(" 12,5 "), 12.5);
  assert.equal(parsedAmount("0.000001"), 0.000001);
  for (const bad of ["", "0", "-5", "1.1234567", "1e3", "abc", "1234567890123"]) {
    assert.equal(parsedAmount(bad), "invalid", bad);
  }
});

test("the alert threshold is blank or a share from 0 to 100", () => {
  assert.equal(parsedPercent(""), null);
  assert.equal(parsedPercent("80"), 80);
  assert.equal(parsedPercent("101"), "invalid");
  assert.equal(parsedPercent("-1"), "invalid");
});

test("the month's spend over the limit is bounded to 0-100, none without a limit", () => {
  assert.equal(spendShare(50, 200), 25);
  assert.equal(spendShare(500, 200), 100);
  assert.equal(spendShare(50, null), null);
  assert.equal(spendShare(null, 200), null);
});

test("the cost series become the chart's rows, one per day and series", () => {
  assert.deepEqual(
    chartRows([
      { name: "Production", points: [{ x: "2026-11-01", y: 1.5 }, { x: "2026-11-02", y: 0 }] },
      { name: "Staging", points: [{ x: "2026-11-01", y: 0.25 }] },
    ]),
    [
      { date: "2026-11-01", model: "Production", cost: 1.5 },
      { date: "2026-11-02", model: "Production", cost: 0 },
      { date: "2026-11-01", model: "Staging", cost: 0.25 },
    ],
  );
});
