// SPDX-License-Identifier: Apache-2.0

/**
 * The Asset groups tab of CTEM > Inventory (#1178). The asset groups are rows of their own table since #1543 (`GET /asset-groups`, written one
 * row API call per group). The list is short, so search and export run in the page; its filters are the Assets tab's
 * left filter panel (#5261), counted and applied on the server. A row opens the group's page (#1556): its fields and
 * its member assets; the Assets column counts them from the membership index.
 */
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DataTable, TOOLBAR_CONTROL_HEIGHT, type DataTableColumn } from "@/components/ui/data-table";
import { OverflowMenu } from "@/components/ui/overflow-menu";
import { useToast } from "@/components/ui/toast";
import { useAuth } from "@/hooks/useAuth";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useAssetGroupFacets, useAssetGroups, useDeleteAssetGroups, type AssetGroupFilterKey, type AssetGroupRecord } from "@/hooks/api/useInventoryApi";
import { useAssetGroupOwners } from "@/hooks/api/useAssetOwnersApi";
import { useMediaQuery } from "@/hooks/useCompactToolbar";
import { useFormatter } from "@/i18n";
import { readTableState } from "@/lib/data-table-state";
import { formatCount } from "@/lib/number-format";
import { FACETS_BESIDE_QUERY } from "./AssetFacetSidebar";
import { ListFacetSidebar, ListFacetsButton, type ListFacet } from "./ListFacetSidebar";
import { assetFieldLabel, assetGroupPath, sourceLabel } from "./inventory";
import { deletableRows, isSyncedRow } from "./inventory-entries";
import { InventoryEntryDialog, type EntryDialogMode } from "./InventoryEntryDialog";
import { SourceLogo } from "./inventory-icons";
import { ownerDetail, ownerName } from "./AssetOwner";

/** The page header's Add of the Assets and Asset groups tabs (UX round 1 on #1375, B1): one add request the tab answers. */
export type AddRequest = { open: boolean; onClose: () => void };

/** A bulk action of the selection bar: the table toolbar's control height (UX round 1 on #1375, B1). */
export const BULK_ACTION = `${TOOLBAR_CONTROL_HEIGHT} px-3`;

/** The exposure of an asset group, as the Settings table words it. @i18n-keys */
const GROUP_EXPOSURE_LABELS = { yes: "Internet-facing", no: "Not internet-facing", unknown: "Exposure unknown" } as const;

/** A known value's label (translated by the caller), else the value as stored. */
const label = (labels: Record<string, string>, value: string) => labels[value] ?? value;

const GROUPS_URL_KEY = "g_";

/** The facets of the filter panel, in its order (`GET /asset-groups/facets`, #5261). No Owner facet: the Owner
 * column shows the owner set on the group (#5310), never the synced owner text a facet would count. */
const GROUP_FACET_KEYS: readonly AssetGroupFilterKey[] = ["source", "environment", "internet_facing"];

/** The headings of the panel's facets. @i18n-keys */
const GROUP_FACET_LABELS = { source: "Source", environment: "Environment", internet_facing: "Exposure" } as const satisfies Record<AssetGroupFilterKey, string>;

