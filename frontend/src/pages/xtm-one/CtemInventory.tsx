// SPDX-License-Identifier: Apache-2.0

/**
 * CTEM > Inventory `/ctem/inventory/:tab?` (#1178, Sam 22 Nov 2026): the organization's assets, read from the
 * canonical asset store (one asset per real thing across sources, dev-docs/asset-model.md section 9), and their
 * software, one entity per vendor and product (#1495). Every list is paginated on the server, so 10,000 assets read
 * as fast as ten.
 */
import { useEffect, useState } from "react";
import { Navigate, useSearchParams } from "react-router-dom";
import { BackButton } from "@/components/ui/back-button";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { useToast } from "@/components/ui/toast";
import { DetailTabs } from "@/components/ui/detail-tabs";
import { OverflowMenu } from "@/components/ui/overflow-menu";
import { TruncatedText } from "@/components/ui/truncated-text";
import { Icon } from "@filigran/design-system";
import {
  useAssetFacets,
  useCanonicalAssets,
  useDeleteAssetRecords,
  useRecordAssetDecision,
  type AssetFilterKey,
  type AssetSortKey,
  type CanonicalAssetSummary,
} from "@/hooks/api/useInventoryApi";
import { useEffectiveOwners } from "@/hooks/api/useAssetOwnersApi";
import { useTabParam } from "@/hooks/useTabParam";
import { useAuth } from "@/hooks/useAuth";
import { OrganizationSection } from "@/pages/settings/OrganizationSection";
import { useFormatter } from "@/i18n";
import { readTableState, storedPageSize } from "@/lib/data-table-state";
import { formatCount } from "@/lib/number-format";
import { ListPageHeader } from "@/components/ui/list-page-header";
import { PageConfigurationButton } from "@/components/ui/page-configuration-button";
import { CategoryMark, OsMark, SourceLogo } from "./ctem/inventory-icons";
import { OwnerCell, ownerName } from "./ctem/AssetOwner";
import { AssetFacetSidebar, AssetFacetsButton, FACETS_BESIDE_QUERY, SIDEBAR_FACETS } from "./ctem/AssetFacetSidebar";
import { useMediaQuery } from "@/hooks/useCompactToolbar";
import { AssetGroupsTab, BULK_ACTION, type AddRequest } from "./ctem/InventoryProfileTabs";
import { deletableRows, recordRefs, type RowRef } from "./ctem/inventory-entries";
import { InventoryEntryDialog, type EntryDialogMode } from "./ctem/InventoryEntryDialog";
import { AssetRetentionCard } from "./ctem/AssetRetentionCard";
import { AssetMatchingCard, InventorySourcesCard } from "./ctem/InventorySourcesCard";
import { UnresolvedOwnersCard } from "./ctem/UnresolvedOwnersCard";
import { SoftwareTab } from "./ctem/SoftwareTab";
import { INVENTORY_LABEL, INVENTORY_PATH, assetCategory, assetCategoryLabel, assetFieldLabel, criticalityShortLabel, sourceLabel } from "./ctem/inventory";
import { BUSINESS_TAB_CARDS, INVENTORY_TABS, RETIRED_TABS, type InventoryTab } from "./ctem/inventory-tabs";
import { CASES_CONFIGURATION_PATH } from "@/lib/organization-profile-tabs";

const ASSETS_URL_KEY = "a_";
const ASSETS_STORAGE_KEY = "ctem-inventory-assets";
const PAGE_SIZE = 50;
const NAME_SORT = { key: "name", direction: "asc" } as const;
/** The columns the server sorts (#7460); any other key of an old link reads as the name. */
const ASSET_SORTS: readonly AssetSortKey[] = ["name", "first_seen", "last_seen"];


/**
 * The query parameter of the former Asset matching view (UX round 2 on #1254, B7). Asset matching now sits under the syncs
 * table (Sam, 23 Nov 2026): an old link lands on the Configuration page and scrolls to the card, the parameter dropped.
 */
const MATCHING_PARAM = "matching";

/** The most records one merge names (organization_asset_store.MAX_MERGE_RECORDS). */
const MAX_MERGE_RECORDS = 50;

