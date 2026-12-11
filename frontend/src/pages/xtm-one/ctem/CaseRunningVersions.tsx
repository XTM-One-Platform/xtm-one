// SPDX-License-Identifier: Apache-2.0

/**
 * "Running versions" on an upgrade case page (#1252, dev-docs/ctem-cases.md
 * section 4.2ter): the versions of the case's product the organization's assets
 * run, read from the asset inventory (Intune, Defender, an SBOM, OpenAEV),
 * never typed in the software inventory. Each version shows how many assets run it,
 * where it stands against the fixed version when one is known, and the sources
 * that report it as their logos (an SBOM, a CSV import or a hand entry has no
 * brand: it gets a glyph and its name). With no fixed version the card says so
 * and names what was checked; with no asset running the product it says that
 * too, never a blank card. Per platform (#1572): each row is one version on one
 * platform (the asset's os_family), with the fixed version of that platform when
 * the remediation names one; a row whose platform has no known fix says so, and
 * an asset running several versions is said to be counted in each of its rows.
 */
import { Icon } from "@filigran/design-system";
import type { ComponentProps } from "react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { InfoTip } from "@/components/ui/info-tip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { useTriggerTabIndex } from "@/components/ui/row-target-context";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import type { CtemCaseRunningVersion, CtemCaseRunningVersions } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { CTEM_PRODUCT_INFO, INTEGRATION_PROVIDER_NAMES, PROVIDER_LOGOS } from "@/lib/constants";
import { pivotModuleOf } from "@/lib/module-pivot";
import { formatCount } from "@/lib/number-format";

const UNKNOWN = "unknown";

/** A source with no brand mark: its glyph and its English name (translated where drawn). */
type IconName = ComponentProps<typeof Icon>["name"];

const SOURCE_GLYPHS: Record<string, { icon: IconName; label: string }> = {
  sbom: { icon: "file-text", label: "SBOM" },
  csv: { icon: "file-text", label: "CSV import" },
  manual: { icon: "pencil", label: "Manual" },
  api: { icon: "code-xml", label: "API" },
  // A version a conclusive validation read on the hosts (#2980, #3316).
  validation: { icon: "circle-check", label: "Validation" },
};

// Short labels, key word first, so the Status column shows each one whole in every language at 1080
// with the Platform and Manifest columns, never cut to a common prefix (UX r3 B1 on #4372). Shared with
// the Affected assets card, so one status reads the same on both cards (UX r4 B1 on #4372).
export const VERSION_STATUS_LABEL: Record<NonNullable<CtemCaseRunningVersion["status"]>, string> = {
  below_fixed: "Below fix",
  fixed: "Fixed or later",
  not_comparable: "Not comparable",
  // Outside every vulnerable range of the case's advisories (#4360).
  not_affected: "Not affected",
};

export const VERSION_STATUS_RANK: Record<NonNullable<CtemCaseRunningVersion["status"]>, number> = { below_fixed: 0, not_comparable: 1, fixed: 2, not_affected: 3 };

/** "path (scope)" per manifest whose advisories name the row's version vulnerable (#4360). */
function manifestsOf(row: CtemCaseRunningVersion): string[] {
  return (row.manifests ?? []).map((m) => [m.manifest_path, m.scope ? `(${m.scope})` : ""].filter(Boolean).join(" ")).filter(Boolean);
}

/** The backend's status_reason when no fixed version applies to the row's platform (ctem_case_versions.FIX_NOT_KNOWN_FOR_PLATFORM). */
const FIX_NOT_KNOWN_FOR_PLATFORM = "fix not known for this platform";

/** The name a source is read under: a CTEM product, an integration, a glyph source, an agent, else its key. */
export function versionSourceName(raw: string | null | undefined): string {
  // A row served without its source never breaks the page (#3316).
  if (!raw) return "Unknown";
  if (raw.startsWith("agent:")) return "Agent";
  // A module under a pre-rename key (openbas, opengrc) reads under its current name (#1357).
  const source = pivotModuleOf(raw) ?? raw;
  return CTEM_PRODUCT_INFO[source]?.name ?? INTEGRATION_PROVIDER_NAMES[source] ?? SOURCE_GLYPHS[source]?.label ?? source;
}

