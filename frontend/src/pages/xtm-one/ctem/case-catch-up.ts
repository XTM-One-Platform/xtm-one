// SPDX-License-Identifier: Apache-2.0

/**
 * Where a New case stands in the CTEM loop's catch-up backlog (#2811), read from
 * `catch_up` and `catch_up_spent` of the case reads (#2345). A pass asks at most
 * one batch of cases, most urgent first (severity, then SLA), so during a large
 * sweep a New case may wait several passes: the list's Waits on cell and the
 * case page say so instead of "-". The pass count is an estimate ("about"): it
 * ignores the owner's queue headroom, which can push a case to a later pass.
 * Pure: the list cell, its sort, its CSV and the case page share it.
 */
import type { CtemCaseCatchUp, CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";

export type CaseCatchUp =
  /** Waiting for the loop's ask: its place in the backlog. */
  | { kind: "queued"; place: CtemCaseCatchUp }
  /** The loop asked its owner the most times it asks and no run took it: nothing will run it. */
  | { kind: "spent" }
  /** Not in the backlog, or not a New case. */
  | { kind: "none" };

const NONE: CaseCatchUp = { kind: "none" };

export function caseCatchUp(c: Pick<CtemCaseSummary, "state" | "catch_up" | "catch_up_spent">): CaseCatchUp {
  if (c.state !== "new") return NONE;
  if (c.catch_up) return { kind: "queued", place: c.catch_up };
  if (c.catch_up_spent) return { kind: "spent" };
  return NONE;
}

/** The labels of a catch-up reading, translated where drawn. @i18n-keys */
const CASE_CATCH_UP_LABELS = {
  queued: "CTEM loop: queued {position}/{backlog}",
  spent: "Not queued: asks spent",
  nextPass: "Asked by the next pass.",
  laterPass: "Asked in about {count, plural, one {# pass} other {# passes}}.",
  order: "Most urgent first: severity, then SLA.",
  askedBefore: "Asked {count, plural, one {# time} other {# times}}, no run yet",
  spentWhy: "The loop asked the case's owner the most times it asks and no run took the case. Start it by hand.",
} as const;

type Translate = (key: string, values?: Record<string, string | number>) => string;

/** The one-line reading: the queued place, or the asks-spent warning; null when there is none. */
export function caseCatchUpLabel(reading: CaseCatchUp, t: Translate): string | null {
  if (reading.kind === "queued") {
    return t(CASE_CATCH_UP_LABELS.queued, { position: reading.place.position, backlog: reading.place.backlog });
  }
  if (reading.kind === "spent") return t(CASE_CATCH_UP_LABELS.spent);
  return null;
}

/** Why: the pass that asks it (an estimate) and the order rule, or why nothing will run it. */
export function caseCatchUpHint(reading: CaseCatchUp, t: Translate): string | null {
  if (reading.kind === "spent") return t(CASE_CATCH_UP_LABELS.spentWhy);
  if (reading.kind !== "queued") return null;
  const ahead = reading.place.passes_ahead;
  const pass = ahead > 0 ? t(CASE_CATCH_UP_LABELS.laterPass, { count: ahead }) : t(CASE_CATCH_UP_LABELS.nextPass);
  return `${pass} ${t(CASE_CATCH_UP_LABELS.order)}`;
}

/** "Asked N times, no run yet" when the loop already asked the owner; null on a first ask. */
export function caseCatchUpAsked(reading: CaseCatchUp, t: Translate): string | null {
  if (reading.kind !== "queued" || reading.place.asked_before <= 0) return null;
  return t(CASE_CATCH_UP_LABELS.askedBefore, { count: reading.place.asked_before });
}

/** The CSV value: "queued 260/294", "asks spent" or "". */
export function caseCatchUpCsv(reading: CaseCatchUp): string {
  if (reading.kind === "queued") return `queued ${reading.place.position}/${reading.place.backlog}`;
  return reading.kind === "spent" ? "asks spent" : "";
}

/** The sort value: queued cases in backlog order, after the dated waits, the spent ones last. */
export function caseCatchUpSort(reading: CaseCatchUp): string {
  if (reading.kind === "queued") return `~queued ${String(reading.place.position).padStart(7, "0")}`;
  return reading.kind === "spent" ? "~~spent" : "";
}
