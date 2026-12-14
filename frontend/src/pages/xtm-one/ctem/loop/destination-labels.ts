// SPDX-License-Identifier: Apache-2.0

/**
 * The labels and the pure readings a destination card and its Edit filters dialog share (#5267): the asset scope of a
 * findings push, why a finding in scope stayed home, why a run found nothing, and a module's display name.
 */
import type { DestinationZero } from "@/hooks/api/useCtemSignalsApi";
import { CTEM_PRODUCT_INFO, INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { providerDisplayName } from "./signals-sources-model";

/**
 * The asset scope of a findings push (#5136, Sam 12 Dec 2026): three nested levels, each a subset of the one above.
 * The default is the inventory level, the findings on the assets of the inventory whether or not they opened a case.
 */
export const FINDING_SCOPES = ["all", "inventory", "cases"] as const;
export type FindingScope = (typeof FINDING_SCOPES)[number];
/** @i18n-keys */
export const SCOPE_LABEL = {
  all: "All findings",
  inventory: "Findings on the assets of the inventory",
  cases: "Findings on the assets of the inventory that opened a case",
} as const satisfies Record<FindingScope, string>;

export function findingScope(raw: string | undefined): FindingScope {
  return (FINDING_SCOPES as readonly string[]).includes(raw ?? "") ? (raw as FindingScope) : "inventory";
}

/**
 * Why a finding in scope stayed home, by the reason the run counted (#5062, `skipped` of the destination's last run).
 * A reason not named here reads "Other reason".
 * @i18n-keys
 */
const SKIP_REASON_LABEL = {
  not_on_inventory: "Not on an asset of the inventory",
  not_a_case: "Did not open a case",
  asset_not_pushed: "Asset not pushed by this sync",
  asset_unresolved: "Asset not found in the module",
  asset_ambiguous: "Asset matches several in the module",
  asset_without_identity: "Asset without an identifier",
  no_cve: "No CVE, not accepted by the module",
  kind_not_supported: "Kind of finding not supported",
} as const;

export function skipReasonLabel(reason: string): string {
  return reason in SKIP_REASON_LABEL ? SKIP_REASON_LABEL[reason as keyof typeof SKIP_REASON_LABEL] : "Other reason";
}

/** The filters a zero names, in the order the run applied them (#5136, `zero.removed_by` of the last run). @i18n-keys */
const ZERO_STEP_LABEL = {
  provider: "Sources",
  kind: "Kinds of finding",
  severity: "Severity",
  kev: "CISA KEV list",
  cvss: "Minimum CVSS score",
  epss: "Minimum EPSS score",
} as const;

/**
 * Why a run found nothing (#5136): an empty findings layer says no source wrote a finding yet; else the filter that
 * removed the most is named with its count, so the fix is in reach.
 */
export function zeroText(
  zero: DestinationZero | null | undefined,
  t_i18n: (key: string, values?: Record<string, string | number>) => string,
  count: (value: number) => string,
  list: (items: string[]) => string,
): string {
  if (!zero || typeof zero.layer_open !== "number") return t_i18n("Nothing found: no open finding matches the filters on the pushed assets.");
  if (zero.layer_open === 0) return t_i18n("Nothing found: no source has written an open finding yet. Check the source syncs in Inventory sources.");
  const step = zero.biggest && zero.biggest in ZERO_STEP_LABEL ? (zero.biggest as keyof typeof ZERO_STEP_LABEL) : null;
  if (!step) return t_i18n("Nothing found: no open finding matches the filters on the pushed assets.");
  // #5173: the Sources filter names the providers it left out with their open findings, so the one to add is in reach.
  const left = Object.entries(zero.removed_providers ?? {}).filter(([, value]) => value > 0);
  if (step === "provider" && left.length > 0) {
    return t_i18n("Nothing found: {count, plural, one {# open finding} other {# open findings}}, the filter Sources left out {sources}.", {
      count: zero.layer_open,
      sources: list(left.map(([p, value]) => t_i18n("{source} ({count})", { source: providerDisplayName(p), count: count(value) }))),
    });
  }
  return t_i18n("Nothing found: {count, plural, one {# open finding} other {# open findings}}, the filter {filter} removed {removed} of them.", {
    count: zero.layer_open,
    filter: t_i18n(ZERO_STEP_LABEL[step]),
    removed: count(zero.removed_by?.[step] ?? 0),
  });
}

/**
 * What the Pushed tile counts, by module (Sam, 14 Dec 2026): each module takes the findings its own way, OpenCRQ
 * all of them again at each run, OpenCTI only those it does not hold yet. @i18n-keys
 */
export const PUSHED_INFO = {
  opencrq: "Findings sent to OpenCRQ on the last run: every finding in scope that was not skipped is sent again at each run. The bars show the previous runs.",
  opencti: "Findings sent to OpenCTI on the last run: only those OpenCTI does not hold yet. The bars show the previous runs.",
  openaev: "Findings sent to OpenAEV on the last run, without those it refused. The bars show the previous runs.",
  other: "Findings sent to {module} on the last run. The bars show the previous runs.",
} as const;

export function pushedInfo(module: string): string {
  return module in PUSHED_INFO ? PUSHED_INFO[module as keyof typeof PUSHED_INFO] : PUSHED_INFO.other;
}

export function moduleName(module: string): string {
  return CTEM_PRODUCT_INFO[module]?.name ?? INTEGRATION_PROVIDER_NAMES[module] ?? module;
}
