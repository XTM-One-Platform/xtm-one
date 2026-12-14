// SPDX-License-Identifier: Apache-2.0

/**
 * The Software tab of CTEM > Inventory (#1495 slice 2, replaces the retired product list tab): one row per software entity
 * (vendor and product across every asset and SBOM) with its type, its version and asset counts, its CPE and how sure
 * it is, and its sources; each row opens the software's page. Paged and filtered on the server, the row pattern of
 * the Assets tab (#1476), with the Assets tab's left filter panel (#5261): Type, Origin, Source and CPE state, counted
 * on the server. An administrator adds a software by hand from the page header (#5261, Sam 13 Dec 2026).
 */
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { Dialog } from "@/components/ui/dialog";
import { useToast } from "@/components/ui/toast";
import { TruncatedText } from "@/components/ui/truncated-text";
import { type SoftwareFilterKey, type SoftwareSummary, useDeleteSoftware, useSoftwareFacets, useSoftwareList } from "@/hooks/api/useInventoryApi";
import { useAuth } from "@/hooks/useAuth";
import { useMediaQuery } from "@/hooks/useCompactToolbar";
import { useFormatter } from "@/i18n";
import { readTableState, storedPageSize } from "@/lib/data-table-state";
import { formatCount } from "@/lib/number-format";
import { CPE_STATE_LABELS, SOFTWARE_ORIGIN_LABELS, SOFTWARE_TYPE_LABELS, assetFieldLabel, softwarePath, sourceLabel } from "./inventory";
import { SourceLogo } from "./inventory-icons";
import { BULK_ACTION, type AddRequest } from "./InventoryProfileTabs";
import { softwareDeletable } from "./inventory-entries";
import { FACETS_BESIDE_QUERY } from "./AssetFacetSidebar";
import { ListFacetSidebar, ListFacetsButton, type ListFacet } from "./ListFacetSidebar";
import { SoftwareEntryDialog } from "./SoftwareEntryDialog";

const SOFTWARE_URL_KEY = "s_";
const SOFTWARE_STORAGE_KEY = "ctem-inventory-software";
const PAGE_SIZE = 50;
const NAME_SORT = { key: "name", direction: "asc" } as const;

/** The facets of the filter panel, in its order (`GET /software/facets`, #5261). */
const SOFTWARE_FACET_KEYS: readonly SoftwareFilterKey[] = ["type", "origin", "source", "cpe_state"];

/** The headings of the panel's facets. @i18n-keys */
const SOFTWARE_FACET_LABELS = { type: "Type", origin: "Origin", source: "Source", cpe_state: "CPE state" } as const satisfies Record<SoftwareFilterKey, string>;

/** The stored values of a facet with fixed words, kept here so the panel and the cells say the same thing. */
const SOFTWARE_FACET_FIELDS: Partial<Record<SoftwareFilterKey, { field: string; values: Record<string, string> }>> = {
  type: { field: "software_type", values: SOFTWARE_TYPE_LABELS },
  origin: { field: "origin", values: SOFTWARE_ORIGIN_LABELS },
  cpe_state: { field: "cpe_state", values: CPE_STATE_LABELS },
};

