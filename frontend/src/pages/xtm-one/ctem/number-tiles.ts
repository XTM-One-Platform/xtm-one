// SPDX-License-Identifier: Apache-2.0

/**
 * The figures of the home number tiles (#4492), pure so each tile and the list
 * it opens agree: overdue cases by state (the Cases list's own `overdue`
 * flag), signals kept in scope in the last 72 h against the 72 h before
 * (signal counts by recorded day and state), and cases resolved in the last
 * day against the day before (the case's `state_since`).
 */
import type { CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import type { CtemSignalCountRow } from "@/hooks/api/useCtemSignalsApi";

const HOUR_MS = 3600 * 1000;
const DAY_MS = 24 * HOUR_MS;

export interface TileFigures {
  overdue: { total: number; byState: Partial<Record<string, number>> };
  newSignals: { current: number; previous: number; received: number; daily: number[] };
  resolved: { lastDay: number; dayBefore: number; window: number };
}

export function tileFigures({
  cases,
  dayRows,
  now,
  inScope,
  dueFlags,
}: {
  cases: readonly Pick<CtemCaseSummary, "state" | "state_since" | "due_at" | "accepted_until">[];
  dayRows: readonly CtemSignalCountRow[];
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

  // Signals by UTC day: the last three days against the three before, and the seven last days for the trend.
  const startOfToday = Math.floor(now / DAY_MS) * DAY_MS;
  const daily = Array.from({ length: 7 }, () => 0);
  let current = 0;
  let previous = 0;
  let received = 0;
  for (const row of dayRows) {
    if (!row.recorded_day) continue;
    const day = Math.floor(Date.parse(row.recorded_day) / DAY_MS) * DAY_MS;
    const ago = Math.round((startOfToday - day) / DAY_MS);
    const kept = row.state != null && inScope.includes(row.state);
    if (ago >= 0 && ago < 3) {
      received += row.count;
      if (kept) current += row.count;
    } else if (ago >= 3 && ago < 6 && kept) {
      previous += row.count;
    }
    if (kept && ago >= 0 && ago < 7) daily[6 - ago] += row.count;
  }
  return {
    overdue: { total: overdueTotal, byState },
    newSignals: { current, previous, received, daily },
    resolved: { lastDay, dayBefore, window },
  };
}
