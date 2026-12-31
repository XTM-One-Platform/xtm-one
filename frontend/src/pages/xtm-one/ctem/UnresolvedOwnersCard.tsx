// SPDX-License-Identifier: Apache-2.0

/**
 * Suggested owners to map (#5152, #5393): the owner texts a sync suggested that no account (email) or team (name)
 * matched, listed for administrators on the inventory Configuration page. The shared data table in server mode, its state in
 * the URL under `uo_`: the API searches the text and the asset or group name, filters by source and by kind, sorts and
 * pages, and lists only the suggestions whose asset or asset group still exists. The whole row opens the asset or the
 * group; Set owner opens the team and people picker under the row. Rows are selected across pages ("select all N")
 * for a bulk Set owner or Dismiss (UX r1 B1, B2 on #5397). A dismissed suggestion leaves the list until its source
 * suggests another text; "Show dismissed (N)" lists them with Restore. Nothing to map and nothing dismissed draws no
 * card; the toolbar counts the suggestions left.
 */
import { useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DataTable, TOOLBAR_CONTROL_HEIGHT, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SettingsCard } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  useAssetGroupOwner,
  useBulkUnresolvedOwners,
  useEffectiveOwners,
  useUnresolvedOwners,
  type EffectiveOwner,
  type UnresolvedBulkRequest,
  type UnresolvedOwner,
  type UnresolvedOwnersQuery,
} from "@/hooks/api/useAssetOwnersApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { readTableState, storedPageSize, type DataTableSort, type DataTableState } from "@/lib/data-table-state";
import { cn } from "@/lib/utils";
import { OwnerPicker, OwnerSelect, assetPickerOwners, ownerChoice } from "./AssetOwner";
import { BULK_ACTION } from "./InventoryProfileTabs";
import { INVENTORY_PATH, assetGroupPath, sourceLabel } from "./inventory";

const PAGE_SIZE = 25;
const DEFAULT_SORT: DataTableSort = { key: "text", direction: "asc" };
const SORT_KEYS: readonly NonNullable<UnresolvedOwnersQuery["sort"]>[] = ["text", "subject", "source", "kind"];
const KINDS = ["asset", "asset_group"] as const;
/** The source of the one-time conversion of the former text owners (#5150), as the backend stores it. */
const TEXT_OWNER_SOURCE = "text owner";
/** The table's keys in the URL, apart from the Sources table of the same page (UX r1 B3 on #5397). */
const OWNERS_URL_KEY = "uo_";
const OWNERS_STORAGE_KEY = "ctem-unresolved-owners";

/** Column widths in px under the fixed layout: the suggested owner takes what is left. */
const COLUMN_WIDTHS = { subject: 240, kind: 120, source: 144, actions: 200 } as const;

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
export function unresolvedQuery(
  state: Pick<DataTableState, "search" | "sort" | "page" | "pageSize" | "filters">,
  dismissed = false,
): UnresolvedOwnersQuery {
  const key = state.sort?.key ?? DEFAULT_SORT.key;
  return {
    offset: state.page * state.pageSize,
    limit: state.pageSize,
    q: state.search,
    sort: (SORT_KEYS as readonly string[]).includes(key) ? (key as UnresolvedOwnersQuery["sort"]) : "text",
    direction: state.sort?.direction ?? DEFAULT_SORT.direction,
    sources: state.filters.source ?? [],
    kinds: (state.filters.kind ?? []).filter((kind) => (KINDS as readonly string[]).includes(kind)),
    ...(dismissed ? { dismissed: true } : {}),
  };
}

const rowKey = (row: UnresolvedOwner) => `${row.subject_kind}:${row.subject_key}`;

/**
 * The rows a bulk action covers (pure): every match of the search and filters when "select all N" was taken, else the
 * selected keys.
 */
