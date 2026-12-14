// SPDX-License-Identifier: Apache-2.0

/**
 * Suggested owners to map (#5152, #5393): the owner texts a sync suggested that no account (email) or team (name)
 * matched, listed for administrators on the inventory sources page. The shared data table in server mode: the API
 * searches the text and the asset or group name, filters by source and by kind, sorts and pages, and lists only the
 * suggestions whose asset or asset group still exists. The whole row opens the asset or the group; Set owner opens the
 * team and people picker under the row, and the row leaves the list once an owner is set. Nothing to map draws no
 * card; the header counts every suggestion left.
 */
import { useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { SettingsCard } from "@/components/ui/settings-form";
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  useAssetGroupOwner,
  useEffectiveOwners,
  useUnresolvedOwners,
  type EffectiveOwner,
  type UnresolvedOwner,
  type UnresolvedOwnersQuery,
} from "@/hooks/api/useAssetOwnersApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import type { DataTableSort, DataTableState } from "@/lib/data-table-state";
import { formatCount } from "@/lib/number-format";
import { OwnerPicker, assetPickerOwners } from "./AssetOwner";
import { INVENTORY_PATH, assetGroupPath, sourceLabel } from "./inventory";

const PAGE_SIZE = 25;
const DEFAULT_SORT: DataTableSort = { key: "text", direction: "asc" };
const SORT_KEYS: readonly NonNullable<UnresolvedOwnersQuery["sort"]>[] = ["text", "subject", "source", "kind"];
const KINDS = ["asset", "asset_group"] as const;
/** The source of the one-time conversion of the former text owners (#5150), as the backend stores it. */
const TEXT_OWNER_SOURCE = "text owner";

/** Column widths in px under the fixed layout: the suggested owner takes what is left. */
const COLUMN_WIDTHS = { subject: 240, kind: 120, source: 144, actions: 128 } as const;

/** The page of the asset or group a suggestion names. */
export function unresolvedSubjectPath(row: Pick<UnresolvedOwner, "subject_kind" | "subject_id">): string {
  return row.subject_kind === "asset_group" ? assetGroupPath(row.subject_id) : `${INVENTORY_PATH}/assets/${row.subject_id}`;
}

/** The source a suggestion came from, as people read it: the former owner field of the inventory reads as such. */
export function suggestionSourceLabel(t: Parameters<typeof sourceLabel>[0], source: string): string {
  if (source === TEXT_OWNER_SOURCE) return t("Former owner field");
  return sourceLabel(t, source);
}

/** The server query a table state asks for (pure). */
export function unresolvedQuery(state: Pick<DataTableState, "search" | "sort" | "page" | "pageSize" | "filters">): UnresolvedOwnersQuery {
  const key = state.sort?.key ?? DEFAULT_SORT.key;
  return {
    offset: state.page * state.pageSize,
    limit: state.pageSize,
    q: state.search,
    sort: (SORT_KEYS as readonly string[]).includes(key) ? (key as UnresolvedOwnersQuery["sort"]) : "text",
    direction: state.sort?.direction ?? DEFAULT_SORT.direction,
    sources: state.filters.source ?? [],
    kinds: (state.filters.kind ?? []).filter((kind) => (KINDS as readonly string[]).includes(kind)),
  };
}

const rowKey = (row: UnresolvedOwner) => `${row.subject_kind}:${row.subject_key}`;

/**
 * The picker opens on what the subject resolves to today (UX r2 B1 on #5179), as on the asset and group pages: an
 * asset's effective owner through `assetPickerOwners`, a group's own owner; "No owner" only when nothing remains.
 */
function RowPicker({ row, effective, onDone }: { row: UnresolvedOwner; effective: EffectiveOwner | undefined; onDone: () => void }) {
  const isGroup = row.subject_kind === "asset_group";
  const groupRead = useAssetGroupOwner(isGroup ? row.subject_id : undefined);
  if (isGroup && groupRead.isLoading) return null;
  const picker = isGroup ? { current: groupRead.data?.owner ?? null, fallback: null } : assetPickerOwners(effective);
  return (
    <div className="px-3 py-2" data-testid="ctem-inventory.unresolved-owners.picker">
      <OwnerPicker subject={row.subject_kind} id={row.subject_id} {...picker} labelledBy={`unresolved-owner-${rowKey(row)}`} onDone={onDone} />
    </div>
  );
}

