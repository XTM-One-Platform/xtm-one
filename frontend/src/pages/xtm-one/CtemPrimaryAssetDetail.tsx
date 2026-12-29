// SPDX-License-Identifier: Apache-2.0

/**
 * One primary asset of CTEM > Inventory `/ctem/inventory/primary-assets/:name` (#1980 S2): what the business asset is
 * (criticality, owner, business service, source), then every inventory asset that supports it, linked directly or as
 * a member of a linked asset group, read from the server one page at a time and searched there (263 laptops on one
 * primary asset is the norm), with how it reaches it, its roles and the security needs it inherits; then the cases
 * one of whose issues reaches it, the open ones first. Opened from the Business tab and from the case page, by name, never by id.
 */
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Card } from "@/components/ui/card";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { EntityPageHeader } from "@/components/ui/entity-page-header";
import { NotFoundState } from "@/components/ui/not-found-state";
import { TruncatedText } from "@/components/ui/truncated-text";
import { usePrimaryAsset, type PrimaryAssetSupporter } from "@/hooks/api/useInventoryApi";
import { useFormatter } from "@/i18n";
import { readTableState } from "@/lib/data-table-state";
import { CRITICALITY_LABELS } from "@/lib/organization-profile";
import { AssetSection, Fact } from "./ctem/AssetOverview";
import { ScopedCasesSection } from "./ctem/AssetScopeSections";
import { INVENTORY_PATH, criticalityShortLabel, sourceLabel } from "./ctem/inventory";
import { SourceLogo } from "./ctem/inventory-icons";
import { linkReachLabel, linkRolesText, linkSourceLabel } from "./ctem/primary-asset-links";

/** The supporting asset table opens at 25 rows, the platform's page size; the picker changes it. */
const SUPPORTERS_PAGE_SIZE = 25;
const BUSINESS_TAB = `${INVENTORY_PATH}/business`;
/**
 * The two tables keep their search, filters, sort and page in the URL under their own prefix (UX r2 B5 on #2027,
 * Sam's standards s.3), so Back from an asset lands on the same rows and a deep link reads them cold.
 */
const SUPPORTERS_URL_KEY = "s_";
const CASES_URL_KEY = "oc_";
const NAME_SORT = { key: "name", direction: "asc" } as const;

/**
 * The four security needs a supporting asset inherits from the primary asset (OpenCRQ `SECURITY_NEED_CRITERIA`,
 * `SECURITY_NEEDS` of backend/app/services/organization_context_opencrq_links.py). @i18n-keys
 */
const NEED_LABELS = {
  availability: "Availability",
  integrity: "Integrity",
  confidentiality: "Confidentiality",
  traceability: "Traceability",
} as const;

/** How much of a need the link passes on (`_INHERITANCE_ORDER`: none, lower, full). @i18n-keys */
const INHERITANCE_LABELS = {
  none: "Not inherited",
  lower: "Inherited lower",
  full: "Inherited in full",
} as const;

/** How a supporting asset reaches the primary asset, the values of the Reaches it filter. @i18n-keys */
const THROUGH_LABELS = {
  asset: "Linked directly",
  asset_group: "Through an asset group",
} as const;

/** The table's server sorts (`SUPPORTERS_SORTS` of backend/app/services/ctem/assets/primary_assets.py). */
const SERVER_SORTS = new Set(["name", "criticality"]);

const pick = (table: Readonly<Record<string, string>>, value: string): string | undefined => table[value.trim().toLowerCase()];

/* The library glyph handed to NotFoundState (no direct lucide-react import, src/no-direct-lucide-import.test.ts). */
const GemGlyph = ({ className }: { className?: string }) => <Icon name="gem" size={16} className={className} />;

