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
 * The reason line a run shows next to its status (the run card, its
 * lightweight row, a delegation step of the run page).
 *
 * A bulk cancel of runs not started writes `Cancelled by <actor>` in the run's
 * `error` (`backend/app/services/run_bulk_cancel.py`, `cancel_reason`). That is
 * a deliberate act, not a failure: it reads in the app language and in the
 * neutral tone, like the run the platform interrupted.
 *
 * A skipped run never ran: it is not a failure either. Its `error` is often a
 * machine reason code (`stall_gone`, `case_not_open`) and its `result_summary`
 * the sentence a person reads (#5708), so its line reads the summary in the
 * neutral tone and the code stays a support fact (`runReasonCode`). Every
 * other error is the run's own words and keeps the error tone.
 */

const CANCELLED_BY = /^Cancelled by (.+)$/s;

interface RunReason {
  status?: string | null;
  outcome?: string | null;
  error: string | null;
  result_summary?: string | null;
}

type Translate = (id: string, values?: Record<string, string | number>) => string;

/** The human reason of a skipped run: its summary when it has one, else `null`. */
function skippedSummary(run: RunReason): string | null {
  if (run.status !== "skipped") return null;
  const summary = run.result_summary?.trim();
  return summary ? summary : null;
}

/**
 * The reason in the app language: a bulk cancel is localised, a skipped run
 * reads its summary, anything else is shown as written.
 */
export function runErrorText(run: RunReason, t_i18n: Translate): string {
  const skipped = skippedSummary(run);
  if (skipped) return skipped;
  const error = run.error ?? "";
  const cancelled = run.status === "cancelled" ? CANCELLED_BY.exec(error) : null;
  return cancelled ? t_i18n("Cancelled by {actor}", { actor: cancelled[1] }) : error;
}

/** True when the reason reads neutral: a cancelled or skipped run, or one the platform interrupted. */
export function runErrorIsNeutral(run: RunReason): boolean {
  return run.status === "cancelled" || run.status === "skipped" || run.outcome === "interrupted";
}

/**
 * The machine reason code of a skipped run whose line reads its summary
 * (`stall_gone`), for a support fact; `null` when the line already shows the
 * error itself.
 */
export function runReasonCode(run: RunReason): string | null {
  const error = run.error?.trim();
  if (!error || !skippedSummary(run) || error === skippedSummary(run)) return null;
  return error;
}

/** True when the run's reason line is its summary: a surface that already shows the summary skips the reason. */
export function runReasonIsSummary(run: RunReason): boolean {
  return skippedSummary(run) !== null;
}

/**
 * True when the run page shows the neutral reason card: a cancelled,
 * skipped or interrupted run with a reason to read, its `error` or, for a
 * skipped run, its summary alone (a duplicate event skip writes no `error`).
 */
export function runHasNeutralReason(run: RunReason): boolean {
  return runErrorIsNeutral(run) && (Boolean(run.error?.trim()) || runReasonIsSummary(run));
}