function AssetsTab({ add }: { add: AddRequest }) {
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const { isAdmin } = useAuth();
  const [searchParams] = useSearchParams();
  const table = readTableState(searchParams, ASSETS_URL_KEY, {
    sort: NAME_SORT,
    pageSize: storedPageSize(ASSETS_STORAGE_KEY, PAGE_SIZE),
  });
  // The sidebar's facets (#1501): OR within one, AND across them; the counts follow the search and the other picks.
  const picked = Object.fromEntries(SIDEBAR_FACETS.map((key) => [key, table.filters[key] ?? []])) as Record<AssetFilterKey, string[]>;
  const sort = ASSET_SORTS.find((key) => key === table.sort?.key);
  const { data, isLoading, isError, refetch } = useCanonicalAssets({
    q: table.search,
    sort: sort ?? "name",
    order: sort ? table.sort?.direction : "asc",
    offset: table.page * table.pageSize,
    limit: table.pageSize,
    filters: picked,
  });
  const facets = useAssetFacets({ q: table.search, filters: picked });
  // Beside the table only where both fit (UX r4 B1); below, the same facets behind a Filters button of the toolbar.
  const facetsBeside = useMediaQuery(FACETS_BESIDE_QUERY, true);
  const decide = useRecordAssetDecision();
  const [selected, setSelected] = useState<string[]>([]);
  const [confirmMerge, setConfirmMerge] = useState(false);
  // Entity management (#1367, point 2; row APIs since #1543): Add, the row menu and the bulk actions write the asset
  // records behind each canonical asset, one row API call each, never the whole profile.
  const remove = useDeleteAssetRecords();
  const [dialog, setDialog] = useState<EntryDialogMode | null>(null);
  const [toDelete, setToDelete] = useState<{ ids: string[]; assetIds: string[] } | null>(null);
  // An asset whose every record a sync owns cannot be deleted here.
  const handIds = (a: CanonicalAssetSummary) => deletableRows(recordRefs([a])).ids;
  const updateMode = (refs: RowRef[]): EntryDialogMode => (refs.length === 1 ? { kind: "update", id: refs[0].id } : { kind: "bulk", rows: refs });
  const selectedAssets = (data?.items ?? []).filter((a) => selected.includes(a.id));
  const askDelete = (assets: readonly CanonicalAssetSummary[]) =>
    setToDelete({ ids: assets.flatMap(handIds), assetIds: assets.filter((a) => recordRefs([a]).every((r) => handIds(a).includes(r.id))).map((a) => a.id) });
  const onDelete = () => {
    if (!toDelete) return;
    remove.mutate(
      toDelete,
      {
        onSuccess: (out) => {
          setSelected([]);
          toast({ title: t_i18n("{count, plural, one {# entry deleted} other {# entries deleted}}", { count: out.removed.length }), variant: "success" });
        },
        onError: (error) => toast({ title: t_i18n("Nothing was deleted"), description: error.message, variant: "error" }),
      },
    );
  };
  const syncedReason = t_i18n("Synced from its source: exclude it from the sync to remove it.");

  const rows = data?.items ?? [];
  // The owner of each asset of the page (#5152): one read per page, every reader, with its origin.
  const owners = useEffectiveOwners(rows.map((a) => a.id));
  const mergeRecords = rows
    .filter((a) => selected.includes(a.id))
    .flatMap((a) => a.records ?? [])
    .map((r) => ({ source: r.source, external_id: r.external_id }));
  const canMerge = selected.length >= 2 && mergeRecords.length >= 2 && mergeRecords.length <= MAX_MERGE_RECORDS;
  const onMerge = () => {
    decide.mutate(
      { kind: "merge", records: mergeRecords },
      {
        onSuccess: () => {
          setSelected([]);
          toast({ title: t_i18n("Assets merged into one"), variant: "success" });
        },
        onError: (error) => toast({ title: t_i18n("The assets were not merged"), description: error.message, variant: "error" }),
      },
    );
  };

  const columns: DataTableColumn<CanonicalAssetSummary>[] = [
    {
      key: "name",
      header: "Asset",
      cell: (a) => (
        <span className="inline-flex min-w-0 items-center gap-1.5">
          <TruncatedText text={a.name} className="max-w-[16rem] font-medium" />
          {a.stale && <Badge variant="outline" className="shrink-0 whitespace-nowrap">{t_i18n("Stale asset")}</Badge>}
        </span>
      ),
      csv: (a) => a.name,
      sortValue: (a) => a.name.toLowerCase(),
    },
    {
      key: "category",
      header: "Category",
      cell: (a) => (
        <span className="inline-flex min-w-0 items-center gap-1.5">
          <CategoryMark category={a.category} subcategory={a.subcategory} />
          <TruncatedText text={assetCategoryLabel(t_i18n, a)} className="max-w-[16rem]" />
        </span>
      ),
      csv: (a) => assetCategory(a),
      hideable: true,
    },
    {
      key: "criticality",
      header: "Criticality",
      // One line at every width: the short "Unknown" under the heading, never wrapped (#1501 UX r1 B2).
      cell: (a) => <span className="whitespace-nowrap">{criticalityShortLabel(t_i18n, a.criticality)}</span>,
      csv: (a) => a.criticality,
      hideable: true,
    },
    {
      key: "exposure",
      header: "Internet facing",
      cell: (a) => assetFieldLabel(t_i18n, "internet_facing", a.internet_facing),
      csv: (a) => a.internet_facing,
      hideable: true,
      hideBelow: "4xl",
    },
    {
      key: "owner",
      header: "CTEM owner",
      cell: (a) => <OwnerCell effective={owners.data?.items[a.id]} failed={owners.isError} />,
      csv: (a) => ownerName(owners.data?.items[a.id]?.owner, t_i18n),
      hideable: true,
      hideBelow: "6xl",
    },
    // The asset owner and the device user (#5583 UX r2 B3): informational, off by default, each with its facet.
    // Plain text: the row is one link to the asset page, which links each name to its identity.
    {
      key: "asset_owner",
      header: "Asset owner",
      cell: (a) => <span className="block truncate">{a.asset_owner ?? ""}</span>,
      csv: (a) => a.asset_owner ?? "",
      hideable: true,
      defaultHidden: true,
      hideBelow: "6xl",
    },
    {
      key: "device_user",
      header: "Device user",
      cell: (a) => <span className="block truncate">{a.device_user ?? ""}</span>,
      csv: (a) => a.device_user ?? "",
      hideable: true,
      defaultHidden: true,
      hideBelow: "6xl",
    },
    {
      key: "os",
      header: "OS",
      cell: (a) =>
        a.os_family || a.os_version ? (
          <span className="inline-flex min-w-0 items-center gap-1.5">
            <OsMark family={a.os_family} />
            <TruncatedText text={[a.os_family, a.os_version].filter(Boolean).join(" ")} className="max-w-[12rem]" />
          </span>
        ) : null,
      csv: (a) => [a.os_family, a.os_version].filter(Boolean).join(" "),
      hideable: true,
      hideBelow: "6xl",
    },
    // When its sources first and last saw it (#7460): off by default, sorted by the server.
    ...([
      ["first_seen", "First seen"],
      ["last_seen", "Last seen"],
    ] as const).map(
      ([key, header]): DataTableColumn<CanonicalAssetSummary> => ({
        key,
        header,
        // The day with its year, as on the asset page: a first seen date is often years old.
        cell: (a) => <span className="whitespace-nowrap">{a[key] ? intl.formatDate(a[key], { dateStyle: "medium" }) : "-"}</span>,
        csv: (a) => a[key] ?? "",
        sortValue: (a) => a[key] ?? "",
        firstSort: "desc",
        hideable: true,
        defaultHidden: true,
        hideBelow: "6xl",
      }),
    ),
    {
      key: "software",
      header: "Software",
      align: "right",
      cell: (a) => formatCount(intl.locale, a.software_count),
      csv: (a) => a.software_count,
      hideable: true,
      // The table fits its pane at 1080 (UX round 1 on #1375, B3): the count steps aside first.
      hideBelow: "4xl",
    },
    {
      key: "sources",
      header: "Sources",
      // The logo of each source, its name beside the first and on hover (#1367, point 8a).
      cell: (a) => (
        <span className="inline-flex min-w-0 items-center gap-1.5">
          {a.sources.map((source) => (
            <SourceLogo key={source} source={source} />
          ))}
          <TruncatedText text={a.sources.map((source) => sourceLabel(t_i18n, source)).join(", ")} className="max-w-[10rem]" />
        </span>
      ),
      csv: (a) => a.sources.join(" "),
      hideable: true,
    },
  ];

  return (
    <>
      <div className="flex flex-col gap-6 lg:flex-row lg:items-start">
      {facetsBeside && <AssetFacetSidebar facets={facets.data} picked={picked} prefix={ASSETS_URL_KEY} fitBeside />}
      <div className="min-w-0 flex-1">
      <DataTable<CanonicalAssetSummary>
        toolbarLead={facetsBeside ? undefined : <AssetFacetsButton facets={facets.data} picked={picked} prefix={ASSETS_URL_KEY} />}
        rows={rows}
        columns={columns}
        rowKey={(a) => a.id}
        rowHref={(a) => `${INVENTORY_PATH}/assets/${a.id}`}
        server={{ total: data?.total ?? 0 }}
        urlKey={ASSETS_URL_KEY}
        storageKey={ASSETS_STORAGE_KEY}
        defaultSort={NAME_SORT}
        defaultPageSize={PAGE_SIZE}
        searchPlaceholder={t_i18n("Search assets by name")}
        noFilters="the asset facets beside the table (or behind the Facets button) are the filter"
        exportName="ctem-inventory-assets"
        isLoading={isLoading && !data}
        isError={isError}
        onRetry={() => void refetch()}
        emptyLabel={t_i18n("No asset yet. Add a source to the inventory to fill it.")}
        noResultsLabel={t_i18n("No asset matches this search")}
        rowTestId="ctem-inventory-asset-row"
        rowActions={
          isAdmin
            ? (a) => {
                const refs = recordRefs([a]);
                const deletable = handIds(a);
                return (
                  <OverflowMenu
                    label={t_i18n("Actions on {name}", { name: a.name })}
                    className="h-7 w-7"
                    items={[
                      {
                        id: "update",
                        label: t_i18n("Update"),
                        glyph: "pencil",
                        disabled: refs.length === 0,
                        onSelect: () => setDialog(updateMode(refs)),
                      },
                      {
                        id: "delete",
                        label: t_i18n("Delete"),
                        destructive: true,
                        disabled: deletable.length === 0,
                        disabledReason: deletable.length === 0 ? syncedReason : undefined,
                        onSelect: () => askDelete([a]),
                      },
                    ]}
                  />
                );
              }
            : undefined
        }
        rowActionsWidth={48}
        selection={
          isAdmin
            ? {
                selected,
                onChange: setSelected,
                actions: (
                  <>
                    <Button size="sm" variant="secondary" className={BULK_ACTION} disabled={recordRefs(selectedAssets).length === 0}
                      onClick={() => setDialog({ kind: "bulk", rows: recordRefs(selectedAssets) })}>
                      {t_i18n("Update")}
                    </Button>
                    <Button
                      size="sm"
                      variant="secondary"
                      className={BULK_ACTION}
                      disabled={remove.isPending || selectedAssets.every((a) => handIds(a).length === 0)}
                      onClick={() => askDelete(selectedAssets)}
                    >
                      {t_i18n("Delete")}
                    </Button>
                    <Button size="sm" variant="secondary" className={BULK_ACTION} disabled={!canMerge || decide.isPending} onClick={() => setConfirmMerge(true)}>
                      {t_i18n("Merge into one asset")}
                    </Button>
                  </>
                ),
              }
            : undefined
        }
      />
      </div>
      </div>
      <InventoryEntryDialog
        section="assets_exposure"
        mode={dialog ?? (add.open ? { kind: "add" } : null)}
        onOpenChange={(o) => {
          if (o) return;
          setDialog(null);
          add.onClose();
        }}
        onSaved={() => setSelected([])}
      />
      <ConfirmDialog
        open={toDelete !== null}
        onOpenChange={(o) => !o && setToDelete(null)}
        variant="danger"
        title={t_i18n("Delete these entries?")}
        description={t_i18n("The entries entered by hand are deleted. A synced entry stays: its sync owns it.")}
        confirmLabel={t_i18n("Delete")}
        onConfirm={onDelete}
      />
      <ConfirmDialog
        open={confirmMerge}
        onOpenChange={setConfirmMerge}
        title={t_i18n("Merge these assets?")}
        description={t_i18n(
          "Their source records become one asset, whatever their identifiers say. The merge is audited and lasts across syncs.",
        )}
        confirmLabel={t_i18n("Merge")}
        onConfirm={onMerge}
      />
    </>
  );
}

