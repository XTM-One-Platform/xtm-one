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

/**
 * Operator overrides of a seeded built-in assignment (#5350).
 *
 * `GET /assignments/{id}/override` answers, per overridable field, the seeded
 * value, the operator's override when one is set, and the effective value the
 * runs use. These helpers order the fields, read their state and check an
 * edited value against the bounds the API enforces
 * (`backend/app/services/builtin_overrides.py`).
 */

import { MAX_ITERATIONS_CEILING } from "@/lib/constants";

/** One field of the override view. `override` is absent when the field follows the seed. */
export interface BuiltinOverrideField {
  seeded: unknown;
  effective: unknown;
  override?: unknown;
}

export interface BuiltinOverrideView {
  overridable: boolean;
  fields: Record<string, BuiltinOverrideField>;
  updated_at?: string | null;
}

/** The fields an operator edits as a whole number, with their bounds (mirror of the API). */
export const WHOLE_NUMBER_FIELDS: Record<string, { min: number; max: number }> = {
  max_iterations: { min: 1, max: MAX_ITERATIONS_CEILING },
  timeout_seconds: { min: 0, max: 3600 },
  max_retries: { min: 0, max: 10 },
  max_concurrent_runs: { min: 1, max: 50 },
};

/** Mirror of the backend's WORK_ITEM_MAX_CONCURRENT_RUNS: a work-item inbox's ceiling. */
const WORK_ITEM_MAX_CONCURRENT_RUNS = 10;

/** Display order of the fields; a field the API adds later is listed after them. */
const OVERRIDE_FIELD_ORDER = [
  "max_concurrent_runs",
  "max_iterations",
  "timeout_seconds",
  "retry_on_failure",
  "max_retries",
  "wait_policy",
] as const;

/** The view's fields in display order. */
export function orderedOverrideFields(view: BuiltinOverrideView | undefined): string[] {
  const names = Object.keys(view?.fields ?? {});
  const known = OVERRIDE_FIELD_ORDER.filter((name) => names.includes(name));
  const rest = names.filter((name) => !(OVERRIDE_FIELD_ORDER as readonly string[]).includes(name)).sort();
  return [...known, ...rest];
}

/** Whether the operator has set this field (it no longer follows the seed). */
export function isOverridden(field: BuiltinOverrideField | undefined): boolean {
  return !!field && Object.prototype.hasOwnProperty.call(field, "override");
}

/** How many fields the operator has set. */
export function overriddenCount(view: BuiltinOverrideView | undefined): number {
  return Object.values(view?.fields ?? {}).filter(isOverridden).length;
}

/** The upper bound of a whole-number field; a work-item inbox runs at most 10 items at once. */
export function wholeNumberMax(name: string, triggerType: string | null | undefined): number | null {
  const bounds = WHOLE_NUMBER_FIELDS[name];
  if (!bounds) return null;
  if (name === "max_concurrent_runs" && triggerType === "work_item") return WORK_ITEM_MAX_CONCURRENT_RUNS;
  return bounds.max;
}

/**
 * The edited text of a whole-number field as its value, or `null` when it is
 * not a whole number within the field's bounds. An empty `max_iterations`
 * means "inherit" and reads as `undefined` (sent as null).
 */
export function parseWholeNumber(
  name: string,
  text: string,
  triggerType?: string | null,
): number | null | undefined {
  const trimmed = text.trim();
  if (name === "max_iterations" && trimmed === "") return undefined;
  const bounds = WHOLE_NUMBER_FIELDS[name];
  const max = wholeNumberMax(name, triggerType);
  if (!bounds || max == null || !/^\d+$/.test(trimmed)) return null;
  const value = Number(trimmed);
  return value >= bounds.min && value <= max ? value : null;
}