export function SoftwareTab({ add }: { add?: AddRequest }) {
  const { t_i18n, intl } = useFormatter();
  const [searchParams] = useSearchParams();
  const table = readTableState(searchParams, SOFTWARE_URL_KEY, {
    sort: NAME_SORT,
    pageSize: storedPageSize(SOFTWARE_STORAGE_KEY, PAGE_SIZE),
  });
  const picked = Object.fromEntries(SOFTWARE_FACET_KEYS.map((key) => [key, table.filters[key] ?? []])) as Record<SoftwareFilterKey, string[]>;
  const { data, isLoading, isError, refetch } = useSoftwareList({
    q: table.search,
    offset: table.page * table.pageSize,
    limit: table.pageSize,
    filters: picked,
  });
  const counts = useSoftwareFacets({ q: table.search, filters: picked });
  // Beside the table only where both fit, as on the Assets tab; below, behind a Filters button of the toolbar.
  const facetsBeside = useMediaQuery(FACETS_BESIDE_QUERY, true);
  const facets: ListFacet[] = SOFTWARE_FACET_KEYS.map((key) => {
    const fixed = SOFTWARE_FACET_FIELDS[key];
    return {
      key,
      label: SOFTWARE_FACET_LABELS[key],
      valueLabel: (value: string) => (fixed ? assetFieldLabel(t_i18n, fixed.field, value) : sourceLabel(t_i18n, value)),
      leading: key === "source" ? (value: string) => <SourceLogo source={value} /> : undefined,
    };
  });
  const panel = { facets, counts: counts.data, picked, prefix: SOFTWARE_URL_KEY, testId: "ctem-inventory-software-facets" };
  // Selection and bulk Delete (#1729), the Asset groups pattern: a synced software is skipped and counted.
  const { isAdmin } = useAuth();
  const { toast } = useToast();
  const remove = useDeleteSoftware();
  const [selected, setSelected] = useState<string[]>([]);
  const [toDelete, setToDelete] = useState<string[] | null>(null);
  const picks = softwareDeletable((data?.items ?? []).filter((s) => selected.includes(s.id)));
  const onDelete = () => {
    if (!toDelete) return;
    remove.mutate(toDelete, {
      onSuccess: (out) => {
        setSelected([]);
        if (out.refused.length > 0) {
          toast({ title: t_i18n("Nothing was deleted"), description: out.refused.map((r) => r.reason).join("\n"), variant: "error" });
          if (out.written === 0) return;
        }
        toast({ title: t_i18n("{count, plural, one {# entry deleted} other {# entries deleted}}", { count: out.written }), variant: "success" });
      },
      onError: (e) => toast({ title: t_i18n("Nothing was deleted"), description: e.message, variant: "error" }),
    });
  };

  const columns: DataTableColumn<SoftwareSummary>[] = [
    {
      key: "name",
      header: "Software",
      cell: (s) => <TruncatedText text={s.name} className="max-w-[18rem] font-medium" />,
      csv: (s) => s.name,
      // The store answers by name: the one server sort.
      sortValue: (s) => s.name.toLowerCase(),
    },
    {
      key: "type",
      header: "Type",
      cell: (s) => assetFieldLabel(t_i18n, "software_type", s.type),
      csv: (s) => s.type,
      hideable: true,
    },
    {
      key: "assets",
      header: "Assets",
      align: "right",
      hint: t_i18n("The number of assets running the software, each counted once whatever its versions."),
      cell: (s) => formatCount(intl.locale, s.asset_count),
      csv: (s) => s.asset_count,
    },
    {
      key: "versions",
      header: "Versions",
      align: "right",
      // A software with a version no source knows says so beside the count, never an empty cell.
      cell: (s) => (
        <span className="inline-flex items-center gap-1.5">
          {formatCount(intl.locale, s.version_count)}
          {s.has_unknown_version && <span className="content-caption text-default-secondary">{t_i18n("incl. unknown")}</span>}
        </span>
      ),
      csv: (s) => s.version_count,
      hideable: true,
    },
    {
      key: "cpe",
      header: "CPE",
      cell: (s) =>
        s.cpe ? (
          <TruncatedText text={s.cpe} className="max-w-[16rem] font-mono" />
        ) : (
          <span className="text-default-secondary">{assetFieldLabel(t_i18n, "cpe_state", s.cpe_state)}</span>
        ),
      csv: (s) => s.cpe,
      hideable: true,
      hideBelow: "4xl",
    },
    {
      key: "sources",
      header: "Sources",
      // The logo of each source and their names, as the Assets tab draws them (#1367, point 8a).
      cell: (s) => (
        <span className="inline-flex min-w-0 items-center gap-1.5">
          {s.sources.map((source) => (
            <SourceLogo key={source} source={source} />
          ))}
          <TruncatedText text={s.sources.map((source) => sourceLabel(t_i18n, source)).join(", ")} className="max-w-[10rem]" />
        </span>
      ),
      csv: (s) => s.sources.join(" "),
      hideable: true,
    },
  ];

  return (
    <>
    <div className="flex flex-col gap-6 lg:flex-row lg:items-start">
    {facetsBeside && <ListFacetSidebar {...panel} fitBeside />}
    <div className="min-w-0 flex-1">
    <DataTable<SoftwareSummary>
      toolbarLead={facetsBeside ? undefined : <ListFacetsButton {...panel} />}
      rows={data?.items ?? []}
      columns={columns}
      rowKey={(s) => s.id}
      rowHref={(s) => softwarePath(s.id)}
      selection={
        isAdmin
          ? {
              selected,
              onChange: setSelected,
              actions: (
                <Button
                  size="sm"
                  variant="secondary"
                  className={BULK_ACTION}
                  onClick={() => setToDelete(picks.ids)}
                  disabled={remove.isPending || picks.ids.length === 0}
                  data-testid="ctem-software-bulk-delete"
                >
                  {t_i18n("Delete")}
                </Button>
              ),
            }
          : undefined
      }
      server={{ total: data?.total ?? 0 }}
      urlKey={SOFTWARE_URL_KEY}
      storageKey={SOFTWARE_STORAGE_KEY}
      defaultSort={NAME_SORT}
      defaultPageSize={PAGE_SIZE}
      searchPlaceholder={t_i18n("Search software by name or vendor")}
      noFilters="the software facets beside the table (or behind the Filters button) are the filter"
      exportName="ctem-inventory-software"
      isLoading={isLoading && !data}
      isError={isError}
      onRetry={() => void refetch()}
      emptyLabel={t_i18n("No software yet. It fills from the software your sources report and the software you add.")}
      noResultsLabel={t_i18n("No software matches this search")}
      rowTestId="ctem-inventory-software-row"
    />
    </div>
    </div>
    {add && (
      <Dialog open={add.open} onOpenChange={(open) => !open && add.onClose()}>
        {add.open && <SoftwareEntryDialog onClose={add.onClose} />}
      </Dialog>
    )}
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