export function bulkScope(
  query: Pick<UnresolvedOwnersQuery, "q" | "sources" | "kinds">,
  selected: readonly string[],
  allMatching: boolean,
): Pick<UnresolvedBulkRequest, "subjects" | "q" | "source" | "kind"> {
  if (allMatching) return { q: query.q ?? "", source: query.sources ?? [], kind: query.kinds ?? [] };
  return {
    subjects: selected.map((key) => {
      const [kind, ...rest] = key.split(":");
      return { subject_kind: kind as UnresolvedOwner["subject_kind"], subject_key: rest.join(":") };
    }),
  };
}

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

/** The dialog of a bulk action: the owner to set on every row, or the optional reason of a dismissal. */
type Pending = { action: "set_owner" | "dismiss"; count: number; scope: ReturnType<typeof bulkScope> } | null;

export function UnresolvedOwnersCard() {
  const { t_i18n } = useFormatter();
  const { isAdmin } = useAuth();
  const { toast } = useToast();
  const [searchParams] = useSearchParams();
  const state = readTableState(searchParams, OWNERS_URL_KEY, { sort: DEFAULT_SORT, pageSize: storedPageSize(OWNERS_STORAGE_KEY, PAGE_SIZE) });
  const [showDismissed, setShowDismissed] = useState(false);
  const [editing, setEditing] = useState<string | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [allMatching, setAllMatching] = useState(false);
  const [pending, setPending] = useState<Pending>(null);
  const [ownerValue, setOwnerValue] = useState("");
  const [reason, setReason] = useState("");
  const query = unresolvedQuery(state, showDismissed);
  const read = useUnresolvedOwners(isAdmin, query);
  // Every open suggestion, before the search and the filters: "n of N" in the table, and no card at 0 with none dismissed.
  const everything = useUnresolvedOwners(isAdmin, { offset: 0, limit: 1 });
  const bulk = useBulkUnresolvedOwners();
  const rows = read.data?.items ?? [];
  const assetIds = showDismissed ? [] : rows.filter((r) => r.subject_kind === "asset").map((r) => r.subject_id);
  const owners = useEffectiveOwners(isAdmin ? assetIds : []);
  const facets = read.data?.facets;
  const total = read.data?.total ?? 0;
  const dismissedTotal = everything.data?.dismissed_total ?? 0;

  const clearSelection = () => {
    setSelected([]);
    setAllMatching(false);
  };

  const run = (body: UnresolvedBulkRequest, done: (written: number) => string) => {
    bulk.mutate(body, {
      onSuccess: (out) => {
        clearSelection();
        setPending(null);
        setEditing(null);
        toast({ title: done(out.written), variant: "success" });
      },
      onError: (e) => toast({ title: t_i18n("Nothing was changed"), description: e.message, variant: "error" }),
    });
  };
  const dismissedLine = (count: number) => t_i18n("{count, plural, one {# suggestion dismissed} other {# suggestions dismissed}}", { count });
  const restoredLine = (count: number) => t_i18n("{count, plural, one {# suggestion restored} other {# suggestions restored}}", { count });
  const ownersLine = (count: number) => t_i18n("{count, plural, one {CTEM owner set on # asset or group} other {CTEM owner set on # assets or groups}}", { count });

  const scope = bulkScope(query, selected, allMatching);
  const selectedCount = allMatching ? total : selected.length;
  const pageKeys = rows.map(rowKey);
  const canSelectAllMatching = !allMatching && total > rows.length && pageKeys.length > 0 && pageKeys.every((k) => selected.includes(k));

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
        header: "Suggested CTEM owner",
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

  const totalAll = everything.data?.total ?? 0;
  if (!isAdmin || (!totalAll && !dismissedTotal)) return null;

  const selectionActions = (
    <span className="flex flex-wrap items-center gap-2" data-testid="ctem-inventory.unresolved-owners.bulk">
      {canSelectAllMatching && (
        <Button variant="link" size="sm" className={cn(TOOLBAR_CONTROL_HEIGHT, "px-1 content-compact")} onClick={() => setAllMatching(true)}>
          {t_i18n("select all {count}", { count: total })}
        </Button>
      )}
      {showDismissed ? (
        <Button size="sm" variant="secondary" className={BULK_ACTION} disabled={bulk.isPending} onClick={() => run({ action: "restore", ...scope }, restoredLine)}>
          {t_i18n("Restore")}
        </Button>
      ) : (
        <>
          <Button
            size="sm"
            variant="secondary"
            className={BULK_ACTION}
            disabled={bulk.isPending}
            onClick={() => {
              setOwnerValue("");
              setPending({ action: "set_owner", count: selectedCount, scope });
            }}
            data-testid="ctem-inventory.unresolved-owners.bulk-set-owner"
          >
            {t_i18n("Set CTEM owner")}
          </Button>
          <Button
            size="sm"
            variant="secondary"
            className={BULK_ACTION}
            disabled={bulk.isPending}
            onClick={() => {
              setReason("");
              setPending({ action: "dismiss", count: selectedCount, scope });
            }}
            data-testid="ctem-inventory.unresolved-owners.bulk-dismiss"
          >
            {t_i18n("Dismiss suggestion")}
          </Button>
        </>
      )}
    </span>
  );

  // "Dismiss all" / "Restore all" act on every match of the search and filters; the view switch counts the dismissed.
  const everyMatch = bulkScope(query, [], true);
  const toolbar = (
    <span className="flex items-center gap-2">
      <Button
        variant="ghost"
        size="sm"
        className={TOOLBAR_CONTROL_HEIGHT}
        disabled={!showDismissed && dismissedTotal === 0}
        onClick={() => {
          setShowDismissed((v) => !v);
          clearSelection();
          setEditing(null);
        }}
        data-testid="ctem-inventory.unresolved-owners.show-dismissed"
      >
        {showDismissed ? t_i18n("Hide dismissed") : t_i18n("Show dismissed ({count})", { count: dismissedTotal })}
      </Button>
      {selectedCount === 0 && total > 0 && (
        <Button
          variant="outline"
          size="sm"
          className={TOOLBAR_CONTROL_HEIGHT}
          disabled={bulk.isPending}
          onClick={() => {
            if (showDismissed) run({ action: "restore", ...everyMatch }, restoredLine);
            else {
              setReason("");
              setPending({ action: "dismiss", count: total, scope: everyMatch });
            }
          }}
          data-testid="ctem-inventory.unresolved-owners.all"
        >
          {showDismissed ? t_i18n("Restore all") : t_i18n("Dismiss all")}
        </Button>
      )}
    </span>
  );

  const pickedOwner = ownerChoice(ownerValue);
  return (
    <SettingsCard
      data-testid="ctem-inventory.unresolved-owners"
      title={t_i18n("Suggested CTEM owners to map")}
      description={t_i18n("CTEM owners a source suggested that match no account email and no team name. Pick the team or person each one stands for: it becomes the CTEM owner of its assets and asset groups, and the suggestion leaves the list.")}
    >
      <DataTable
        rows={rows}
        columns={columns}
        rowKey={rowKey}
        rowHref={unresolvedSubjectPath}
        server={{ total }}
        totalAll={showDismissed ? dismissedTotal : totalAll}
        urlKey={OWNERS_URL_KEY}
        storageKey={OWNERS_STORAGE_KEY}
        onStateChange={() => {
          setEditing(null);
          clearSelection();
        }}
        defaultSort={DEFAULT_SORT}
        defaultPageSize={PAGE_SIZE}
        searchPlaceholder={t_i18n("Search by CTEM owner, asset or group...")}
        filters={filters}
        toolbar={toolbar}
        selection={{
          selected: allMatching ? pageKeys : selected,
          onChange: (keys) => {
            setAllMatching(false);
            setSelected(keys);
          },
          count: allMatching ? total : undefined,
          actions: selectionActions,
        }}
        layout="fixed"
        isLoading={read.isLoading}
        isError={read.isError}
        onRetry={() => void read.refetch()}
        rowActionsWidth={COLUMN_WIDTHS.actions}
        rowActions={(row) =>
          showDismissed ? (
            <Button
              variant="secondary"
              size="sm"
              disabled={bulk.isPending}
              aria-describedby={`unresolved-owner-${rowKey(row)}`}
              onClick={() => run({ action: "restore", ...bulkScope(query, [rowKey(row)], false) }, restoredLine)}
            >
              {t_i18n("Restore")}
            </Button>
          ) : editing === rowKey(row) ? null : (
            <span className="flex items-center gap-2">
              <Button
                variant="secondary"
                size="sm"
                onClick={() => setEditing(rowKey(row))}
                aria-describedby={`unresolved-owner-${rowKey(row)}`}
                disabled={row.subject_kind === "asset" && owners.isLoading}
              >
                {t_i18n("Set CTEM owner")}
              </Button>
              <Button
                variant="ghost"
                size="sm"
                disabled={bulk.isPending}
                aria-describedby={`unresolved-owner-${rowKey(row)}`}
                onClick={() => run({ action: "dismiss", ...bulkScope(query, [rowKey(row)], false) }, dismissedLine)}
                data-testid="ctem-inventory.unresolved-owners.dismiss"
              >
                {t_i18n("Dismiss suggestion")}
              </Button>
            </span>
          )
        }
        expandedRow={(row) =>
          !showDismissed && editing === rowKey(row) ? (
            <RowPicker row={row} effective={owners.data?.items[row.subject_id]} onDone={() => setEditing(null)} />
          ) : null
        }
        toggleInCell
        emptyLabel={showDismissed ? t_i18n("No dismissed CTEM owner suggestion.") : t_i18n("No suggested CTEM owner to map.")}
        noResultsLabel={t_i18n("No suggested CTEM owner matches these filters.")}
        rowTestId="ctem-inventory.unresolved-owners.row"
      />
      <ConfirmDialog
        variant="default"
        open={pending !== null}
        onOpenChange={(open) => {
          if (!open) setPending(null);
        }}
        title={
          pending?.action === "set_owner"
            ? t_i18n("{count, plural, one {Set the CTEM owner of # asset or group} other {Set the CTEM owner of # assets or groups}}", { count: pending.count })
            : t_i18n("{count, plural, one {Dismiss # CTEM owner suggestion} other {Dismiss # CTEM owner suggestions}}", { count: pending?.count ?? 0 })
        }
        description={
          pending?.action === "set_owner"
            ? t_i18n("The team or person picked owns each of them; the suggestions leave the list.")
            : t_i18n("A dismissed suggestion leaves the list until its source suggests another CTEM owner. Show dismissed lists them with Restore.")
        }
        confirmLabel={pending?.action === "set_owner" ? t_i18n("Set CTEM owner") : t_i18n("Dismiss suggestion")}
        confirmDisabled={bulk.isPending || (pending?.action === "set_owner" && pickedOwner === null)}
        onConfirm={() => {
          if (!pending) return;
          if (pending.action === "set_owner") {
            if (pickedOwner === null) return;
            run({ action: "set_owner", ...pending.scope, ...pickedOwner }, ownersLine);
          } else {
            run({ action: "dismiss", ...pending.scope, reason: reason.trim() }, dismissedLine);
          }
        }}
      >
        {pending?.action === "set_owner" ? (
          <div className="space-y-1.5">
            <span id="unresolved-owners-bulk-owner" className="content-label">
              {t_i18n("CTEM owner")}
            </span>
            <OwnerSelect labelledBy="unresolved-owners-bulk-owner" current={null} value={ownerValue} onValueChange={setOwnerValue} pinned={[]} />
          </div>
        ) : (
          <div className="space-y-1.5">
            <Label htmlFor="unresolved-owners-dismiss-reason">{t_i18n("Reason (optional)")}</Label>
            <Input
              id="unresolved-owners-dismiss-reason"
              aria-label={t_i18n("Reason (optional)")}
              value={reason}
              maxLength={200}
              onChange={(e) => setReason(e.target.value)}
              data-testid="ctem-inventory.unresolved-owners.reason"
            />
          </div>
        )}
      </ConfirmDialog>
    </SettingsCard>
  );
}