/** One source as its logo or glyph, its name in the product tooltip and for screen readers; shared by Running versions and Affected assets (UX r2 B1 on #1324). */
export function SourceMark({ source: raw }: { source: string }) {
  const { t_i18n } = useFormatter();
  // The module's canonical emblem, the one SourceBadge draws (#1357), whatever key the inventory used.
  const source = (raw ? pivotModuleOf(raw) : null) ?? raw ?? "";
  const name = t_i18n(versionSourceName(source));
  const glyph: { icon: IconName } | undefined = source.startsWith("agent:") ? { icon: "bot" } : SOURCE_GLYPHS[source];
  // Inside a routed row the row link is the single tab stop (#12070); elsewhere the mark keeps its own (UX r1 B1 on #1361).
  const tabIndex = useTriggerTabIndex();
  // The product tooltip, shown on hover and on keyboard focus, never the native title (UX r1 B3 on #1277).
  return (
    <Tip content={name}>
      <span
        className={`inline-flex shrink-0 items-center ${TIP_WRAP_FOCUS_RING}`}
        tabIndex={tabIndex}
        data-testid="ctem-case-version-source"
      >
        {PROVIDER_LOGOS[source] ? (
          <ProviderLogo provider={source} decorative className="h-4 w-4" />
        ) : glyph ? (
          <Icon name={glyph.icon} size={16} className="text-default-secondary" aria-hidden />
        ) : (
          <ProviderLogo provider={source} decorative className="h-4 w-4" />
        )}
        <span className="sr-only">{name}</span>
      </span>
    </Tip>
  );
}

/** A below-fix status with the advisories whose range holds the version in its tooltip (#4441); tab stop as SourceMark. */
function AdvisoryStatus({ label, advisories }: { label: string; advisories: string[] }) {
  const { t_i18n, intl } = useFormatter();
  const tabIndex = useTriggerTabIndex();
  return (
    <Tip content={t_i18n("Advisories: {list}", { list: intl.formatList(advisories, { type: "conjunction" }) })}>
      <span
        className={`whitespace-nowrap ${TIP_WRAP_FOCUS_RING}`}
        tabIndex={tabIndex}
        data-testid="ctem-case-version-status"
        data-advisories={advisories.join(" ")}
      >
        {label}
      </span>
    </Tip>
  );
}

/** A row's sources, its named sources only: a row served without them reads as none, never a crash (#3316). */
function sourcesOf(row: CtemCaseRunningVersion): string[] {
  return (row.sources ?? []).filter((s): s is string => typeof s === "string" && s.length > 0);
}

/** The assets a row names (#4871): the served names, else none (an older API or a grouped read names no asset). */
function assetNamesOf(row: CtemCaseRunningVersion): string[] {
  return (row.asset_names ?? []).filter((n): n is string => typeof n === "string" && n.length > 0);
}

