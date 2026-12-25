// SPDX-License-Identifier: Apache-2.0

/**
 * The link between an inventory asset and a primary asset, read the same way from both ends (#1980, #6623): how the
 * asset reaches the primary asset, where the link comes from and its roles. `CtemPrimaryAssetDetail` lists the assets
 * of one primary asset with it, `AssetPrimaryAssetsSection` the primary assets of one asset.
 */
import { foldName, primaryAssetLinkKey, type AssetPrimaryAssetLink } from "@/hooks/api/useInventoryApi";
import { sourceLabel } from "./inventory";
import { linkRoleLabel } from "./loop/decision-primary-assets";

type Translate = (id: string, values?: Record<string, string | number>) => string;

/** How the asset reaches the primary asset: linked itself, or a member of a linked asset group. */
export function linkReachLabel(t_i18n: Translate, link: { through_kind: string; through: string }): string {
  return link.through_kind === "asset_group" ? t_i18n("Through the asset group {group}", { group: link.through }) : t_i18n("Linked directly");
}

/** Where a link comes from: a rule, a person, or the product a sync read it from. */
export function linkSourceLabel(t_i18n: Translate, source: string): string {
  return source === "rule" ? t_i18n("Rule") : sourceLabel(t_i18n, source);
}

/** The roles of a link, each named once; empty when it has none. */
export function linkRolesText(t_i18n: Translate, roles: string[]): string {
  return [...new Set(roles.filter(Boolean).map((role) => linkRoleLabel(role, t_i18n)))].join(", ");
}

/** A primary asset an asset supports, once, with every path that leads to it. */
export interface SupportedPrimaryAsset {
  key: string;
  /** The profile's name, its case kept; the link key when the profile holds no such primary asset. */
  name: string;
  /** Whether the profile holds it: its page exists only then. */
  inProfile: boolean;
  /** The stored links; empty when only a typed name says so. */
  links: AssetPrimaryAssetLink[];
}

/**
 * The primary assets *assetName* supports: the stored links first, then the ones a person named it in (`asset_names`)
 * that no link gives. A typed name becomes a stored link only at the one-time import, so both are read.
 */
export function supportedPrimaryAssets(
  assetName: string,
  links: AssetPrimaryAssetLink[],
  profile: { name: string; asset_names?: string[] | null }[],
): SupportedPrimaryAsset[] {
  const byKey = new Map<string, SupportedPrimaryAsset>();
  const names = new Map<string, string>();
  for (const { name } of profile) {
    const key = primaryAssetLinkKey(name);
    if (!names.has(key)) names.set(key, name);
  }
  const row = (key: string) => {
    const held = byKey.get(key);
    if (held) return held;
    const added = { key, name: names.get(key) ?? key, inProfile: names.has(key), links: [] };
    byKey.set(key, added);
    return added;
  };
  for (const link of links) row(link.primary_asset).links.push(link);
  const asset = foldName(assetName);
  for (const { name, asset_names } of profile) {
    if (asset && (asset_names ?? []).some((typed) => foldName(typed) === asset)) row(primaryAssetLinkKey(name));
  }
  return [...byKey.values()].sort((a, b) => a.name.localeCompare(b.name));
}