export default function CtemPrimaryAssetDetail() {
  const { t_i18n } = useFormatter();
  // The primary asset scale (low to critical) of the Business tab; any other value reads on the asset scale.
  const primaryCriticality = (value: string | null | undefined) => {
    const label = pick(CRITICALITY_LABELS, value ?? "");
    return label ? t_i18n(label) : criticalityShortLabel(t_i18n, value || "unknown");
  };
  const { name } = useParams<{ name: string }>();
  const navigate = useNavigate();
  // Page, page size, search, filters and sort all reach the API, read from the table's URL state (the table writes it).
  const [searchParams] = useSearchParams();
  const table = readTableState(searchParams, SUPPORTERS_URL_KEY, { sort: NAME_SORT, pageSize: SUPPORTERS_PAGE_SIZE });
  const serverSort = table.sort && SERVER_SORTS.has(table.sort.key) ? table.sort : NAME_SORT;
  const read = usePrimaryAsset(name, {
    q: table.search,
    offset: table.page * table.pageSize,
    limit: table.pageSize,
    through: (table.filters.through ?? []).join(","),
    source: (table.filters.source ?? []).join(","),
    sort: serverSort.key,
    direction: serverSort.direction,
  });
  const entry = read.data?.primary_asset;
  const supporters = read.data?.supporters;

  if (read.isError && !read.data) {
    return (
      <NotFoundState
        icon={GemGlyph}
        title="Primary asset not found"
        description="No primary asset of the organization has this name: it may have been renamed or removed."
        actionLabel="Back to Inventory"
        onAction={() => navigate(BUSINESS_TAB)}
        backTo={BUSINESS_TAB}
        backLabel="Back to Inventory"
      />
    );
  }

  const counts = supporters?.counts;
  const facts = entry
    ? [
        <Fact key="criticality" icon="gem" label={t_i18n("Criticality")} values={[primaryCriticality(entry.criticality)]} />,
        ...(entry.owner ? [<Fact key="owner" icon="user" label={t_i18n("Owner")} values={[entry.owner]} />] : []),
        ...(entry.business_service ? [<Fact key="service" icon="layers" label={t_i18n("Business service")} values={[entry.business_service]} />] : []),
        <Fact key="source" mark={<SourceLogo source={entry.source || "manual"} />} label={t_i18n("Source")} values={[sourceLabel(t_i18n, entry.source || "manual")]} />,
        ...(counts
          ? [
              <Fact
                key="reach"
                icon="server"
                label={t_i18n("Supporting assets")}
                values={[
                  t_i18n("{count, plural, =0 {None linked yet} one {# linked directly} other {# linked directly}}", { count: counts.through.asset ?? 0 }),
                  t_i18n("{count, plural, =0 {none through an asset group} one {# through an asset group} other {# through asset groups}}", {
                    count: counts.through.asset_group ?? 0,
                  }),
                ]}
              />,
            ]
          : []),
      ]
    : [];

  const needsText = (s: PrimaryAssetSupporter) =>
    Object.entries(s.inherited_needs)
      .map(([need, level]) => {
        const needLabel = pick(NEED_LABELS, need);
        const levelLabel = pick(INHERITANCE_LABELS, level);
        return needLabel && levelLabel ? t_i18n("{need}: {level}", { need: t_i18n(needLabel), level: t_i18n(levelLabel) }) : null;
      })
      .filter((text): text is string => Boolean(text))
      .join(", ");
  // A blank cell reads "None", muted, as the other CTEM tables write an absent value.
  const orNone = (text: string, max: string) =>
    text ? <TruncatedText text={text} className={max} /> : <span className="text-default-secondary">{t_i18n("None")}</span>;

  const columns: DataTableColumn<PrimaryAssetSupporter>[] = [
    {
      key: "name",
      header: "Asset",
      // 12rem below the 4xl container (1080), 16rem above: the table never scrolls sideways (UX r2 B6 on #2027).
      cell: (s) => <TruncatedText text={s.name} className="max-w-[12rem] font-medium @4xl:max-w-[16rem]" />,
      csv: (s) => s.name,
      // The store answers by name: the one server sort.
      sortValue: (s) => s.name.toLowerCase(),
    },
    {
      key: "through",
      header: "Reaches it",
      cell: (s) => <TruncatedText text={linkReachLabel(t_i18n, s)} className="max-w-[32rem]" />,
      csv: (s) => (s.through_kind === "asset_group" ? `asset_group:${s.through}` : "asset"),
    },
    {
      key: "roles",
      header: "Roles",
      cell: (s) => orNone(linkRolesText(t_i18n, s.roles), "max-w-[12rem]"),
      csv: (s) => s.roles.join("; "),
      hideable: true,
    },
    {
      key: "needs",
      header: "Inherited security needs",
      cell: (s) => orNone(needsText(s), "max-w-[14rem]"),
      csv: (s) =>
        Object.entries(s.inherited_needs)
          .map(([need, level]) => `${need}=${level}`)
          .join("; "),
      hideable: true,
      hideBelow: "4xl",
    },
    {
      key: "criticality",
      header: "Criticality",
      cell: (s) => <span className="whitespace-nowrap">{criticalityShortLabel(t_i18n, s.criticality)}</span>,
      csv: (s) => s.criticality,
      // Sorted on the server, on the criticality scale (very high first when descending).
      sortValue: (s) => s.criticality,
      firstSort: "desc",
      hideable: true,
    },
    {
      key: "source",
      header: "Link source",
      cell: (s) => (
        <span className="inline-flex min-w-0 items-center gap-1.5">
          <SourceLogo source={s.source} />
          <TruncatedText text={linkSourceLabel(t_i18n, s.source)} className="max-w-[8rem]" />
        </span>
      ),
      csv: (s) => s.source,
      hideable: true,
      // With Inherited needs, the column that gives way below 4xl, so a long asset name never scrolls the table (UX r2 B6).
      hideBelow: "4xl",
    },
  ];

  // Server filters: the values come from the whole primary asset's counts, so a pill never offers an empty choice.
  const filters: DataTableFilter<PrimaryAssetSupporter>[] = [
    {
      key: "through",
      label: "Reaches it",
      options: Object.keys(counts?.through ?? {}).map((value) => ({ value, label: t_i18n(pick(THROUGH_LABELS, value) ?? THROUGH_LABELS.asset) })),
    },
    {
      key: "source",
      label: "Link source",
      options: Object.keys(counts?.source ?? {}).map((value) => ({ value, label: linkSourceLabel(t_i18n, value) })),
    },
  ];

  return (
    <div className="space-y-4">
      <EntityPageHeader
        backTo={BUSINESS_TAB}
        backLabel="Back to Inventory"
        icon={<Icon name="gem" size={20} aria-hidden />}
        title={entry?.name ?? ""}
        hint={entry?.description || undefined}
        hintLabel={t_i18n("About this primary asset")}
      />

      {entry && (
        <Card className="p-4" data-testid="ctem-primary-asset-overview">
          <div className="grid grid-cols-1 gap-x-6 gap-y-4 md:grid-cols-2 xl:grid-cols-4">{facts}</div>
        </Card>
      )}

      <AssetSection
        id="primary-asset-supporters"
        title={t_i18n("Supporting assets")}
        count={counts?.total}
        empty={!read.isLoading && (counts?.total ?? 0) === 0}
        emptyLabel={t_i18n("No asset of the inventory supports this primary asset yet.")}
      >
        <DataTable<PrimaryAssetSupporter>
          rows={supporters?.items ?? []}
          columns={columns}
          rowKey={(s) => `${s.record_id}|${s.through_kind}|${s.through}`}
          rowHref={(s) => (s.asset_id ? `${INVENTORY_PATH}/assets/${s.asset_id}` : undefined)}
          server={{ total: supporters?.total ?? 0 }}
          urlKey={SUPPORTERS_URL_KEY}
          defaultSort={NAME_SORT}
          filters={filters}
          defaultPageSize={SUPPORTERS_PAGE_SIZE}
          searchPlaceholder={t_i18n("Search assets or asset groups by name")}
          exportName="ctem-primary-asset-supporters"
          isLoading={read.isLoading && !read.data}
          isError={read.isError}
          onRetry={() => void read.refetch()}
          emptyLabel={t_i18n("No asset of the inventory supports this primary asset yet.")}
          noResultsLabel={t_i18n("No asset matches this search")}
          rowTestId="ctem-primary-asset-supporter-row"
        />
      </AssetSection>

      <ScopedCasesSection
        id="primary-asset-cases"
        scope={{ primaryAsset: entry?.name }}
        emptyLabel={t_i18n("No open case reaches this primary asset.")}
        exportName="ctem-primary-asset-cases"
        rowTestId="ctem-primary-asset-case-row"
        urlKey={CASES_URL_KEY}
      />
    </div>
  );
}
