/** The AI Gateway usage pages' figures and choices, without React. */

import type { GatewayDayUsage, GatewayUsageOverview, GatewayUsageScope } from "@/types";

export const USAGE_WINDOWS = [7, 30, 90] as const;

/** The scope switch's names. @i18n-keys */
export const USAGE_SCOPE_LABELS = {
  me: "My usage",
  platform: "Whole platform",
} as const satisfies Record<GatewayUsageScope, string>;

/** Failed calls as a 0-1 share; null without a call. */
export function errorShare(requests: number, errors: number): number | null {
  return requests > 0 ? errors / requests : null;
}

/** The cost of each day as the shared cost chart draws it; days the gateway did not price are left out. */
export function costSeries(days: readonly GatewayDayUsage[], label: string) {
  return days.flatMap((d) => (d.cost_usd === null ? [] : [{ date: d.day, model: label, cost: d.cost_usd }]));
}

/** The usages the reader may open, the default first: their own when the gateway sees each person apart. */
export function readableScopes(overview: GatewayUsageOverview): GatewayUsageScope[] {
  const scopes: GatewayUsageScope[] = overview.per_person ? ["me"] : [];
  if (overview.can_read_platform) scopes.push("platform");
  return scopes;
}
