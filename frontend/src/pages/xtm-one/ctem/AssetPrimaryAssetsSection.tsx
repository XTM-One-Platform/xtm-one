// SPDX-License-Identifier: Apache-2.0

/**
 * "Primary assets it supports" of the asset page (#6623): each primary asset once, with every path that leads to it
 * (linked directly or through an asset group, the link's source, its roles), read from the asset's stored links. One
 * a person only named, with no stored link, is listed and said as such.
 */
import { Link } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Skeleton } from "@/components/ui/skeleton";
import { useFormatter } from "@/i18n";
import type { AssetPrimaryAssetLink } from "@/hooks/api/useInventoryApi";
import { AssetSection } from "./AssetOverview";
import { primaryAssetPath } from "./inventory";
import { SourceLogo } from "./inventory-icons";
import { linkReachLabel, linkRolesText, linkSourceLabel, supportedPrimaryAssets, type SupportedPrimaryAsset } from "./primary-asset-links";

function LinkPaths({ links }: { links: AssetPrimaryAssetLink[] }) {
  const { t_i18n } = useFormatter();
  // A merged asset may be linked under several of its records' names: they tell its direct links apart.
  const several = new Set(links.filter((link) => link.through_kind === "asset").map((link) => link.through)).size > 1;
  return (
    <ul className="space-y-1">
      {links.map((link) => {
        const roles = linkRolesText(t_i18n, link.roles);
        return (
          <li
            key={`${link.through_kind}|${link.through}|${link.source}`}
            className="flex flex-wrap items-center gap-x-4 gap-y-1 content-compact"
            data-testid="ctem-asset-primary-asset-path"
          >
            <span className="min-w-0 [overflow-wrap:anywhere]">
              {several && link.through_kind === "asset" ? t_i18n("Linked directly as {name}", { name: link.through }) : linkReachLabel(t_i18n, link)}
            </span>
            <span className="inline-flex items-center gap-1.5 text-default-secondary">
              <SourceLogo source={link.source} />
              {linkSourceLabel(t_i18n, link.source)}
            </span>
            {roles && <span className="text-default-secondary">{t_i18n("Roles: {roles}", { roles })}</span>}
          </li>
        );
      })}
    </ul>
  );
}

function PrimaryAssetName({ row }: { row: SupportedPrimaryAsset }) {
  const icon = <Icon name="gem" size={16} className="mt-0.5 shrink-0 text-default-secondary" aria-hidden />;
  const name = <span className="min-w-0 [overflow-wrap:anywhere]">{row.name}</span>;
  // A link kept under a name the profile no longer holds has no page to open.
  if (!row.inProfile) {
    return (
      <span className="inline-flex min-w-0 items-start gap-1.5 text-sm">
        {icon}
        {name}
      </span>
    );
  }
  return (
    <Link to={primaryAssetPath(row.name)} className="inline-flex min-w-0 items-start gap-1.5 text-sm underline-offset-2 hover:underline">
      {icon}
      {name}
    </Link>
  );
}

export function AssetPrimaryAssetsSection({
  assetName,
  links,
  profile,
}: {
  assetName: string | undefined;
  /** The asset's stored links; absent on an older API. */
  links: AssetPrimaryAssetLink[] | undefined;
  /** The profile's primary assets, which hold the names; undefined until the profile is read. */
  profile: { name: string; asset_names?: string[] | null }[] | undefined;
}) {
  const { t_i18n } = useFormatter();
  // Nothing is said before both are read: a link holds a folded key, never the name a person wrote.
  const rows = assetName !== undefined && profile ? supportedPrimaryAssets(assetName, links ?? [], profile) : undefined;
  return (
    <AssetSection
      id="asset-primary-assets"
      title={t_i18n("Primary assets it supports")}
      count={rows?.length}
      empty={rows?.length === 0}
      emptyLabel={t_i18n("This asset is linked to no primary asset.")}
    >
      {rows ? (
        <ul className="divide-y divide-[var(--border-elevation-subtle)]" data-testid="ctem-asset-primary-assets">
          {rows.map((row) => (
            <li key={row.key} className="grid gap-x-4 gap-y-1 py-2 first:pt-0 last:pb-0 md:grid-cols-[minmax(0,1fr)_minmax(0,2fr)]">
              <div className="min-w-0">
                <PrimaryAssetName row={row} />
              </div>
              {row.links.length > 0 ? (
                <LinkPaths links={row.links} />
              ) : (
                <p className="content-compact" data-testid="ctem-asset-primary-asset-path">
                  {t_i18n("Named by a person")}
                </p>
              )}
            </li>
          ))}
        </ul>
      ) : (
        <Skeleton className="h-6 w-48" />
      )}
    </AssetSection>
  );
}
