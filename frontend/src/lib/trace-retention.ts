// SPDX-License-Identifier: Apache-2.0

/** Trace retention window, in days: the bounds of `trace_retention_days` (backend api/v1/settings.py, ObservabilityConfigUpdate). */
export const TRACE_RETENTION_DEFAULT_DAYS = 90;
export const MIN_TRACE_RETENTION_DAYS = 1;
export const MAX_TRACE_RETENTION_DAYS = 365;

/**
 * The window a field holds, or `null` when it cannot be saved: an empty field
 * goes back to the default, a whole number within the bounds is kept, anything
 * else (out of the bounds, a decimal, not a number) is refused as typed and
 * never clamped, so the field shows an inline error instead of a silent change.
 */
export function parseTraceRetentionDays(value: string): number | null {
  const trimmed = value.trim();
  if (trimmed === "") return TRACE_RETENTION_DEFAULT_DAYS;
  if (!/^\d+$/.test(trimmed)) return null;
  const parsed = Number.parseInt(trimmed, 10);
  if (parsed < MIN_TRACE_RETENTION_DAYS || parsed > MAX_TRACE_RETENTION_DAYS) return null;
  return parsed;
}

/** Archive of expired traces (#1535): bounds of `trace_archive_retention_days` and rules on `trace_archive_prefix`. */
export const TRACE_ARCHIVE_DEFAULT_DAYS = 365;
export const MIN_TRACE_ARCHIVE_DAYS = 1;
export const MAX_TRACE_ARCHIVE_DAYS = 3650;
export const TRACE_ARCHIVE_DEFAULT_PREFIX = "trace-archive/";

/** Same rules as `parseTraceRetentionDays`, over the archive bounds. */
export function parseTraceArchiveDays(value: string): number | null {
  const trimmed = value.trim();
  if (trimmed === "") return TRACE_ARCHIVE_DEFAULT_DAYS;
  if (!/^\d+$/.test(trimmed)) return null;
  const parsed = Number.parseInt(trimmed, 10);
  if (parsed < MIN_TRACE_ARCHIVE_DAYS || parsed > MAX_TRACE_ARCHIVE_DAYS) return null;
  return parsed;
}

/** The prefix to save, or `null` when the backend would refuse it; it must stay outside the live `traces/` objects. */
export function parseTraceArchivePrefix(value: string): string | null {
  const trimmed = value.trim();
  if (trimmed === "") return TRACE_ARCHIVE_DEFAULT_PREFIX;
  if (trimmed.length > 255 || !trimmed.endsWith("/") || trimmed.startsWith("/") || trimmed.startsWith("traces/")) return null;
  return trimmed;
}
