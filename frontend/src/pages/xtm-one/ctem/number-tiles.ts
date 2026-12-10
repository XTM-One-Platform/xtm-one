// SPDX-License-Identifier: Apache-2.0

/**
 * The figures of the home number tiles (#4492), pure so each tile and the list
 * it opens agree: overdue cases by state (the Cases list's own `overdue`
 * flag), signals kept in scope in the last 72 h against the 72 h before
 * (signal counts by recorded hour and state, rolling windows from the current
 * hour, so the tile reads 72 h whatever the time of day), and cases resolved in the last
 * day against the day before (the case's `state_since`).
 */
import type { CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import type { CtemSignalCountRow } from "@/hooks/api/useCtemSignalsApi";

import { signalsHref } from "./loop/signals-route";

const HOUR_MS = 3600 * 1000;
const DAY_MS = 24 * HOUR_MS;

/** The hourly buckets the 72 h tile sums: the current hour and the 71 before it. */
const NEW_SIGNALS_HOURS = 72;

/** The start (ISO) of the 72 h window {@link tileFigures} counts at `now`: the first hour bucket it sums. */
export function newSignalsSince(now: number): string {
  return new Date(Math.floor(now / HOUR_MS) * HOUR_MS - (NEW_SIGNALS_HOURS - 1) * HOUR_MS).toISOString();
}

/**
 * The list the "New signals in scope (72 h)" tile opens (#4492, retest FAIL of #4501: it opened every
 * to-validate signal): the in-scope stage view, created in the tile's own window, so its total is the figure.
 */
export function newSignalsHref(now: number): string {
  return signalsHref({ state: "in_scope", recordedSince: newSignalsSince(now) });
}

export interface TileFigures {
  overdue: { total: number; byState: Partial<Record<string, number>> };
  newSignals: { current: number; previous: number; received: number; daily: number[] };
  resolved: { lastDay: number; dayBefore: number; window: number };
}

export function tileFigures({
  cases,
  hourRows,
  now,
  inScope,
  dueFlags,
}: {
  cases: readonly Pick<CtemCaseSummary, "state" | "state_since" | "due_at" | "accepted_until">[];
  /** Signal counts by `recorded_hour` and `state`, the last 7 days at least. */
  hourRows: readonly CtemSignalCountRow[];
  now: number;
  inScope: readonly string[];
  dueFlags: (c: Pick<CtemCaseSummary, "state" | "due_at" | "accepted_until">, now: number) => string[];
}): TileFigures {
  const byState: Partial<Record<string, number>> = {};
  let overdueTotal = 0;
  let lastDay = 0;
  let dayBefore = 0;
  let window = 0;
  for (const c of cases) {
    if (dueFlags(c, now).includes("overdue")) {
      overdueTotal += 1;
      byState[c.state] = (byState[c.state] ?? 0) + 1;
    }
    if (c.state === "resolved" && c.state_since) {
      const age = now - Date.parse(c.state_since);
      if (age >= 0 && age < DAY_MS) lastDay += 1;
      else if (age >= DAY_MS && age < 2 * DAY_MS) dayBefore += 1;
      if (age >= 0 && age < 30 * DAY_MS) window += 1;
    }
  }

  // Signals by UTC hour, rolling from the current hour: the last 72 h against the 72 h before, and seven
  // 24 h slices for the trend.
  const currentHour = Math.floor(now / HOUR_MS) * HOUR_MS;
  const daily = Array.from({ length: 7 }, () => 0);
  let current = 0;
  let previous = 0;
  let received = 0;
  for (const row of hourRows) {
    if (!row.recorded_hour) continue;
    const hour = Math.floor(Date.parse(row.recorded_hour) / HOUR_MS) * HOUR_MS;
    const ago = Math.round((currentHour - hour) / HOUR_MS);
    if (ago < 0) continue;
    const kept = row.state != null && inScope.includes(row.state);
    if (ago < NEW_SIGNALS_HOURS) {
      received += row.count;
      if (kept) current += row.count;
    } else if (ago < 144 && kept) {
      previous += row.count;
    }
    if (kept && ago < 168) daily[6 - Math.floor(ago / 24)] += row.count;
  }
  return {
    overdue: { total: overdueTotal, byState },
    newSignals: { current, previous, received, daily },
    resolved: { lastDay, dayBefore, window },
  };
}