export function CaseRunningVersions({
  productLabel,
  fixedVersion,
  versions,
}: {
  productLabel: string | null;
  fixedVersion: string | null;
  versions: CtemCaseRunningVersions | null | undefined;
}) {
  const { t_i18n, intl } = useFormatter();
  const product = productLabel || t_i18n("this product");
  const fixed = versions?.fixed_version ?? fixedVersion;
  const rows = versions?.versions ?? [];
  const byPlatform = Object.entries(versions?.fixed_versions ?? {});
  // A per-platform map alone (no generic version) is a known fix too (#1572).
  const hasFix = Boolean(fixed) || byPlatform.length > 0;
  const withPlatform = rows.some((r) => r.platform);
  // Package cases name the manifest and scope of each vulnerable version (#4360).
  const withManifest = rows.some((r) => manifestsOf(r).length > 0);
  // The case's advisories name vulnerable ranges (#4360): the counts read against the ranges, not one fix.
  const withRanges = (versions?.fixed_ranges?.length ?? 0) > 0;
  // Versions a validation read are not compared with the fixed version: no count is served, so none is said (#3316).
  const compared = versions?.assets_below_fixed != null || versions?.assets_on_fixed != null;
  // No row carries a status (validated versions only): no dead Status column, no filter matching nothing (UX r1 B2 on #3318).
  const withStatus = hasFix && rows.some((r) => r.status);
  const allSources = [...new Set(rows.flatMap(sourcesOf))];
  // Every row read by a validation and none by the inventory: the summary says so (UX r1 B1 on #3318).
  const validationOnly = allSources.length > 0 && allSources.every((s) => s === "validation");
  // #4871: each row names the assets that run it, when the API serves their names.
  const withAssetNames = rows.some((r) => assetNamesOf(r).length > 0);
  const scope = versions?.inventory_scope;
  const elsewhere = versions?.same_product_elsewhere;
  const disagreements = versions?.disagreements ?? [];
  const disagreementCount = disagreements.length + (versions?.more_disagreements ?? 0);
  const dateText = (iso: string) => intl.formatDate(iso, { dateStyle: "medium" });
  const sourceList = (sources: string[]) => intl.formatList(sources.map((s) => t_i18n(versionSourceName(s))), { type: "conjunction" });

  const columns: DataTableColumn<CtemCaseRunningVersion>[] = [
    {
      key: "version",
      header: "Version",
      // One line, so the trailing Sources column (w-full) never squeezes it to two (UX r1 B3 on #2758).
      cell: (r) => <span className="whitespace-nowrap">{r.version === UNKNOWN ? t_i18n("Unknown") : r.version}</span>,
      sortValue: (r) => r.version,
      csv: (r) => r.version,
    },
    ...(withPlatform
      ? [
          {
            key: "platform",
            header: "Platform",
            cell: (r: CtemCaseRunningVersion) => <span className="whitespace-nowrap">{r.platform ?? t_i18n("Not known")}</span>,
            sortValue: (r: CtemCaseRunningVersion) => r.platform ?? "",
            csv: (r: CtemCaseRunningVersion) => r.platform ?? "",
          } satisfies DataTableColumn<CtemCaseRunningVersion>,
        ]
      : []),
    ...(withManifest
      ? [
          {
            key: "manifest",
            header: "Manifest",
            // One line, cut with an ellipsis and named whole in the tooltip, "+N" for the other manifests,
            // so a long path never pushes Status and Sources off a 1080 screen (UX r1 B3 on #4372; 6rem measured
            // in en/fr/es/ja at 1080: 16rem left the table 844 / 796 px in en, 10rem 848 / 796 in es).
            cell: (r: CtemCaseRunningVersion) => {
              const all = manifestsOf(r);
              if (all.length === 0) return null;
              return (
                <span className="flex max-w-[6rem] items-center gap-1" data-testid="ctem-case-version-manifest">
                  <TruncatedText text={all[0]} className="font-mono text-xs" tip={all.length > 1 ? all.slice(1).join("; ") : undefined} />
                  {all.length > 1 && <span className="shrink-0 whitespace-nowrap text-xs text-default-secondary">{`+${formatCount(intl.locale, all.length - 1)}`}</span>}
                </span>
              );
            },
            sortValue: (r: CtemCaseRunningVersion) => manifestsOf(r)[0] ?? "",
            csv: (r: CtemCaseRunningVersion) => manifestsOf(r).join("; "),
            hideable: true,
          } satisfies DataTableColumn<CtemCaseRunningVersion>,
        ]
      : []),
    ...(byPlatform.length > 0 || (versions?.fixed_ranges?.length ?? 0) > 0
      ? [
          {
            key: "fixed",
            header: "Fixed version",
            // A version outside every vulnerable range has no fix to name: an empty cell (UX r1 B1 on #4372). Against ranges, a
            // row on the target names none either: the target is stated once above the table (#4441).
            cell: (r: CtemCaseRunningVersion) =>
              r.status === "not_affected" || (withRanges && r.status === "fixed") ? null : (r.fixed_version ?? t_i18n("Not known")),
            sortValue: (r: CtemCaseRunningVersion) => r.fixed_version ?? "",
            csv: (r: CtemCaseRunningVersion) => r.fixed_version ?? "",
            hideable: true,
          } satisfies DataTableColumn<CtemCaseRunningVersion>,
        ]
      : []),
    {
      key: "assets",
      // Its own key, translated with the word of the card's sentences (actifs, activos, 資産), never the shared "Assets" (UX r1 B2 on #1277).
      header: "Asset count",
      align: "right",
      cell: (r) => formatCount(intl.locale, r.asset_count),
      sortValue: (r) => r.asset_count,
      csv: (r) => r.asset_count,
      firstSort: "desc",
    },
    ...(withAssetNames
      ? [
          {
            key: "asset_names",
            header: "Asset names",
            // One line, the first name cut with an ellipsis, the others in its tooltip and "+N" (#4871), so a long
            // hostname never pushes Status and Sources off a 1080 screen (skill 13.ak, as the Manifest column).
            cell: (r: CtemCaseRunningVersion) => {
              const names = assetNamesOf(r);
              if (names.length === 0) return null;
              const more = r.more_asset_ids ?? 0;
              const rest = names.length - 1 + more;
              // The tooltip names the rest and counts what the row does not serve, so "+N" is never larger than what it says (UX r1 A1 on #4919).
              const others = names.slice(1);
              const tip =
                others.length > 0 && more > 0
                  ? t_i18n("{names} and {count, plural, one {# more} other {# more}}", { names: intl.formatList(others, { type: "unit" }), count: more })
                  : others.length > 0
                    ? others.join(", ")
                    : more > 0
                      ? t_i18n("{count, plural, one {and # more asset} other {and # more assets}}", { count: more })
                      : undefined;
              return (
                <span className="flex max-w-[10rem] items-center gap-1" data-testid="ctem-case-version-assets">
                  <TruncatedText text={names[0]} tip={tip} />
                  {rest > 0 && <span className="shrink-0 whitespace-nowrap text-xs text-default-secondary">{`+${formatCount(intl.locale, rest)}`}</span>}
                </span>
              );
            },
            sortValue: (r: CtemCaseRunningVersion) => assetNamesOf(r)[0] ?? "",
            csv: (r: CtemCaseRunningVersion) => assetNamesOf(r).join("; "),
            hideable: true,
          } satisfies DataTableColumn<CtemCaseRunningVersion>,
        ]
      : []),
    ...(withStatus
      ? [
          {
            key: "status",
            header: "Status",
            // A platform with no known fix reads so, never "Not comparable" alone (#1572). One whole line, never cut:
            // a cap cut opposite statuses to one prefix in ja (UX r3 B1 on #4372); the short labels fit 1080 instead.
            cell: (r: CtemCaseRunningVersion) =>
              !r.status ? null : (r.advisories?.length ?? 0) > 0 ? (
                <AdvisoryStatus label={t_i18n(VERSION_STATUS_LABEL[r.status])} advisories={r.advisories ?? []} />
              ) : (
                <span className="whitespace-nowrap" data-testid="ctem-case-version-status">
                  {r.status_reason === FIX_NOT_KNOWN_FOR_PLATFORM ? t_i18n("Fix not known") : t_i18n(VERSION_STATUS_LABEL[r.status])}
                </span>
              ),
            sortValue: (r: CtemCaseRunningVersion) => (r.status ? VERSION_STATUS_RANK[r.status] : 9),
            csv: (r: CtemCaseRunningVersion) => r.status ?? "",
            hideable: true,
          } satisfies DataTableColumn<CtemCaseRunningVersion>,
        ]
      : []),
    {
      key: "sources",
      header: "Sources",
      cell: (r) => (
        <span className="flex flex-wrap items-center gap-1.5">
          {sourcesOf(r).map((s) => (
            <SourceMark key={s} source={s} />
          ))}
        </span>
      ),
      csv: (r) => sourcesOf(r).map(versionSourceName).join("; "),
      hideable: true,
      // The last column takes the free width; the others stay on one line beside it (#2750, #4188).
      fill: true,
    },
  ];

  const filters: DataTableFilter<CtemCaseRunningVersion>[] = [
    {
      key: "source",
      label: "Source",
      values: sourcesOf,
      options: allSources.map((s) => ({ value: s, label: t_i18n(versionSourceName(s)) })),
    },
    ...(withStatus
      ? [
          {
            key: "status",
            label: "Status",
            values: (r: CtemCaseRunningVersion) => [r.status],
            // "Not affected" exists only against vulnerable ranges (#4360, UX r1 A1 on #4372).
            options: (Object.keys(VERSION_STATUS_LABEL) as (keyof typeof VERSION_STATUS_LABEL)[])
              .filter((s) => s !== "not_affected" || withRanges)
              .map((s) => ({ value: s, label: t_i18n(VERSION_STATUS_LABEL[s]) })),
          } satisfies DataTableFilter<CtemCaseRunningVersion>,
        ]
      : []),
  ];

  // The API lists the first versions only: the toolbar total reads "shown of all" and the rest is
  // said in the toolbar's tip, nothing is drawn under the table (UX r1 B1 on #1277).
  const moreVersions = versions?.more_versions ?? 0;
  const multiVersion = versions?.assets_multi_version ?? 0;
  const fixNotKnown = versions?.assets_fix_not_known_for_platform ?? 0;

  return (
    // A flex column, so next to Affected assets both cards share the row's height and the pager sits at the bottom (#2750).
    <Card data-testid="ctem-case-running-versions" className="flex flex-col">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.running_versions}>{t_i18n("Running versions")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="flex flex-1 flex-col gap-3 content-base">
        {versions ? (
          <p data-testid="ctem-case-running-versions-summary">
            {validationOnly
              ? t_i18n("A conclusive validation read {product} on {assets, plural, one {# asset} other {# assets}} in {versions, plural, one {# version} other {# versions}}.", {
                  product,
                  assets: versions.asset_count,
                  versions: versions.version_count,
                })
              : scope === "case"
                ? // #4871: the totals count the case's own assets, never every asset running the product.
                  t_i18n("Among the case's assets, the asset inventory reports {product} on {assets, plural, one {# asset} other {# assets}} in {versions, plural, one {# version} other {# versions}}.", {
                    product,
                    assets: versions.asset_count,
                    versions: versions.version_count,
                  })
                : scope === "product"
                  ? // #4871: the case's signals name no asset, so the card reads every asset running the product, and says it.
                    t_i18n("The case's signals name no asset: across the organization, the asset inventory reports {product} on {assets, plural, one {# asset} other {# assets}} in {versions, plural, one {# version} other {# versions}}.", {
                      product,
                      assets: versions.asset_count,
                      versions: versions.version_count,
                    })
                  : t_i18n("The asset inventory reports {product} on {assets, plural, one {# asset} other {# assets}} in {versions, plural, one {# version} other {# versions}}.", {
                      product,
                      assets: versions.asset_count,
                      versions: versions.version_count,
                    })}
          </p>
        ) : (
          <p className="text-default-secondary" data-testid="ctem-case-running-versions-none">
            {t_i18n("No asset in the inventory reports {product}: the running versions come from the assets (Intune, Defender, an SBOM, OpenAEV).", { product })}
          </p>
        )}

        {hasFix && versions && compared ? (
          <ul className="space-y-0.5" data-testid="ctem-case-running-versions-against-fixed">
            {byPlatform.length > 0 ? (
              <>
                <li className="font-medium">
                  {t_i18n("{count, plural, =0 {No asset is below the fixed version of its platform} one {# asset still below the fixed version of its platform} other {# assets still below the fixed version of their platform}}", {
                    count: versions.assets_below_fixed ?? 0,
                  })}
                </li>
                <li className="text-default-secondary">
                  {t_i18n("{count, plural, =0 {No asset runs the fixed version of its platform yet} one {# asset runs the fixed version of its platform or later} other {# assets run the fixed version of their platform or later}}", {
                    count: versions.assets_on_fixed ?? 0,
                  })}
                </li>
                <li className="text-default-secondary" data-testid="ctem-case-fixed-versions-by-platform">
                  {t_i18n("Fixed version per platform: {list}", {
                    list: intl.formatList(
                      byPlatform.map(([platform, version]) => t_i18n("{label}: {value}", { label: platform, value: version })),
                      { type: "conjunction" },
                    ),
                  })}
                </li>
              </>
            ) : withRanges ? (
              // Counted against the vulnerable ranges (UX r1 B2 on #4372): an asset past the fix of its
              // range is not counted as running the case's highest fix, and the ones outside every range are said.
              <>
                {versions.upgrade_target && (
                  // The case's target, stated once: the rows past it read "Fixed or later" against it (#4441).
                  <li className="text-default-secondary" data-testid="ctem-case-upgrade-target">
                    {t_i18n("Upgrade target: {version}", { version: versions.upgrade_target })}
                  </li>
                )}
                <li className="font-medium" data-testid="ctem-case-assets-in-range">
                  {t_i18n("{count, plural, =0 {No asset runs a version inside a vulnerable range} one {# asset still runs a version inside a vulnerable range} other {# assets still run a version inside a vulnerable range}}", {
                    count: versions.assets_below_fixed ?? 0,
                  })}
                </li>
                <li className="text-default-secondary" data-testid="ctem-case-assets-past-range">
                  {t_i18n("{count, plural, =0 {No asset runs the fix of its vulnerable range yet} one {# asset runs the fix of its vulnerable range or later} other {# assets run the fix of their vulnerable range or later}}", {
                    count: versions.assets_on_fixed ?? 0,
                  })}
                </li>
                {(versions.assets_not_affected ?? 0) > 0 && (
                  <li className="text-default-secondary" data-testid="ctem-case-assets-not-affected">
                    {t_i18n("{count, plural, one {# asset is not affected, its version is outside every vulnerable range} other {# assets are not affected, their version is outside every vulnerable range}}", {
                      count: versions.assets_not_affected ?? 0,
                    })}
                  </li>
                )}
              </>
            ) : (
              <>
                <li className="font-medium">
                  {t_i18n("{count, plural, =0 {No asset is below {version}} one {# asset still below {version}} other {# assets still below {version}}}", {
                    count: versions.assets_below_fixed ?? 0,
                    version: fixed ?? "",
                  })}
                </li>
                <li className="text-default-secondary">
                  {t_i18n("{count, plural, =0 {No asset runs {version} or later yet} one {# asset runs {version} or later} other {# assets run {version} or later}}", {
                    count: versions.assets_on_fixed ?? 0,
                    version: fixed ?? "",
                  })}
                </li>
              </>
            )}
            {versions.platform_unverified && fixed ? (
              <li className="text-default-secondary" data-testid="ctem-case-fix-platform-unverified">
                {t_i18n("{version} names no platform while the assets run several: an asset not below it is not read as fixed.", { version: fixed })}
              </li>
            ) : null}
            {fixNotKnown > 0 && (
              <li className="text-default-secondary" data-testid="ctem-case-fix-not-known-for-platform">
                {t_i18n("{count, plural, one {# asset is on a platform with no known fix} other {# assets are on a platform with no known fix}}", {
                  count: fixNotKnown,
                })}
              </li>
            )}
            {(versions.assets_not_comparable ?? 0) > 0 && (
              <li className="text-default-secondary">
                {t_i18n("{count, plural, one {# asset runs a version that cannot be compared} other {# assets run a version that cannot be compared}}", {
                  count: versions.assets_not_comparable ?? 0,
                })}
              </li>
            )}
          </ul>
        ) : !hasFix ? (
          <p className="text-default-secondary" data-testid="ctem-case-fixed-version-unknown">
            {t_i18n("Fixed version unknown: OpenCTI has no Software that remediates these issues and no course of action names a version.")}
          </p>
        ) : null}

        {elsewhere && elsewhere.asset_count > 0 && (
          // #4871: the other assets running the product are named apart, never counted in the case's totals.
          <p className="flex items-center gap-1 text-default-secondary" data-testid="ctem-case-running-versions-elsewhere">
            <span>
              {t_i18n("{count, plural, one {# other asset runs {product} outside this case and is not counted} other {# other assets run {product} outside this case and are not counted}}", {
                count: elsewhere.asset_count,
                product,
              })}
            </span>
            {(elsewhere.asset_names?.length ?? 0) > 0 && (
              <InfoTip
                label={t_i18n("Assets outside this case")}
                content={
                  elsewhere.asset_count > (elsewhere.asset_names?.length ?? 0)
                    ? t_i18n("{names} and {count, plural, one {# more} other {# more}}", {
                        names: intl.formatList(elsewhere.asset_names ?? [], { type: "unit" }),
                        count: elsewhere.asset_count - (elsewhere.asset_names?.length ?? 0),
                      })
                    : intl.formatList(elsewhere.asset_names ?? [], { type: "conjunction" })
                }
              />
            )}
          </p>
        )}

        {disagreementCount > 0 && (
          // #4871: two sources disagree on an asset: the newest reading counts, the older one is named with its date, never counted.
          <div className="space-y-0.5 text-default-secondary" data-testid="ctem-case-running-versions-disagreements">
            <p>
              {t_i18n("{count, plural, one {On # asset the sources disagree: the newest reading counts, the older one is not counted} other {On # assets the sources disagree: the newest reading counts, the older ones are not counted}}", {
                count: disagreementCount,
              })}
            </p>
            <ul className="list-disc space-y-0.5 pl-5">
              {disagreements.map((d) => (
                <li key={d.asset_id} data-testid="ctem-case-running-versions-disagreement">
                  {t_i18n("{asset}: {source} read {version} on {date}; {olderSource} read {olderVersion} on {olderDate}", {
                    asset: d.asset_name,
                    source: sourceList(d.sources),
                    version: d.versions.join(", "),
                    date: dateText(d.synced_at),
                    olderSource: sourceList(d.older.sources),
                    olderVersion: d.older.versions.join(", "),
                    olderDate: dateText(d.older.synced_at),
                  })}
                </li>
              ))}
              {(versions?.more_disagreements ?? 0) > 0 && (
                // UX r1 B1 on #4919: the header counts every disagreement, so the assets past the served list are named by count.
                <li data-testid="ctem-case-running-versions-disagreement-more">
                  {t_i18n("{count, plural, one {and # more asset} other {and # more assets}}", { count: versions?.more_disagreements ?? 0 })}
                </li>
              )}
            </ul>
          </div>
        )}

        {multiVersion > 0 && (
          <p className="text-default-secondary" data-testid="ctem-case-running-versions-multi">
            {t_i18n("{count, plural, one {# asset runs several versions and is counted in each of its rows} other {# assets run several versions and are counted in each of their rows}}", {
              count: multiVersion,
            })}
          </p>
        )}

        {rows.length > 0 && (
          <DataTable
            fill
            framed={false}
            rows={rows}
            columns={columns}
            rowKey={(r) => `${r.version}|${r.platform ?? ""}`}
            searchFields={(r) => [r.version, r.platform ?? "", ...assetNamesOf(r), ...sourcesOf(r).map((s) => t_i18n(versionSourceName(s)))]}
            filters={filters}
            defaultSort={{ key: "assets", direction: "desc" }}
            defaultPageSize={10}
            exportName="ctem-case-running-versions"
            urlKey="v_"
            totalAll={versions?.version_count}
            toolbar={
              moreVersions > 0 ? (
                <InfoTip
                  label={t_i18n("Versions not listed")}
                  content={t_i18n("{count, plural, one {# more version not listed} other {# more versions not listed}}", { count: moreVersions })}
                />
              ) : undefined
            }
            emptyLabel={t_i18n("No version")}
            rowTestId="ctem-case-running-version-row"
          />
        )}
      </CardContent>
    </Card>
  );
}