export function AssetGroupsTab({ add }: { add: AddRequest }) {
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const { isAdmin } = useAuth();
  const [searchParams] = useSearchParams();
  const table = readTableState(searchParams, GROUPS_URL_KEY, { sort: null, pageSize: 50 });
  const picked = Object.fromEntries(GROUP_FACET_KEYS.map((key) => [key, table.filters[key] ?? []])) as Record<AssetGroupFilterKey, string[]>;
  const { data, isLoading, isError, refetch } = useAssetGroups({ filters: picked });
  const counts = useAssetGroupFacets(picked);
  // Beside the table only where both fit, as on the Assets tab; below, behind a Filters button of the toolbar.
  const facetsBeside = useMediaQuery(FACETS_BESIDE_QUERY, true);
  const facets: ListFacet[] = GROUP_FACET_KEYS.map((key) => ({
    key,
    label: GROUP_FACET_LABELS[key],
    valueLabel: (value: string) =>
      key === "source"
        ? sourceLabel(t_i18n, value)
        : key === "internet_facing"
          ? t_i18n(label(GROUP_EXPOSURE_LABELS, value))
          : key === "environment"
            ? assetFieldLabel(t_i18n, "environment", value)
            : value,
    leading: key === "source" ? (value: string) => <SourceLogo source={value} /> : undefined,
  }));
  const panel = { facets, counts: counts.data, picked, prefix: GROUPS_URL_KEY, testId: "ctem-inventory-group-facets" };
  const remove = useDeleteAssetGroups();
  const groups = (data?.items ?? []).filter((g) => g.name.trim());
  const [selected, setSelected] = useState<string[]>([]);
  const [dialog, setDialog] = useState<EntryDialogMode | null>(null);
  const [toDelete, setToDelete] = useState<string[] | null>(null);
  const keyOf = (g: AssetGroupRecord) => g.id;
  const selectedGroups = groups.filter((g) => selected.includes(g.id));
  // The owner set on each group (#5310), read in one call for the page: the group page's owner, never the text a
  // source synced (that text is only a suggestion, in the Suggested owners card).
  const owners = useAssetGroupOwners(groups.map((g) => g.id));
  const ownerOf = (g: AssetGroupRecord) => ownerName(owners.data?.items[g.id] ?? null, t_i18n);

  const onDelete = () => {
    if (!toDelete) return;
    remove.mutate(
      toDelete,
      {
        onSuccess: (out) => {
          setSelected([]);
          if (out.refused.length > 0) {
            toast({ title: t_i18n("Nothing was deleted"), description: out.refused.map((r) => r.reason).join("\n"), variant: "error" });
            if (out.written === 0) return;
          }
          toast({ title: t_i18n("{count, plural, one {# entry deleted} other {# entries deleted}}", { count: out.written }), variant: "success" });
        },
        onError: (e) => toast({ title: t_i18n("Nothing was deleted"), description: e.message, variant: "error" }),
      },
    );
  };
  const syncedReason = t_i18n("Synced from its source: exclude it from the sync to remove it.");

  const columns: DataTableColumn<AssetGroupRecord>[] = [
    {
      key: "name",
      header: "Asset group",
      cell: (g) => <TruncatedText text={g.name} className="max-w-[18rem] font-medium" />,
      csv: (g) => g.name,
      sortValue: (g) => g.name.toLowerCase(),
    },
    {
      key: "environment",
      header: "Environment",
      cell: (g) => assetFieldLabel(t_i18n, "environment", g.environment),
      csv: (g) => g.environment,
      sortValue: (g) => g.environment,
      hideable: true,
    },
    {
      key: "exposure",
      header: "Exposure",
      cell: (g) => t_i18n(label(GROUP_EXPOSURE_LABELS, g.internet_facing)),
      csv: (g) => g.internet_facing,
      sortValue: (g) => Object.keys(GROUP_EXPOSURE_LABELS).indexOf(g.internet_facing),
      hideable: true,
    },
    {
      key: "owner",
      header: "CTEM owner",
      cell: (g) => {
        if (owners.isError) return <span className="text-default-secondary">{t_i18n("Owner unknown")}</span>;
        if (owners.isLoading) return null;
        const name = ownerOf(g);
        if (!name) return <span className="text-default-secondary">{t_i18n("No owner")}</span>;
        return <TruncatedText text={name} tip={ownerDetail(owners.data?.items[g.id], t_i18n) || undefined} className="max-w-[12rem]" />;
      },
      csv: (g) => ownerOf(g),
      sortValue: (g) => ownerOf(g).toLowerCase(),
      hideable: true,
      hideBelow: "4xl",
    },
    {
      key: "assets",
      header: "Assets",
      align: "right",
      // The distinct assets in the group; the members its source named that the inventory lacks are said beside.
      cell: (g) => (
        <span className="whitespace-nowrap tabular-nums" data-unresolved={g.unresolved_members ?? 0}>
          {formatCount(intl.locale, g.member_count)}
          {(g.unresolved_members ?? 0) > 0 && (
            <span className="ml-1.5 text-default-secondary">
              {t_i18n("{count, plural, one {+# not in the inventory} other {+# not in the inventory}}", { count: g.unresolved_members ?? 0 })}
            </span>
          )}
        </span>
      ),
      csv: (g) => g.member_count,
      sortValue: (g) => g.member_count,
    },
    {
      key: "tech",
      header: "Software",
      align: "right",
      cell: (g) => formatCount(intl.locale, g.products.length),
      csv: (g) => g.products.join(" "),
      sortValue: (g) => g.products.length,
      hideable: true,
    },
    {
      key: "source",
      header: "Source",
      // The source's logo and name, as the Assets and Software lists draw them (#1729).
      cell: (g) => (
        <span className="inline-flex min-w-0 items-center gap-1.5">
          <SourceLogo source={g.source || "manual"} />
          <TruncatedText text={sourceLabel(t_i18n, g.source || "manual")} className="max-w-[10rem]" />
        </span>
      ),
      csv: (g) => g.source || "manual",
      hideable: true,
      hideBelow: "6xl",
    },
  ];

  return (
    <>
    <div className="flex flex-col gap-6 lg:flex-row lg:items-start">
    {facetsBeside && <ListFacetSidebar {...panel} fitBeside />}
    <div className="min-w-0 flex-1">
    <DataTable<AssetGroupRecord>
      toolbarLead={facetsBeside ? undefined : <ListFacetsButton {...panel} />}
      rows={groups}
      columns={columns}
      rowKey={keyOf}
      rowHref={(g) => assetGroupPath(g.id)}
      rowActions={
        isAdmin
          ? (g) => (
              <OverflowMenu
                label={t_i18n("Actions on {name}", { name: g.name })}
                className="h-7 w-7"
                items={[
                  { id: "update", label: t_i18n("Update"), glyph: "pencil", onSelect: () => setDialog({ kind: "update", id: g.id }) },
                  {
                    id: "delete",
                    label: t_i18n("Delete"),
                    destructive: true,
                    disabled: isSyncedRow(g),
                    disabledReason: isSyncedRow(g) ? syncedReason : undefined,
                    onSelect: () => setToDelete([g.id]),
                  },
                ]}
              />
            )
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
                  <Button size="sm" variant="secondary" className={BULK_ACTION} onClick={() => setDialog({ kind: "bulk", rows: selectedGroups })}>
                    {t_i18n("Update")}
                  </Button>
                  <Button size="sm" variant="secondary" className={BULK_ACTION} onClick={() => setToDelete(deletableRows(selectedGroups).ids)}
                    disabled={remove.isPending || deletableRows(selectedGroups).ids.length === 0}
                  >
                    {t_i18n("Delete")}
                  </Button>
                </>
              ),
            }
          : undefined
      }
      searchFields={(g) => [g.name, g.description, ownerOf(g), ...g.tags]}
      searchPlaceholder={t_i18n("Search...")}
      noFilters="the asset group facets beside the table (or behind the Filters button) are the filter"
      urlKey={GROUPS_URL_KEY}
      storageKey="ctem-inventory-asset-groups"
      exportName="ctem-inventory-asset-groups"
      isLoading={isLoading && !data}
      isError={isError}
      onRetry={() => void refetch()}
      emptyLabel={t_i18n("No asset group yet. Add a source to the inventory to fill it.")}
      rowTestId="ctem-inventory-group-row"
    />
    </div>
    </div>
    <InventoryEntryDialog
      section="asset_groups"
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
    </>
  );
}
