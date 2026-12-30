// SPDX-License-Identifier: Apache-2.0

/**
 * What keeps the signals out of a case, for the empty Cases list and board (#7336): the main reason of the signals
 * on the watchlist, its count and the one page that changes it. Read from the rows of
 * `GET /ctem-signals/counts?group_by=state&group_by=reason_code`, no signal row. Pure: the component translates.
 */
import type { CtemSignalCountRow } from "@/hooks/api/useCtemSignalsApi";
import { CASES_CONFIGURATION_PATH } from "@/lib/organization-profile-tabs";

import { SIGNAL_SOURCES_PATH, signalsHref } from "./loop/signals-route";

/** The Inventory's assets with no criticality: the facet of its assets table (`a_` prefix, CtemInventory). */
const UNKNOWN_CRITICALITY_ASSETS_HREF = "/ctem/inventory?a_f_criticality=unknown";

type HeldReason = "criticality_unknown" | "below_severity_floor" | "below_scope_threshold" | "policy" | "watchlist";
type SignalsGuidanceKind = HeldReason | "unmatched" | "no_signal";

export interface SignalsGuidance {
  kind: SignalsGuidanceKind;
  count: number;
  href: string;
}

/** The scope gate's other watchlist codes a setting of the exposure policy decides (`scope_gate.py`). */
const POLICY_CODES: ReadonlySet<string> = new Set([
  "score_below_policy",
  "score_missing",
  "internet_exposure_required",
  "primary_asset_below_policy",
  "dev_dependency",
  "no_risk_scenario",
]);

function heldReason(code: string | null | undefined): HeldReason {
  if (code === "criticality_unknown" || code === "below_severity_floor" || code === "below_scope_threshold") return code;
  return code && POLICY_CODES.has(code) ? "policy" : "watchlist";
}

const HREF: Record<SignalsGuidanceKind, string> = {
  criticality_unknown: UNKNOWN_CRITICALITY_ASSETS_HREF,
  below_severity_floor: CASES_CONFIGURATION_PATH,
  below_scope_threshold: CASES_CONFIGURATION_PATH,
  policy: CASES_CONFIGURATION_PATH,
  watchlist: signalsHref({ state: "watchlist" }),
  unmatched: signalsHref({ state: "to_validate" }),
  no_signal: SIGNAL_SOURCES_PATH,
};

/** Whether signals still wait for the scope gate or for their case: the page is not all clear yet. */
export function signalsWaiting(rows: readonly CtemSignalCountRow[]): boolean {
  return rows.some((row) => row.count > 0 && (row.state === "new" || row.state === "confirmed"));
}

/**
 * The one line to draw: no signal at all, else the reason that holds the most signals of the watchlist, else the
 * unmatched signals; null when signals exist and none is held. When the largest share has no single setting behind it,
 * the line counts the whole watchlist and names no reason.
 */
export function signalsGuidance(rows: readonly CtemSignalCountRow[]): SignalsGuidance | null {
  const line = (kind: SignalsGuidanceKind, count: number): SignalsGuidance => ({ kind, count, href: HREF[kind] });
  const sum = (state?: string) => rows.reduce((n, row) => (state === undefined || row.state === state ? n + row.count : n), 0);
  if (sum() === 0) return line("no_signal", 0);
  const watched = sum("watchlist");
  if (watched > 0) {
    const byReason = new Map<HeldReason, number>();
    for (const row of rows) {
      if (row.state !== "watchlist") continue;
      const reason = heldReason(row.reason_code);
      byReason.set(reason, (byReason.get(reason) ?? 0) + row.count);
    }
    const [reason, count] = [...byReason.entries()].reduce((best, entry) => (entry[1] > best[1] ? entry : best));
    return line(reason, reason === "watchlist" ? watched : count);
  }
  const unmatched = sum("to_validate");
  return unmatched > 0 ? line("unmatched", unmatched) : null;
}