/** The page's primary add action per tab that holds rows a person enters (#5261: Software too). @i18n-keys */
const ADD_LABELS = {
  assets: "Add an asset",
  "asset-groups": "Add an asset group",
  software: "Add a software",
} as const;

/** The test id of each tab's add action. */
const ADD_TEST_IDS: Record<keyof typeof ADD_LABELS, string> = {
  assets: "ctem-inventory-asset-add",
  "asset-groups": "ctem-inventory-group-add",
  software: "ctem-inventory-software-add",
};

export default function CtemInventory() {
  const { t_i18n } = useFormatter();
  const [tab] = useTabParam<InventoryTab>("assets");
  // No page-level Edit mode any more (#1367, point 2): each tab manages its rows (Add, row menu, bulk actions).
  const [searchParams, setSearchParams] = useSearchParams();
  const { isAdmin, isLoading: authLoading } = useAuth();
  const [adding, setAdding] = useState(false);
  const add: AddRequest = { open: adding, onClose: () => setAdding(false) };
  // Asset matching is read by everyone, edited by administrators inside its own card, under the syncs table.
  const matchingLink = tab === "configuration" && searchParams.get(MATCHING_PARAM) === "1";
  useEffect(() => {
    if (!matchingLink || !isAdmin) return;
    document.querySelector('[data-testid="ctem-inventory.matching"]')?.scrollIntoView({ block: "start" });
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.delete(MATCHING_PARAM);
        return next;
      },
      { replace: true },
    );
  }, [matchingLink, isAdmin, setSearchParams]);
  // Configuration is a page of its own, not a tab (#1367, point 4): the standard back link to the inventory, its title,
  // the syncs table, then Asset matching and the stale and removed assets below it with no click (Sam, 23 Nov 2026: no
  // header button).
  // #5131 (Sam, 12 Dec 2026): every reader of the inventory follows its sources and syncs, read-only; the writes stay
  // administrators only.
  const query = searchParams.toString();
  if (RETIRED_TABS[tab]) return <Navigate to={`${INVENTORY_PATH}/${RETIRED_TABS[tab]}${query ? `?${query}` : ""}`} replace />;
  // The Exposure policy tab moved to CTEM > Cases > Configuration (#5131): an old link lands there, its ?card= kept.
  if (tab === "exposure") {
    return <Navigate to={`${CASES_CONFIGURATION_PATH}${query ? `?${query}` : ""}`} replace />;
  }
  if (tab === "configuration") {
    if (authLoading) return null;
    return (
      <div className="space-y-4" data-testid="ctem-inventory-configuration-page">
        <BackButton to={INVENTORY_PATH} label="Back to Inventory" />
        <ListPageHeader
          title={t_i18n("Configuration")}
          info={t_i18n("The platforms each sync reads once or on a schedule, the agents and partners writing through the API and CSV imports. Rows entered by hand are filtered on each tab. Asset matching merges the records of several sources into one asset. An asset no source sees any more is marked stale, then removed.")}
          infoLabel={t_i18n("About the inventory configuration")}
        />
        <InventorySourcesCard />
        <AssetMatchingCard />
        <AssetRetentionCard />
        {/* Administrators only, drawn when a source suggested owners nobody matched (#5152). */}
        <UnresolvedOwnersCard />
      </div>
    );
  }
  return (
    <div className="space-y-4">
      {/* The app's standard list header (#1367, Sam 23 Nov 2026: no band with a surface and a border). */}
      <ListPageHeader
        title={t_i18n(INVENTORY_LABEL)}
        info={t_i18n("One asset per real thing across your sources: the records of several sources on one thing are merged on their identifiers. The software tab lists every software the assets run, with its versions and where it is installed.")}
        infoLabel={t_i18n("About the inventory")}
        actions={
          <span className="flex flex-wrap items-center gap-2">
              {/* Configuration, a secondary action top right (#1367, point 4: a button, not a tab), for every reader (#5131:
                  read-only for non-administrators). Named and drawn as the Signals page's Configuration (Sam, 11 Dec 2026):
                  the page holds the inventory's sources and its destinations. Secondary before the filled action, which
                  stays at the right end (design-system Page-title actions). */}
              <PageConfigurationButton to={`${INVENTORY_PATH}/configuration`} testId="ctem-inventory-configuration" />
              {isAdmin && (tab === "assets" || tab === "asset-groups" || tab === "software") && (
                // The tab's add action, outside the table toolbar (UX round 1 on #1375, B1), the page's primary action
                // (Sam, 23 Nov 2026: Add filled, Sources outlined).
                <Button
                  className="gap-1.5"
                  onClick={() => setAdding(true)}
                  data-testid={ADD_TEST_IDS[tab as keyof typeof ADD_LABELS]}
                >
                  <Icon name="plus" size={16} aria-hidden /> {t_i18n(ADD_LABELS[tab as keyof typeof ADD_LABELS])}
                </Button>
              )}
            </span>
        }
      />
      <DetailTabs<InventoryTab> ariaLabel={t_i18n("Inventory sections")} active={tab} tabs={[...INVENTORY_TABS]} />
      {tab === "business" ? (
        // The business inputs moved from Settings > Organization (#1690): read for everyone, Edit for administrators.
        <OrganizationSection embed={{ cards: BUSINESS_TAB_CARDS, readOnly: !isAdmin }} />
      ) : tab === "asset-groups" ? (
        <AssetGroupsTab add={add} />
      ) : tab === "software" ? (
        <SoftwareTab add={add} />
      ) : (
        <AssetsTab add={add} />
      )}
    </div>
  );
}
