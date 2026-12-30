// SPDX-License-Identifier: Apache-2.0

/**
 * The criticality rule of the exposure policy in words (#7389, backend `ctem/scoping/criticality_rule.py`): why it held
 * a signal, what would let it in, and both levels against their minimums. A record written before the rule carries no
 * `combination` and keeps its own sentence: every function here answers null for it.
 */
import { CRITICALITY_LABELS } from "@/lib/organization-profile";

type Translate = (id: string, values?: Record<string, string | number>) => string;
type Fields = Readonly<Record<string, unknown>>;

const RANKS = ["low", "medium", "high", "critical"];
const LEVELS: Readonly<Record<string, string>> = CRITICALITY_LABELS;

interface Rule {
  combination: string;
  asset: string;
  assetMinimum: string;
  primary: string;
  primaryMinimum: string;
  /** Whether the primary asset counts: some are configured, and "both" has a minimum for them. */
  primaryRead: boolean;
}

const text = (value: unknown): string => (typeof value === "string" ? value : "");
const meets = (level: string, minimum: string): boolean => RANKS.indexOf(level) >= RANKS.indexOf(minimum) && RANKS.includes(level);

/** The rule a record carries, null when it carries none or was decided on an owned domain or a risk scenario alone. */
function ruleOf(fields: Fields | null | undefined): Rule | null {
  const combination = text(fields?.combination);
  if (!fields || !combination) return null;
  const [asset, primary, minimum] = [text(fields.asset), text(fields.primary_asset), text(fields.primary_asset_minimum)];
  if (!asset && !primary && (text(fields.criticality) || text(fields.value))) return null;
  const assetMinimum = text(fields.asset_minimum);
  return {
    combination,
    asset,
    assetMinimum,
    primary,
    primaryMinimum: minimum || assetMinimum,
    primaryRead: fields.primary_assets_configured === true && (combination !== "both" || Boolean(minimum)),
  };
}

const level = (value: string, t_i18n: Translate): string => (LEVELS[value] ? t_i18n(LEVELS[value]) : value);

/** What each side lacks: "Asset criticality Medium, below High. No primary asset linked." */
export function criticalityReason(params: Fields | null | undefined, t_i18n: Translate): string | null {
  const rule = ruleOf(params);
  if (!rule) return null;
  const own = { level: level(rule.asset, t_i18n), minimum: level(rule.assetMinimum, t_i18n) };
  const primary = { level: level(rule.primary, t_i18n), minimum: level(rule.primaryMinimum, t_i18n) };
  const ownMet = meets(rule.asset, rule.assetMinimum);
  const primaryMet = meets(rule.primary, rule.primaryMinimum);
  const parts = [
    !rule.asset
      ? t_i18n("Asset criticality unknown.")
      : ownMet
        ? t_i18n("Asset criticality {level}, at or above {minimum}.", own)
        : t_i18n("Asset criticality {level}, below {minimum}.", own),
  ];
  if (rule.primaryRead && rule.combination === "asset_first" && rule.asset) {
    parts.push(t_i18n("The asset's own level decides before its primary asset."));
  } else if (rule.primaryRead) {
    parts.push(
      !rule.primary
        ? t_i18n("No primary asset linked.")
        : primaryMet
          ? t_i18n("Primary asset criticality {level}, at or above {minimum}.", primary)
          : t_i18n("Primary asset criticality {level}, below {minimum}.", primary),
    );
    if (rule.combination === "both" && ownMet && primaryMet) parts.push(t_i18n("No single asset meets both minimums."));
  }
  return parts.join(" ");
}

/** What would let the signal in, under the combination that held it. */
export function criticalityNextStep(params: Fields | null | undefined, t_i18n: Translate): string | null {
  const rule = ruleOf(params);
  if (!rule) return null;
  const values = { asset: level(rule.assetMinimum, t_i18n), primary: level(rule.primaryMinimum, t_i18n) };
  if (!rule.primaryRead || (rule.combination === "asset_first" && rule.asset)) return t_i18n("Becomes a case if the criticality of its asset reaches {asset}", values);
  return rule.combination === "both"
    ? t_i18n("Becomes a case if one asset reaches {asset} and supports a primary asset at {primary} or above", values)
    : t_i18n("Becomes a case if its asset reaches {asset}, or supports a primary asset at {primary} or above", values);
}

/** The levels a policy check read, against their minimums: the side that let the signal in, else both. */
export function criticalityComparison(check: Fields, t_i18n: Translate): string | null {
  const rule = ruleOf(check);
  if (!rule) return null;
  const decidedBy = text(check.decided_by);
  const shown = (side: string) => !decidedBy || decidedBy === side || decidedBy === "both";
  const parts: string[] = [];
  if (shown("asset")) {
    const values = { level: level(rule.asset, t_i18n), minimum: level(rule.assetMinimum, t_i18n) };
    parts.push(!rule.asset ? t_i18n("Asset: unknown") : meets(rule.asset, rule.assetMinimum) ? t_i18n("Asset: {level} ≥ {minimum}", values) : t_i18n("Asset: {level} < {minimum}", values));
  }
  if (shown("primary_asset") && rule.primaryRead) {
    const values = { level: level(rule.primary, t_i18n), minimum: level(rule.primaryMinimum, t_i18n) };
    parts.push(
      !rule.primary
        ? t_i18n("Primary asset: none linked")
        : meets(rule.primary, rule.primaryMinimum)
          ? t_i18n("Primary asset: {level} ≥ {minimum}", values)
          : t_i18n("Primary asset: {level} < {minimum}", values),
    );
  }
  return parts.join(" · ");
}