export function UnresolvedOwnersCard() {
  const { t_i18n, locale } = useFormatter();
  const { isAdmin } = useAuth();
  const [state, setState] = useState<DataTableState>({ search: "", sort: DEFAULT_SORT, page: 0, pageSize: PAGE_SIZE, filters: {} });
  const [editing, setEditing] = useState<string | null>(null);
  const read = useUnresolvedOwners(isAdmin, unresolvedQuery(state));
  // Every suggestion left, before the search and the filters: the card's count, "n of N" in the table, and no card at 0.
  const everything = useUnresolvedOwners(isAdmin, { offset: 0, limit: 1 });
  const rows = read.data?.items ?? [];
  const assetIds = rows.filter((r) => r.subject_kind === "asset").map((r) => r.subject_id);
  const owners = useEffectiveOwners(isAdmin ? assetIds : []);
  const facets = read.data?.facets;

  const filters = useMemo<DataTableFilter<UnresolvedOwner>[]>(
    () => [
      {
        key: "source",
        label: "Source",
        options: Object.keys(facets?.source ?? {}).map((value) => ({ value, label: suggestionSourceLabel(t_i18n, value) })),
      },
      {
        key: "kind",
        label: "Kind",
        options: [
          { value: "asset", label: t_i18n("Asset") },
          { value: "asset_group", label: t_i18n("Asset group") },
        ],
      },
    ],
    [facets, t_i18n],
  );

  // Server mode: the API sorts, so a sortable column only needs a sortValue to offer its header.
  const sortable = { sortValue: () => null, firstSort: "asc" as const };
  const columns = useMemo<DataTableColumn<UnresolvedOwner>[]>(
    () => [
      {
        key: "text",
        header: "Suggested owner",
        className: "max-w-0",
        cell: (row) => <TruncatedText text={row.text} className="font-medium" />,
        csv: (row) => row.text,
        ...sortable,
      },
      {
        key: "subject",
        header: "Asset or group",
        width: COLUMN_WIDTHS.subject,
        className: "max-w-0",
        cell: (row) => (
          <span id={`unresolved-owner-${rowKey(row)}`} className="block min-w-0">
            <TruncatedText text={row.subject_name} />
          </span>
        ),
        csv: (row) => row.subject_name,
        ...sortable,
      },
      {
        key: "kind",
        header: "Kind",
        width: COLUMN_WIDTHS.kind,
        hideable: true,
        hideBelow: "4xl",
        className: "max-w-0 truncate text-default-secondary",
        cell: (row) => (row.subject_kind === "asset_group" ? t_i18n("Asset group") : t_i18n("Asset")),
        csv: (row) => row.subject_kind,
        ...sortable,
      },
      {
        key: "source",
        header: "Source",
        width: COLUMN_WIDTHS.source,
        hideable: true,
        hideBelow: "3xl",
        className: "max-w-0 truncate text-default-secondary",
        cell: (row) => suggestionSourceLabel(t_i18n, row.suggested_by),
        csv: (row) => row.suggested_by,
        ...sortable,
      },
    ],
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [t_i18n],
  );

  const totalAll = everything.data?.total;
  if (!isAdmin || !totalAll) return null;
  return (
    <SettingsCard
      data-testid="ctem-inventory.unresolved-owners"
      title={t_i18n("Suggested owners to map")}
      meta={formatCount(locale, totalAll)}
      description={t_i18n("Owners a source suggested that match no account email and no team name. Set the owner of each asset or asset group by hand; the suggestion leaves the list.")}
    >
      <DataTable
        rows={rows}
        columns={columns}
        rowKey={rowKey}
        rowHref={unresolvedSubjectPath}
        server={{ total: read.data?.total ?? 0 }}
        totalAll={totalAll}
        onStateChange={(next) => {
          setState(next);
          setEditing(null);
        }}
        defaultSort={DEFAULT_SORT}
        defaultPageSize={PAGE_SIZE}
        storageKey="ctem-unresolved-owners"
        searchPlaceholder={t_i18n("Search by owner, asset or group...")}
        filters={filters}
        layout="fixed"
        isLoading={read.isLoading}
        isError={read.isError}
        onRetry={() => void read.refetch()}
        rowActionsWidth={COLUMN_WIDTHS.actions}
        rowActions={(row) =>
          editing === rowKey(row) ? null : (
            <Button
              variant="secondary"
              size="sm"
              onClick={() => setEditing(rowKey(row))}
              aria-describedby={`unresolved-owner-${rowKey(row)}`}
              disabled={row.subject_kind === "asset" && owners.isLoading}
            >
              {t_i18n("Set owner")}
            </Button>
          )
        }
        expandedRow={(row) =>
          editing === rowKey(row) ? <RowPicker row={row} effective={owners.data?.items[row.subject_id]} onDone={() => setEditing(null)} /> : null
        }
        toggleInCell
        emptyLabel={t_i18n("No suggested owner to map.")}
        noResultsLabel={t_i18n("No suggested owner matches these filters.")}
        rowTestId="ctem-inventory.unresolved-owners.row"
      />
    </SettingsCard>
  );
}
