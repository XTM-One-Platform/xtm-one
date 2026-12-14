import { describe, expect, it } from "vitest";

import {
  isOverridden,
  orderedOverrideFields,
  overriddenCount,
  parseWholeNumber,
  wholeNumberMax,
  type BuiltinOverrideView,
} from "./builtin-overrides";

const view: BuiltinOverrideView = {
  overridable: true,
  fields: {
    wait_policy: { seeded: null, effective: null },
    timeout_seconds: { seeded: 300, effective: 900, override: 900 },
    max_concurrent_runs: { seeded: 1, effective: 1 },
    max_iterations: { seeded: 40, effective: null, override: null },
    future_field: { seeded: 1, effective: 1 },
  },
};

describe("builtin overrides", () => {
  it("orders the known fields first, then the rest by name", () => {
    expect(orderedOverrideFields(view)).toEqual([
      "max_concurrent_runs",
      "max_iterations",
      "timeout_seconds",
      "wait_policy",
      "future_field",
    ]);
    expect(orderedOverrideFields(undefined)).toEqual([]);
  });

  it("counts an override set to null (inherit) as set", () => {
    expect(isOverridden(view.fields.max_iterations)).toBe(true);
    expect(isOverridden(view.fields.wait_policy)).toBe(false);
    expect(overriddenCount(view)).toBe(2);
  });

  it("caps a work-item inbox at 10 items in parallel", () => {
    expect(wholeNumberMax("max_concurrent_runs", "work_item")).toBe(10);
    expect(wholeNumberMax("max_concurrent_runs", "schedule")).toBe(50);
    expect(wholeNumberMax("retry_on_failure", "schedule")).toBeNull();
  });

  it("reads whole numbers within the API's bounds", () => {
    expect(parseWholeNumber("timeout_seconds", " 900 ")).toBe(900);
    expect(parseWholeNumber("timeout_seconds", "3601")).toBeNull();
    expect(parseWholeNumber("max_retries", "1.5")).toBeNull();
    expect(parseWholeNumber("max_concurrent_runs", "11", "work_item")).toBeNull();
    expect(parseWholeNumber("max_concurrent_runs", "11", "schedule")).toBe(11);
    expect(parseWholeNumber("max_concurrent_runs", "0")).toBeNull();
  });

  it("reads an empty max iterations as inherit", () => {
    expect(parseWholeNumber("max_iterations", "")).toBeUndefined();
    expect(parseWholeNumber("timeout_seconds", "")).toBeNull();
  });
});
