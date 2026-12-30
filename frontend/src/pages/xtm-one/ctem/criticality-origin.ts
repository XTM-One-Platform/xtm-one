// SPDX-License-Identifier: Apache-2.0

/**
 * Where the criticality of an asset comes from (#7321, #7355), in words: typed by a person, sent by a source, derived by
 * it, or taken from an asset group. When a person and a source both give one, the inventory's order of sources decides
 * on the server; the lines say which applies. Pure, shared by the asset page and the update form.
 */
import type { AssetRecord, CanonicalAssetDetail, DerivedCriticality } from "@/hooks/api/useInventoryApi";
import { ASSET_CRITICALITY_LABELS } from "@/lib/asset-taxonomy";
import { formatList } from "@/lib/format-list";
import { isPlatformSource } from "@/lib/organization-provenance";
import { sourceLabel } from "./inventory";

type Translate = (text: string, values?: Record<string, string | number>) => string;

/** Where a derived criticality comes from, per security need (#7321). @i18n-keys */
const DERIVED_FROM_LABELS = {
  availability: "Derived from the availability need of {names}",
  integrity: "Derived from the integrity need of {names}",
  confidentiality: "Derived from the confidentiality need of {names}",
  traceability: "Derived from the traceability need of {names}",
} as const;

/** Primary assets named on the line of a derived criticality; the others are counted. */
const DERIVED_NAMES_SHOWN = 2;

/** The line under a criticality its source derived: the security need and the primary assets behind it; empty when it is declared. */
export function derivedCriticalityLine(derived: DerivedCriticality | null | undefined, t: Translate, locale: string): string {
  if (!derived) return "";
  const sentence = (DERIVED_FROM_LABELS as Readonly<Record<string, string>>)[derived.criterion];
  const shown = derived.primary_assets.slice(0, DERIVED_NAMES_SHOWN);
  if (!sentence || !shown.length) return t("Derived");
  const count = derived.primary_assets_total - shown.length;
  // One list, the count its last item (UX round 1 B1): the viewer's language joins it, never a fixed comma.
  const more = count > 0 ? [t("{count, plural, one {# more} other {# more}}", { count })] : [];
  return t(sentence, { names: formatList([...shown, ...more], locale) });
}

const LEVELS = ["low", "medium", "high", "very_high"] as const;
type Level = (typeof LEVELS)[number];

function level(value: unknown): Level | undefined {
  return LEVELS.find((known) => known === String(value ?? "").trim().toLowerCase());
}

const levelLabel = (t: Translate, value: Level) => t(ASSET_CRITICALITY_LABELS[value]);

/** The highest level the asset groups give a member that has none of its own (#1773); undefined when none does. */
export function groupLevel(groups: CanonicalAssetDetail["groups"]): { level: Level; group: string } | undefined {
  return (groups ?? [])
    .flatMap((group) => {
      const given = level(group.criticality);
      return given ? [{ level: given, group: group.name }] : [];
    })
    .sort((a, b) => LEVELS.indexOf(b.level) - LEVELS.indexOf(a.level))[0];
}

/** What gives an asset its criticality: the level that applies, the one a person typed, the one a source sends. */
export interface CriticalityOrigin {
  applied?: Level;
  typed?: Level;
  sent?: { source: string; level: Level };
  derived?: DerivedCriticality | null;
}

/** The origin of the criticality of one asset, from the value each of its sources gives. */
export function assetCriticality(fields: CanonicalAssetDetail["fields"] | undefined): CriticalityOrigin {
  const field = fields?.criticality;
  const values = field?.candidates ?? (field?.source ? [{ source: field.source, value: field.value }] : []);
  const sent = values.flatMap(({ source, value }) => {
    const known = level(value);
    return source !== "manual" && known ? [{ source, level: known }] : [];
  });
  return {
    applied: level(field?.value),
    typed: level(values.find(({ source, value }) => source === "manual" && level(value))?.value),
    // The source whose level applies, else the first that sends one.
    sent: sent.find(({ source }) => source === field?.source) ?? sent[0],
    derived: field?.derived,
  };
}

/** The origin of the criticality of one record: a synced row holds the typed level beside the one its source sends. */
export function recordCriticality(row: Pick<AssetRecord, "criticality" | "source" | "set_by_person" | "criticality_derived">): CriticalityOrigin {
  const applied = level(row.criticality);
  if (!isPlatformSource(row.source)) return { applied, typed: applied };
  const typed = level(row.set_by_person?.criticality);
  const sent = level(typed ? row.set_by_person?.source_criticality : row.criticality);
  return { applied, typed, sent: sent && { source: row.source, level: sent }, derived: row.criticality_derived };
}

/** The lines under a criticality: where it comes from, then the value it leaves aside; none when nothing gives one. */
export function criticalityLines({ applied, typed, sent, derived }: CriticalityOrigin, t: Translate, locale: string): string[] {
  if (!applied) return [];
  const source = sent && sourceLabel(t, sent.source);
  if (typed && applied === typed && !derived) {
    if (!sent || !source) return [t("Set by a person")];
    if (sent.level === typed) return [t("Set by a person, and sent by {source}", { source })];
    return [t("Set by a person"), t("{source} sends {level}, which does not apply", { source, level: levelLabel(t, sent.level) })];
  }
  const from = derivedCriticalityLine(derived, t, locale) || (source ? t("Sent by {source}", { source }) : "");
  const aside = typed && typed !== applied ? t("{level}, set by a person, does not apply", { level: levelLabel(t, typed) }) : "";
  return [from, aside].filter(Boolean);
}

/** The line of an asset whose level comes from its group. */
export function groupLevelLine(group: string, t: Translate): string {
  return t("From the asset group {group}", { group });
}

/** The line under the field of a form while nothing gives the asset a level: what its group gives, or what its source leaves out. */
export function noLevelLine(row: Pick<AssetRecord, "source" | "groups">, t: Translate): string {
  const given = groupLevel(row.groups);
  if (given) return t("Not set here: the asset takes {level} from the asset group {group}.", { level: levelLabel(t, given.level), group: given.group });
  if (isPlatformSource(row.source)) return t("{source} sends no criticality. The one you set is kept at each sync.", { source: sourceLabel(t, row.source) });
  return t("How much harm a compromise of this asset would cause.");
}
