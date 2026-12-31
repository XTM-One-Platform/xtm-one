// SPDX-License-Identifier: Apache-2.0

/**
 * Sources and syncs (#1276, replaces the Sources panel of #1232 and the Syncs card of #11913):
 * ONE table of who feeds the organization profile, used as is in Settings > Organization and
 * on the CTEM Inventory (scope "profile" / "inventory" / "" for every section).
 *
 * One row per sync (a platform reading or writing a section Once or on a schedule; #5308: an import is a sync with
 * the schedule Once, editable to a repeating one) and one row per source with no sync (an agent or a partner writing
 * through the API, a CSV import, the API; rows entered by hand are no source and draw no row, #5261): no Kind column,
 * the sections it feeds with their row counts, the direction, the filters, the schedule, the last run (counts or its
 * error), the exact next run (or why there is none) and the state. Row actions: Run now, Edit, Pause or Resume, View
 * history, Delete with the choice of what becomes of the rows it wrote (keep them owned by the source, or purge them,
 * with the dry-run counts); a source with no sync offers the same Delete, which purges its rows (hand rows are never
 * purged, the backend's rule, #1940). No row is ever handed over to people (#5308).
 */
import { useState } from "react";
import { Alert, Chip, Icon, Radio, RadioGroup, Spinner } from "@filigran/design-system";
import { useNavigate } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { InfoTip } from "@/components/ui/info-tip";
import { OverflowMenu, type OverflowMenuItem } from "@/components/ui/overflow-menu";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { SettingsCard } from "@/components/ui/settings-form";
import { SlideOver } from "@/components/ui/slide-over";
import { useToast } from "@/components/ui/toast";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  hasRunWarning,
  isSyncBusy,
  useApplyOrganizationSourceRows,
  useDeleteOrganizationSync,
  useOrganizationRowsPreview,
  useOrganizationImportJobs,
  useOrganizationSources,
  useOrganizationSyncHistory,
  useOrganizationSyncs,
  useRetryOrganizationImport,
  useRunOrganizationSync,
  useRunOrganizationSyncs,
  useUpdateOrganizationSync,
  type OrganizationSource,
  type ImportSectionKey,
  type OrganizationImportJob,
  type OrganizationSync,
  type OrganizationSyncScope,
  type RowsPlan,
  type SyncRowsMode,
} from "@/hooks/api/useOrganizationContextApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { filtersSummary } from "@/lib/organization-import-filters";
import { IMPORT_SOURCE_NAMES, IMPORT_SOURCE_PROVIDER } from "@/lib/organization-profile";
import { SOURCE_KIND_LABELS, sourceKind } from "@/lib/organization-provenance";
import { SOURCED_SECTION_LABELS, sourceSectionHref, type ChipSource, type SourcedSection } from "@/lib/organization-sources";
import { useScheduleLabel } from "@/lib/organization-sync-schedule";
import { exactCount, formatCount } from "@/lib/number-format";
import { formatTimeAgo } from "@/lib/relative-time";
import { capTipText } from "@/lib/tip-text";
import { isRunAsModule } from "@/components/module-run-as/ModuleRunAsField";
import { InventoryImportJobLine, useImportJobSummary } from "./InventoryImportJobLine";
import { InventorySharedNotice } from "./InventorySharedNotice";
import { bodyOf, DIRECTION_LABELS, directionOf, stateOf, SYNC_SECTION_LABELS, SyncEditDialog, type SyncState } from "./InventorySyncEditDialog";
import { displayTimeZone } from "@/lib/display-time-zone";

/**
 * How a source no sync feeds writes its rows, read off its key (#5308: there is no kind of source any more, an import
 * is a sync with the schedule Once). Rows entered by hand are no source of this table (#5261).
 */
type Writer = "platform" | "agent" | "csv" | "api";
const writerOf = (source: Pick<OrganizationSource, "key" | "written_by_agent">): Writer => {
  if (source.written_by_agent) return "agent";
  const kind = sourceKind(source.key);
  return kind === "manual" ? "platform" : kind;
};

/** The state of a row: a sync's own state, running or queued (#5131), or "source" for a source with no sync. */
type RowState = SyncState | "running" | "queued" | "failed" | "warning" | "source";

/**
 * What a source with no sync waits for, in its own words (UX r1 B4). #5395: a platform's rows always have a sync (a
 * deleted sync that keeps its rows stays listed as Once), so a platform source with no sync has no row and none waits.
 * @i18n-keys
 */
const SOURCE_SCHEDULE_LABELS = {
  platform: "No sync scheduled",
  agent: "Writes when the agent sends rows",
  csv: "Writes at each CSV import",
  api: "Writes at each API call",
} as const satisfies Record<Writer, string>;

/** The rows a plan touches, per section, as ICU plurals (UX r1 B6). @i18n-keys */
const SECTION_COUNT_LABELS = {
  primary_assets: "{count, plural, one {# primary asset} other {# primary assets}}",
  software: "{count, plural, one {# software entry} other {# software entries}}",
  assets_exposure: "{count, plural, one {# asset} other {# assets}}",
  asset_groups: "{count, plural, one {# asset group} other {# asset groups}}",
} as const satisfies Record<SourcedSection, string>;

/** The kind of a history entry in words, never the API's raw value (UX r1 B7). @i18n-keys */
const HISTORY_KIND_LABELS = {
  schedule: "Scheduled run",
  run_now: "Run now",
  run: "Run",
  create: "Created",
  update: "Edited",
  delete: "Deleted",
  configure: "Settings changed",
  other: "Change",
} as const;

/** The kind of a history entry: how a run started, else what was saved. */
function historyKindOf(entry: { action: string; trigger: string }): keyof typeof HISTORY_KIND_LABELS {
  const trigger = entry.trigger.toLowerCase();
  if (trigger.startsWith("schedule")) return "schedule";
  if (trigger.startsWith("run now")) return "run_now";
  if (entry.action === "trigger") return "run";
  return entry.action in HISTORY_KIND_LABELS ? (entry.action as keyof typeof HISTORY_KIND_LABELS) : "other";
}

/** @i18n-keys */
const ROW_STATE_LABELS = {
  running: "Running",
  queued: "Queued",
  enabled: "Enabled",
  paused: "Paused",
  disabled: "Disabled",
  failed: "Failed",
  warning: "Warning",
  source: "No schedule",
} as const satisfies Record<RowState, string>;

/** The profile field a sync section fills (the API's rows are keyed by field). */
const SECTION_FIELD: Partial<Record<OrganizationSync["section"], SourcedSection>> = {
  assets: "assets_exposure",
  asset_groups: "asset_groups",
  software: "software",
  primary_assets: "primary_assets",
};

const isSourcedField = (field: string): field is SourcedSection => field in SOURCED_SECTION_LABELS;

/** One line of the table: a sync (with the source it reads), or a source no sync feeds. */
type Row = { id: string; sync: OrganizationSync; source: OrganizationSource | undefined } | { id: string; sync: null; source: OrganizationSource };

/** The import sections the CTEM Inventory lists (the backend's SECTION_SCOPES["inventory"]); every other is the profile's. */
const INVENTORY_SECTIONS: readonly ImportSectionKey[] = ["assets", "asset_groups", "software", "primary_assets"];

/** Whether an import of *section* belongs to the table of *scope* ("" lists every section). */
const sectionInScope = (section: ImportSectionKey, scope: OrganizationSyncScope): boolean =>
  scope === "" || (scope === "inventory") === INVENTORY_SECTIONS.includes(section);

/**
 * The background import a row shows (#5216; UX r1 B5 on #5221): one queued or running, or one that ended after the
 * sync's last run, so the Last run and State columns tell the same state as the run the person started.
 */
const currentImport = (row: Row, job: OrganizationImportJob | undefined): OrganizationImportJob | undefined => {
  if (!job) return undefined;
  if (job.state === "queued" || job.state === "running" || !row.sync?.last_run_at) return job;
  const ended = job.ended_at ? Date.parse(job.ended_at) : Number.NaN;
  return ended > Date.parse(row.sync.last_run_at) ? job : undefined;
};

const rowStateOf = (row: Row, job?: OrganizationImportJob): RowState => {
  const current = currentImport(row, job);
  if (current?.state === "running") return "running";
  if (current?.state === "queued") return "queued";
  if (current?.state === "failed" && (!row.sync || (row.sync.enabled && !row.sync.paused_reason))) return "failed";
  if (!row.sync) return "source";
  // #5131: a run in progress or waiting for the scheduler says so before the last run's outcome.
  if (row.sync.running_since != null) return "running";
  if (row.sync.queued) return "queued";
  if (row.sync.enabled && !row.sync.paused_reason && row.sync.last_result?.error) return "failed";
  // #2781: the sync landed but a post-step failed (the held-signal recheck): a warning, never a plain green.
  // #4206: a signal recheck cut by its per-run cap is a warning too, until a run drains the rest.
  if (row.sync.enabled && !row.sync.paused_reason && hasRunWarning(row.sync.last_result)) return "warning";
  return stateOf(row.sync);
};

/**
 * A source no sync feeds can have its rows deleted (#1940; #5308: deleted, never handed to people): the hand rows are
 * no row of it (#5261), and the backend's plan_rows still refuses them, the one authority.
 */
const canPurgeSource = (source: OrganizationSource) => source.total > 0;

interface Props {
  /**
   * The sections listed: "profile" (primary assets) in Settings, "inventory" (assets, asset groups,
   * software inventory) on the CTEM Inventory, "" every section. A Sync all schedule saved before #1548 shows in each.
   */
  scope?: OrganizationSyncScope;
  /** Opens the step-by-step import (platform, section, filters with a live preview, schedule, review). */
  onAddSource?: () => void;
  /** The link of a section chip, the source's key and display label given; `null` renders the chip as plain text. */
  sectionHref?: (field: SourcedSection, source: ChipSource) => string | null;
  /** Actions are off while the host saves (the Prioritization policy card being saved). */
  disabled?: boolean;
  /** Why the actions are off, said in a tooltip on Add a source. */
  disabledReason?: string;
  /**
   * "card": its own Settings card with the shared-context notice (CTEM > Inventory > Configuration). "section": a block inside
   * a host card, titled by the host (the OpenCTI PIR sources on the Prioritization policy card); the import and
   * sync dialogs carry the shared-context notice.
   */
  variant?: "card" | "section";
  /** The section variant's heading and its one line. */
  title?: string;
  description?: string;
}

export function InventorySourcesSyncs({
  scope = "",
  onAddSource,
  sectionHref = sourceSectionHref,
  disabled = false,
  disabledReason,
  variant = "card",
  title,
  description,
}: Props) {
  const { t_i18n, locale, intl } = useFormatter();
  const { toast } = useToast();
  const navigate = useNavigate();
  const scheduleLabel = useScheduleLabel();
  const syncsQuery = useOrganizationSyncs(scope);
  const sourcesQuery = useOrganizationSources(scope);
  const syncs = Array.isArray(syncsQuery.data) ? syncsQuery.data : [];
  const sources = Array.isArray(sourcesQuery.data) ? sourcesQuery.data : [];
  const { isAdmin } = useAuth();
  const update = useUpdateOrganizationSync();
  const run = useRunOrganizationSync();
  const runAll = useRunOrganizationSyncs();
  const [editing, setEditing] = useState<OrganizationSync | null>(null);
  const [deleting, setDeleting] = useState<Row | null>(null);
  const [history, setHistory] = useState<OrganizationSync | null>(null);
  // #5216: the platform imports run in the background; each shows on the row of its source.
  const importJobsQuery = useOrganizationImportJobs();
  const importJobs = Array.isArray(importJobsQuery.data) ? importJobsQuery.data : [];
  const retryImport = useRetryOrganizationImport();

  const sourceOf = (key: string) => sources.find((source) => source.key === key);
  /** Whether *job* is the import of a row's platform: of its section for a sync row, of any section for a source row. */
  const importMatches = (row: Row, job: OrganizationImportJob): boolean => {
    if (row.sync?.section === "all") return false;
    const key = row.sync?.source ?? (row.source && writerOf(row.source) === "platform" ? row.source.key : "");
    return !!key && job.source === key && (!row.sync || job.section === row.sync.section);
  };
  /** The newest import of a row's platform (the API lists them newest first). */
  const importOf = (row: Row): OrganizationImportJob | undefined => importJobs.find((job) => importMatches(row, job));
  /** The state of a row with its background import (UX r1 B5 on #5221). */
  const stateOfRow = (row: Row): RowState => rowStateOf(row, importOf(row));
  const importSummary = useImportJobSummary();
  const retry = (job: OrganizationImportJob) =>
    retryImport.mutate(
      { section: job.section, source: job.source },
      {
        onSuccess: () => toast({ title: t_i18n("Import started"), variant: "info", tag: `org-import-${job.section}-${job.source}` }),
        onError: reportFailure(t_i18n("The import was not started.")),
      },
    );
  const listedRows: Row[] = [
    ...syncs.map((sync): Row => ({ id: `sync:${sync.id}`, sync, source: sync.source ? sourceOf(sync.source) : undefined })),
    ...sources.filter((source) => !syncs.some((sync) => sync.source === source.key && sync.section !== "all")).map((source): Row => ({ id: `source:${source.key}`, sync: null, source })),
  ];
  // UX r1 B1 on #5221: a platform whose import of the last day wrote no row yet (a first import, running or failed)
  // still gets its row, so the run the person started is never invisible. One row per platform, sections of this scope.
  const importOnlySources = [
    ...new Set(
      importJobs
        .filter((job) => sectionInScope(job.section, scope) && !listedRows.some((row) => importMatches(row, job)))
        .map((job) => job.source),
    ),
  ];
  const rows: Row[] = [
    ...listedRows,
    ...importOnlySources.map((key): Row => ({
      id: `source:${key}`,
      sync: null,
      source: { key, display_name: IMPORT_SOURCE_NAMES[key] ?? key, rows: {}, total: 0, written_by_agent: "", sync_ids: [] },
    })),
  ];

  const reportFailure = (title: string) => (error: unknown) =>
    toast({ title, description: error instanceof Error ? error.message : undefined, variant: "error" });

  const exactTime = (iso: string) => new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeStyle: "short", timeZone: displayTimeZone() }).format(new Date(iso));

  const nameOf = (row: Row): string => {
    if (row.sync?.section === "all") return t_i18n("Every section sync");
    if (row.sync) return row.source?.display_name ?? IMPORT_SOURCE_NAMES[row.sync.source] ?? row.sync.source;
    const writer = writerOf(row.source);
    if (writer === "api") return t_i18n(SOURCE_KIND_LABELS.api);
    if (writer === "csv") return t_i18n(SOURCE_KIND_LABELS.csv);
    // An agent or a partner row is named by the source it writes for (Microsoft Intune), its
    // agent on the subline; the agent names the row only when the source has no name of its own.
    const named = row.source.display_name && row.source.display_name !== row.source.key;
    return named ? row.source.display_name : row.source.written_by_agent || row.source.display_name;
  };

  /** How a row writes: a sync reads a platform; a source no sync feeds is named by its key (no Kind column, #5308). */
  const writerOfRow = (row: Row): Writer => (row.sync ? "platform" : writerOf(row.source));

  /** The schedule words of a source with no sync: a platform with rows kept those of a deleted sync (#1940). */
  const sourceScheduleText = (source: OrganizationSource): string => {
    const writer = writerOf(source);
    return t_i18n(SOURCE_SCHEDULE_LABELS[writer]);
  };

  /** The sections a row feeds, with their row counts (a sync: its own section). */
  const fieldsOf = (row: Row): { field: SourcedSection; count: number }[] => {
    const counts = row.source?.rows ?? {};
    if (row.sync) {
      const field = SECTION_FIELD[row.sync.section];
      return field ? [{ field, count: counts[field] ?? 0 }] : [];
    }
    return Object.entries(counts)
      .filter((entry): entry is [SourcedSection, number] => isSourcedField(entry[0]) && entry[1] > 0)
      .map(([field, count]) => ({ field, count }));
  };

  const filtersLine = (sync: OrganizationSync): string => {
    if (sync.section === "all") return t_i18n("In the order they were saved");
    return filtersSummary(t_i18n, locale, sync.filters) ?? t_i18n("No filter: every entity");
  };

  /** #2781, #4206: the warning of the last run in words, the failed post-step first. */
  const runWarning = (result: OrganizationSync["last_result"]): string => {
    if (result?.warning) return result.warning;
    if (!result?.recheck_truncated) return "";
    return typeof result.recheck_remaining === "number"
      ? t_i18n("{count, plural, one {# signal left for the next run} other {# signals left for the next run}}", { count: result.recheck_remaining })
      : t_i18n("Signals left for the next run");
  };

  /** The last run in one line, its counts compact; the tooltip writes them with `exactCount`. */
  const lastRunLine = (sync: OrganizationSync, figure: typeof formatCount = formatCount): string => {
    // #5131: the run in progress, with its start when known.
    if (sync.running_since) return t_i18n("Running since {time}", { time: new Intl.DateTimeFormat(locale, { timeStyle: "short", timeZone: displayTimeZone() }).format(new Date(sync.running_since)) });
    if (sync.running_since === "") return t_i18n("Running");
    if (!sync.last_run_at) return t_i18n("Never run");
    const when = formatTimeAgo(intl, sync.last_run_at);
    const result = sync.last_result ?? {};
    if (result.error) return t_i18n("{when}: failed", { when });
    const counts = { when, added: figure(locale, result.added ?? 0), updated: figure(locale, result.updated ?? 0), removed: figure(locale, result.removed ?? 0) };
    // #6723: the assets kept that the source stopped returning, said only when a run marks some, and first: the cell
    // holds two lines, which a longer language fills.
    if (result.missing)
      return t_i18n("{when}: {missing} no longer returned, {added} added, {updated} updated, {removed} removed", { ...counts, missing: figure(locale, result.missing) });
    return t_i18n("{when}: {added} added, {updated} updated, {removed} removed", counts);
  };

  const nextRunLine = (sync: OrganizationSync): string => {
    if (!sync.enabled) return t_i18n("Disabled: enable it to run again");
    if (sync.paused_reason) return t_i18n("Paused: {reason}", { reason: sync.paused_reason });
    // #7327: one read never says that an asset is gone. Short enough for the two lines of the cell in every language.
    if (sync.frequency === "once" && sync.section === "assets" && directionOf(sync) === "inbound" && !sync.next_run_at) return t_i18n("Repeat it to detect missing assets");
    return sync.next_run_at ? exactTime(sync.next_run_at) : t_i18n("Not scheduled");
  };

  /**
   * Run now (#5131): the sync is queued, its row turns Queued then Running and shows the outcome when the run ends; no
   * toast says what the row already shows. A refusal (a disabled sync) is said.
   */
  const runNow = (sync: OrganizationSync) => run.mutate(sync.id, { onError: reportFailure(t_i18n("The sync could not run")) });

  /**
   * Run all syncs (#1548; #5131): every enabled section sync of the card's scope not already running or queued is
   * queued; the scheduler runs them one after the other, so none fails on another writer. A saved Sync all row is left
   * out, its section syncs run here already.
   */
  const runnable = syncs.filter((sync) => sync.section !== "all" && sync.enabled && !sync.paused_reason);
  const busy = syncs.filter((sync) => sync.section !== "all" && isSyncBusy(sync));
  const runAllNow = () => {
    const ids = runnable.filter((sync) => !isSyncBusy(sync)).map((sync) => sync.id);
    if (ids.length === 0) return;
    runAll.mutate(ids, {
      onSuccess: ({ refused }) => {
        if (refused > 0) toast({ title: t_i18n("{count, plural, one {# sync could not be queued} other {# syncs could not be queued}}", { count: refused }), variant: "error" });
      },
      onError: reportFailure(t_i18n("The syncs could not run")),
    });
  };

  /** #5131: why a row's actions are off while its sync runs or waits for the scheduler. */
  const busyReason = (sync: OrganizationSync): string | undefined =>
    sync.running_since != null ? t_i18n("Sync running") : sync.queued ? t_i18n("Sync queued") : undefined;

  const setEnabled = (sync: OrganizationSync, enabled: boolean) =>
    update.mutate({ id: sync.id, body: bodyOf(sync, { enabled }) }, { onError: reportFailure(t_i18n("The sync could not be saved")) });

  /** UX r1 B2 on #5221: Retry of a failed background import, in the row's actions menu as Run now is. */
  const retryItemOf = (row: Row): OverflowMenuItem | null => {
    const job = currentImport(row, importOf(row));
    if (!isAdmin || job?.state !== "failed") return null;
    return { id: "retry-import", label: t_i18n("Retry the import"), icon: RetryIcon, onSelect: () => retry(job), disabled: disabled || retryImport.isPending };
  };

  const menuOf = (row: Row): OverflowMenuItem[] => {
    const retryItem = retryItemOf(row);
    const items = menuItemsOf(row);
    return retryItem ? [retryItem, ...items] : items;
  };

  const menuItemsOf = (row: Row): OverflowMenuItem[] => {
    const name = nameOf(row);
    if (row.sync) {
      const sync = row.sync;
      const history: OverflowMenuItem = { id: "history", label: t_i18n("View history"), icon: HistoryIcon, onSelect: () => setHistory(sync) };
      // #5131: a reader follows the syncs, read-only: the history alone.
      if (!isAdmin) return [history];
      const reason = busyReason(sync);
      const off = disabled || reason !== undefined;
      return [
        { id: "run", label: t_i18n("Run now"), icon: PlayIcon, onSelect: () => runNow(sync), disabled: off || run.isPending || runAll.isPending, disabledReason: reason },
        { id: "edit", label: t_i18n("Edit"), icon: PencilIcon, onSelect: () => setEditing(sync), disabled: off, disabledReason: reason },
        sync.enabled
          ? { id: "disable", label: t_i18n("Disable"), icon: PauseIcon, onSelect: () => setEnabled(sync, false), disabled: off || update.isPending, disabledReason: reason }
          : { id: "enable", label: t_i18n("Enable"), icon: PlayIcon, onSelect: () => setEnabled(sync, true), disabled: off || update.isPending, disabledReason: reason },
        history,
        { id: "delete", label: t_i18n("Delete {name}", { name }), icon: TrashIcon, onSelect: () => setDeleting(row), destructive: true, separatorBefore: true, disabled: off, disabledReason: reason },
      ];
    }
    // #5308: a source no sync feeds has one action, the same Delete as a sync (its rows purged, never handed over).
    if (!isAdmin || !canPurgeSource(row.source)) return [];
    return [{ id: "delete", label: t_i18n("Delete {name}", { name }), icon: TrashIcon, onSelect: () => setDeleting(row), destructive: true, disabled }];
  };

  const columns: DataTableColumn<Row>[] = [
    {
      key: "source",
      header: "Source",
      cell: (row) => {
        const kind = writerOfRow(row);
        const platform = row.sync?.source || (kind === "platform" ? row.source?.key : "");
        return (
          <span className="flex min-w-0 items-center gap-2">
            {platform ? <ProviderLogo provider={IMPORT_SOURCE_PROVIDER[platform] ?? platform} decorative className="h-4 w-4 shrink-0" /> : <Icon name={kind === "agent" ? "bot" : kind === "csv" ? "file-text" : "user"} size={16} aria-hidden className="shrink-0 text-default-secondary" />}
            <span className="min-w-0">
              <TruncatedText text={nameOf(row)} className="max-w-[11rem] font-medium" />
              {kind === "agent" && row.source?.written_by_agent && (
                // One line, ellipsized with the whole text in the tooltip: a wrapped subline made agent rows taller in es and ja.
                <TruncatedText text={t_i18n("Written by agent {name}", { name: row.source.written_by_agent })} className="max-w-[11rem] content-compact text-default-secondary" />
              )}
            </span>
          </span>
        );
      },
      sortValue: (row) => nameOf(row),
      firstSort: "asc",
      csv: (row) => row.sync?.source ?? row.source?.key ?? "",
    },
    {
      key: "sections",
      header: "Sections fed",
      interactive: true,
      cell: (row) => {
        if (row.sync?.section === "all") return <span className="text-default-secondary">{t_i18n("Every enabled section sync")}</span>;
        const fields = fieldsOf(row);
        if (fields.length === 0) return <span className="text-default-secondary">{row.sync ? t_i18n(SYNC_SECTION_LABELS[row.sync.section]) : t_i18n("No row yet")}</span>;
        const name = nameOf(row);
        // The profile tables filter on the label of their Source column (the platform name, else the kind), the
        // Inventory's Assets list on the source key (UX round 5 on #1254, B11).
        const kind = writerOfRow(row);
        const chipSource: ChipSource = {
          key: row.sync?.source ?? row.source?.key ?? "",
          label: kind === "platform" ? name : t_i18n(SOURCE_KIND_LABELS[kind]),
        };
        return (
          <span className="flex flex-wrap gap-1.5">
            {fields.map(({ field, count }) => {
              const label = t_i18n(SOURCED_SECTION_LABELS[field]);
              const href = sectionHref(field, chipSource);
              return (
                <Chip
                  key={field}
                  label={`${label} ${formatCount(locale, count)}`}
                  onClick={href ? () => navigate(href) : undefined}
                  // A link names its target; plain text reads as drawn, the row already names the source.
                  aria-label={href ? t_i18n("{section} from {source}: {count, plural, one {# row} other {# rows}}", { section: label, source: name, count }) : undefined}
                  data-testid="organization-sources.chip"
                />
              );
            })}
          </span>
        );
      },
      sortValue: (row) => row.source?.total ?? 0,
      csv: (row) => fieldsOf(row).map(({ field, count }) => `${field}:${count}`).join(" "),
    },
    {
      key: "direction",
      header: "Direction",
      hideable: true,
      hideBelow: "4xl",
      cell: (row) =>
        !row.sync || row.sync.section === "all" ? null : (
          <span className="flex items-center gap-1.5 whitespace-nowrap">
            <Icon name={directionOf(row.sync) === "outbound" ? "arrow-up-right" : "arrow-down-left"} size={16} aria-hidden className="shrink-0 text-default-secondary" />
            {t_i18n(DIRECTION_LABELS[directionOf(row.sync)])}
          </span>
        ),
      sortValue: (row) => (row.sync && row.sync.section !== "all" ? directionOf(row.sync) : ""),
      csv: (row) => (row.sync && row.sync.section !== "all" ? directionOf(row.sync) : ""),
    },
    {
      // #2650: who a module sync acts as in OpenCTI, OpenAEV or OpenCRQ; changed from Edit.
      key: "run_as",
      header: "Runs as",
      hideable: true,
      hideBelow: "6xl",
      cell: (row) =>
        row.sync && isRunAsModule(row.sync.source) ? (
          row.sync.run_as_name ? (
            <TruncatedText text={row.sync.run_as_name} className="max-w-[10rem]" />
          ) : (
            <span className="text-feedback-warning-primary light:text-feedback-warning-tertiary">{t_i18n("Not set")}</span>
          )
        ) : null,
      sortValue: (row) => row.sync?.run_as_name ?? "",
      csv: (row) => row.sync?.run_as_name ?? "",
    },
    {
      key: "filters",
      header: "Filters",
      hideable: true,
      // Behind Columns by default: at 1728 the fr, es and ja headers pushed Actions out of the
      // 1458 px card (UX lab retest of #1294). Still searched and exported.
      defaultHidden: true,
      cell: (row) => (row.sync ? <TruncatedText text={filtersLine(row.sync)} lines={2} className="w-max max-w-[14rem] content-compact text-default-secondary" /> : null),
      csv: (row) => (row.sync ? filtersLine(row.sync) : ""),
    },
    {
      key: "schedule",
      header: "Schedule",
      hideable: true,
      hideBelow: "6xl",
      cell: (row) =>
        row.sync ? (
          <TruncatedText text={scheduleLabel(row.sync)} lines={2} className="w-max max-w-[12rem]" />
        ) : (
          <span className="text-default-secondary">{sourceScheduleText(row.source)}</span>
        ),
      sortValue: (row) => row.sync?.frequency ?? "",
      csv: (row) => (row.sync ? scheduleLabel(row.sync) : sourceScheduleText(row.source)),
    },
    {
      key: "last_run",
      header: "Last run",
      hideable: true,
      hideBelow: "4xl",
      cell: (row) => {
        // #5216, UX r1 B2 and B5 on #5221: the background import of the row, live, in the column that carries the runs.
        const job = currentImport(row, importOf(row));
        if (job) return <InventoryImportJobLine job={job} />;
        if (!row.sync) return null;
        const sync = row.sync;
        // A running or queued sync says so in the neutral tone, never with the last run's error or warning (UX r1 B1 on
        // #5142): the line is about the run in progress, not the one before.
        const busy = sync.running_since != null || sync.queued === true;
        return busy ? (
          <span data-testid="organization-sources.last-busy">
            <TruncatedText text={lastRunLine(sync)} lines={2} className="w-max max-w-[12rem] text-default-secondary" />
          </span>
        ) : sync.last_result?.error ? (
          <Tip content={sync.last_result.error}>
            <span className="block w-max max-w-[12rem] line-clamp-2 text-feedback-error-primary" tabIndex={0} data-testid="organization-sources.last-error">
              {lastRunLine(sync)}
            </span>
          </Tip>
        ) : hasRunWarning(sync.last_result) ? (
          <Tip
            content={
              lastRunLine(sync, exactCount) === lastRunLine(sync) ? (
                runWarning(sync.last_result)
              ) : (
                <span className="flex flex-col gap-1">
                  <span>{capTipText(runWarning(sync.last_result))}</span>
                  <span>{lastRunLine(sync, exactCount)}</span>
                </span>
              )
            }
          >
            <span
              className="block w-max max-w-[12rem] line-clamp-2 text-feedback-warning-primary light:text-feedback-warning-tertiary"
              tabIndex={0}
              data-testid="organization-sources.last-warning"
            >
              {lastRunLine(sync)}
            </span>
          </Tip>
        ) : (
          <TruncatedText text={lastRunLine(sync)} full={lastRunLine(sync, exactCount)} lines={2} className="w-max max-w-[12rem] text-default-secondary" />
        );
      },
      sortValue: (row) => currentImport(row, importOf(row))?.ended_at ?? row.sync?.last_run_at ?? "",
      csv: (row) => {
        const job = currentImport(row, importOf(row));
        return job ? importSummary(job).text : (row.sync?.last_run_at ?? "");
      },
    },
    {
      key: "next_run",
      header: "Next run",
      hideable: true,
      // Clamped so the default columns fit an 810 px card; the whole reason is in the tooltip.
      cell: (row) => (row.sync ? <TruncatedText text={nextRunLine(row.sync)} lines={2} className="w-max max-w-[8rem] text-default-secondary" /> : null),
      sortValue: (row) => row.sync?.next_run_at ?? "",
      csv: (row) => row.sync?.next_run_at ?? "",
    },
    {
      key: "state",
      header: "State",
      cell: (row) => {
        const state = stateOfRow(row);
        const variant = state === "failed" ? "destructive" : state === "paused" || state === "warning" ? "warning" : "outline";
        // #5131: a running sync turns its icon; a queued one shows the clock it waits on.
        const icon = state === "running" ? "refresh-cw" : state === "queued" ? "clock" : null;
        return (
          <Badge variant={variant} className="gap-1 whitespace-nowrap" data-testid={icon ? `organization-sources.${state}` : undefined}>
            {icon && <Icon name={icon} size={16} aria-hidden className={state === "running" ? "motion-safe:animate-spin" : undefined} />}
            {t_i18n(ROW_STATE_LABELS[state])}
          </Badge>
        );
      },
      sortValue: (row) => stateOfRow(row),
      csv: (row) => stateOfRow(row),
    },
  ];

  const filters: DataTableFilter<Row>[] = [
    {
      key: "state",
      label: "State",
      values: (row) => [stateOfRow(row)],
      options: (Object.keys(ROW_STATE_LABELS) as RowState[]).map((state) => ({ value: state, label: t_i18n(ROW_STATE_LABELS[state]) })),
    },
  ];

  const rowActions = (row: Row) => {
    const items = menuOf(row);
    const name = nameOf(row);
    return (
      <span className="inline-flex items-center gap-1">
        {row.sync && isAdmin && (
          <Tip content={busyReason(row.sync) ?? t_i18n("Run now")}>
            <Button
              variant="ghost"
              size="icon"
              aria-label={t_i18n("Run {name} now", { name })}
              onClick={() => row.sync && runNow(row.sync)}
              disabled={disabled || run.isPending || runAll.isPending || isSyncBusy(row.sync)}
            >
              {run.isPending && run.variables === row.sync.id ? <Spinner size="sm" tone="inherit" label={t_i18n("Running...")} /> : <Icon name="play" size={16} aria-hidden />}
            </Button>
          </Tip>
        )}
        {items.length > 0 && <OverflowMenu items={items} label={t_i18n("Actions on {name}", { name })} className="h-8 w-8" />}
      </span>
    );
  };

  // The summary line: what feeds the page, when it next runs, what failed.
  const sectionSyncs = syncs.filter((sync) => sync.section !== "all");
  const failed = rows.filter((row) => stateOfRow(row) === "failed");
  const warned = rows.filter((row) => stateOfRow(row) === "warning");
  const running = rows.filter((row) => stateOfRow(row) === "running");
  const queued = rows.filter((row) => stateOfRow(row) === "queued");
  const nextRuns = syncs
    .filter((sync) => sync.enabled && !sync.paused_reason && sync.next_run_at)
    .map((sync) => sync.next_run_at as string)
    .sort();
  const summary = [
    // Distinct sources: a platform with several syncs counts once (UX r1 B3).
    t_i18n("{count, plural, one {# source} other {# sources}}", {
      count: new Set(rows.filter((row) => row.sync?.section !== "all").map((row) => (row.sync ? row.sync.source : row.source.key))).size,
    }),
    t_i18n("{count, plural, one {# sync} other {# syncs}}", { count: sectionSyncs.length }),
    // #5131: the syncs in progress and those waiting, before the next scheduled run.
    ...(running.length > 0 ? [t_i18n("{count, plural, one {# running} other {# running}}", { count: running.length })] : []),
    ...(queued.length > 0 ? [t_i18n("{count, plural, one {# queued} other {# queued}}", { count: queued.length })] : []),
    nextRuns.length > 0 ? t_i18n("next run {time}", { time: exactTime(nextRuns[0]) }) : t_i18n("no run scheduled"),
  ].join(", ");

  const addSource = onAddSource && (
    <Tip content={disabled && disabledReason ? disabledReason : ""} wrap="auto">
      <Button
        variant={variant === "section" ? "secondary" : undefined}
        className="gap-1.5"
        onClick={onAddSource}
        disabled={disabled}
        data-testid="organization-sources.add"
      >
        <Icon name="plus" size={16} aria-hidden /> {t_i18n("Add a sync")}
      </Button>
    </Tip>
  );

  const actions = (
    <span className="flex flex-wrap items-center gap-2">
      {isAdmin && runnable.length > 0 && (
        // #5131: off, its icon turning, while any sync of the card runs or waits: no second start.
        <Tip content={busy.length > 0 ? t_i18n("Syncs running") : ""} wrap="auto">
          <Button
            variant="secondary"
            className="gap-1.5"
            onClick={runAllNow}
            disabled={disabled || runAll.isPending || run.isPending || busy.length > 0}
            aria-busy={runAll.isPending || busy.length > 0 || undefined}
            data-testid="organization-sources.run-all"
          >
            <Icon name="refresh-cw" size={16} aria-hidden className={runAll.isPending || busy.length > 0 ? "motion-safe:animate-spin" : undefined} /> {t_i18n("Run all syncs")}
          </Button>
        </Tip>
      )}
      {(rows.length > 0 || variant === "section") && addSource}
    </span>
  );

  const summaryLine = rows.length > 0 && (
    <p className="mb-3 flex flex-wrap items-center gap-x-2 text-default-secondary" data-testid="organization-sources.summary">
      <span>{summary}</span>
      {failed.length > 0 && (
        <Button variant="link" className="h-auto p-0 text-feedback-error-primary" onClick={() => failed[0].sync && setHistory(failed[0].sync)}>
          {t_i18n("{count, plural, one {# failed} other {# failed}}", { count: failed.length })}
        </Button>
      )}
      {warned.length > 0 && (
        <Button
          variant="link"
          className="h-auto p-0 text-feedback-warning-primary light:text-feedback-warning-tertiary"
          onClick={() => warned[0].sync && setHistory(warned[0].sync)}
        >
          {t_i18n("{count, plural, one {# warning} other {# warnings}}", { count: warned.length })}
        </Button>
      )}
    </p>
  );
  const loaded = !syncsQuery.isLoading && !sourcesQuery.isLoading && !syncsQuery.isError && !sourcesQuery.isError;
  const table = (
    <DataTable
      rows={rows}
      columns={columns}
      layout="auto"
      rowKey={(row) => row.id}
      pinFirst={(row) => row.sync?.section === "all"}
      searchFields={(row) => [nameOf(row), row.sync ? filtersLine(row.sync) : ""]}
      searchPlaceholder={t_i18n("Search...")}
      filters={filters}
      exportName="organization-sources"
      urlKey={scope ? `osy_${scope}_` : "osy_"}
      storageKey={scope ? `organization-sources-${scope}` : "organization-sources"}
      isLoading={syncsQuery.isLoading || sourcesQuery.isLoading}
      isError={syncsQuery.isError || sourcesQuery.isError}
      onRetry={() => {
        void syncsQuery.refetch();
        void sourcesQuery.refetch();
      }}
      emptyLabel={t_i18n("No source feeds these sections yet")}
      rowTestId="organization-sources.row"
      rowActions={rowActions}
      rowActionsWidth={88}
    />
  );
  const dialogs = (
    <>
      <SyncEditDialog
        sync={editing}
        open={editing !== null}
        saving={update.isPending}
        onClose={() => setEditing(null)}
        onSave={(schedule, enabled, direction, filters, runAs) => {
          const done = { onSuccess: () => setEditing(null), onError: reportFailure(t_i18n("The sync could not be saved")) };
          if (editing)
            update.mutate({ id: editing.id, body: bodyOf(editing, { ...schedule, enabled, direction, ...(filters ? { filters } : {}), ...(runAs ? { run_as_user_id: runAs } : {}) }) }, done);
        }}
      />
      <DeleteRowsDialog row={deleting} name={deleting ? nameOf(deleting) : ""} onClose={() => setDeleting(null)} />
      <SyncHistoryPanel sync={history} name={history ? nameOf({ id: "", sync: history, source: sourceOf(history.source) }) : ""} onClose={() => setHistory(null)} />
    </>
  );

  // A block of its host card: a sub-heading with its actions, the summary and the table; a short line when empty.
  if (variant === "section") {
    return (
      <>
        <section className="space-y-2" data-testid="organization-sources" aria-label={title}>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="min-w-0 space-y-0.5">
              {title && <h4 className="content-base font-semibold text-default-primary">{title}</h4>}
              {description && <p className="content-compact text-default-secondary">{description}</p>}
            </div>
            {actions}
          </div>
          {loaded && rows.length === 0 ? (
            <p className="text-default-secondary" data-testid="organization-sources.empty">
              {t_i18n("No source feeds these sections yet")}
            </p>
          ) : (
            <>
              {summaryLine}
              {table}
            </>
          )}
        </section>
        {dialogs}
      </>
    );
  }

  return (
    <>
      <SettingsCard
        data-testid="organization-sources"
        title={t_i18n("Sources and syncs")}
        description={t_i18n(
          "Who feeds these sections: the platforms each sync reads or writes on a schedule, the agents and partners writing through the API and CSV imports. Rows entered by hand are not a source: the filters of each inventory tab show them.",
        )}
        action={actions}
      >
        <InventorySharedNotice className="mb-4" />
        {summaryLine}
        {loaded && rows.length === 0 ? (
          <div className="flex flex-col items-center gap-3 rounded-md border border-dashed border-elevation-subtle px-6 py-10 text-center" data-testid="organization-sources.empty">
            <Icon name="refresh-cw" size={24} aria-hidden className="text-default-secondary" />
            <p className="title-sm">{t_i18n("No source feeds these sections yet")}</p>
            <p className="max-w-prose text-default-secondary">
              {t_i18n("Add a source: pick a platform, the section it fills and its filters, preview the rows, then keep them in sync on a schedule.")}
            </p>
            {addSource}
          </div>
        ) : (
          table
        )}
      </SettingsCard>
      {dialogs}
    </>
  );
}

const PlayIcon = () => <Icon name="play" size={16} aria-hidden />;
const PencilIcon = () => <Icon name="pencil" size={16} aria-hidden />;
const PauseIcon = () => <Icon name="circle-stop" size={16} aria-hidden />;
const HistoryIcon = () => <Icon name="history" size={16} aria-hidden />;
const TrashIcon = () => <Icon name="trash-2" size={16} aria-hidden />;
const RetryIcon = () => <Icon name="rotate-ccw" size={16} aria-hidden />;

/** The rows a plan touches, per section, in one line: "1,186 assets, 2 asset groups". */
function usePlanLine() {
  const { t_i18n } = useFormatter();
  // Exact counts: a purge is confirmed on the number of rows it removes (#1276).
  return (plan: RowsPlan | undefined): string =>
    Object.entries(plan?.counts ?? {})
      .filter(([, count]) => count > 0)
      .map(([field, count]) =>
        isSourcedField(field)
          ? t_i18n(SECTION_COUNT_LABELS[field], { count })
          : t_i18n("{count, plural, one {# row} other {# rows}}", { count }),
      )
      .join(", ");
}

/**
 * Delete a sync, or clear a source with no sync, with the choice of what becomes of its rows:
 * keep them (a sync only), make them editable by hand, or purge them. The counts come from the
 * dry run of the API; rows another source also feeds are named and always kept.
 */
function DeleteRowsDialog({ row, name, onClose }: { row: Row | null; name: string; onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const planLine = usePlanLine();
  // #5395: a sync that runs Once is deleted with its rows (kept, its rows would have no sync); a repeating one keeps them
  // by stopping as Once, still listed and editable, or purges them. A source no sync feeds is deleted with its rows.
  // The title and the button name the sync whatever its schedule; only the choice of what becomes of the rows depends on it.
  const isSync = row?.sync != null;
  const offersKeep = isSync && row.sync?.frequency !== "once";
  const [mode, setMode] = useState<SyncRowsMode>("leave");
  const [loadedFor, setLoadedFor] = useState<string | null>(null);
  if ((row?.id ?? null) !== loadedFor) {
    setLoadedFor(row?.id ?? null);
    setMode(row?.sync && row.sync.frequency !== "once" ? "leave" : "purge");
  }
  const target = row ? (row.sync ? { sync: row.sync.id } : { source: row.source.key }) : null;
  const purge = useOrganizationRowsPreview(target);
  const removeSync = useDeleteOrganizationSync();
  const applyRows = useApplyOrganizationSourceRows();
  const pending = removeSync.isPending || applyRows.isPending;
  const purgeLine = planLine(purge.data);
  const kept = Object.values(purge.data?.kept_elsewhere ?? {}).flat();

  const confirm = () => {
    if (!row) return;
    const fail = (error: unknown) =>
      toast({ title: t_i18n("The rows could not be changed"), description: error instanceof Error ? error.message : undefined, variant: "error" });
    if (row.sync) {
      removeSync.mutate(
        { id: row.sync.id, rows: mode },
        { onSuccess: () => (toast({ title: t_i18n("Sync deleted"), variant: "success" }), onClose()), onError: fail },
      );
    } else {
      applyRows.mutate(
        { source: row.source.key },
        { onSuccess: (plan) => (toast({ title: t_i18n("{count, plural, one {# row changed} other {# rows changed}}", { count: plan.count }), variant: "success" }), onClose()), onError: fail },
      );
    }
  };

  return (
    <Dialog open={row !== null} onOpenChange={(next) => !next && onClose()}>
      <DialogContent size="md" data-testid="organization-sources.delete">
        <DialogHeader>
          <DialogTitle>{isSync ? t_i18n("Delete the sync of {name}?", { name }) : t_i18n("Delete {name}?", { name })}</DialogTitle>
          <DialogDescription>
            {purge.isLoading
              ? t_i18n("Counting the rows it wrote...")
              : purgeLine
                ? t_i18n("It wrote {rows}.", { rows: purgeLine })
                : t_i18n("It wrote no row that is still in the profile.")}
          </DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-4">
          {offersKeep ? (
            <RadioGroup aria-label={t_i18n("What becomes of its rows")} value={mode} onValueChange={(next) => setMode(next as SyncRowsMode)} data-testid="organization-sources.delete-mode">
              <Radio value="leave" label={t_i18n("Keep the rows as they are")} description={t_i18n("The sync stops and stays listed as Once with its rows: edit it to repeat it.")} />
              <Radio
                value="purge"
                label={t_i18n("Purge the rows it wrote")}
                description={t_i18n("{count, plural, =0 {No row is removed.} one {# row is removed.} other {# rows are removed.}} Rows a person wrote or another source feeds are kept.", {
                  count: purge.data?.count ?? 0,
                })}
              />
            </RadioGroup>
          ) : (
            <p className="content-compact text-default-secondary">
              {t_i18n("{count, plural, =0 {No row is removed.} one {# row is removed.} other {# rows are removed.}} Rows a person wrote or another source feeds are kept.", {
                count: purge.data?.count ?? 0,
              })}
            </p>
          )}
          {mode === "purge" && kept.length > 0 && (
            <Alert
              severity="info"
              elevation={1}
              data-testid="organization-sources.delete-kept"
              title={t_i18n("{count, plural, one {# row with the same name from another source is kept} other {# rows with the same name from other sources are kept}}: {names}", {
                count: kept.length,
                names: kept.slice(0, 5).join(", ") + (kept.length > 5 ? ", ..." : ""),
              })}
            />
          )}
        </DialogBody>
        <DialogFooter>
          <Button variant="secondary" onClick={onClose}>
            {t_i18n("Cancel")}
          </Button>
          <Button variant={mode === "purge" ? "destructive" : "default"} onClick={confirm} disabled={pending} aria-busy={pending || undefined}>
            {pending && <Spinner size="sm" tone="inherit" label={t_i18n("Saving...")} />}
            {isSync
              ? mode === "purge"
                ? t_i18n("Delete and purge {count, plural, one {# row} other {# rows}}", { count: purge.data?.count ?? 0 })
                : t_i18n("Delete the sync")
              : t_i18n("Purge {count, plural, one {# row} other {# rows}}", { count: purge.data?.count ?? 0 })}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** The last runs of a sync and its saves, newest first, with their counts or their error. */
function SyncHistoryPanel({ sync, name, onClose }: { sync: OrganizationSync | null; name: string; onClose: () => void }) {
  const { t_i18n, locale } = useFormatter();
  const { data, isLoading, isError, refetch } = useOrganizationSyncHistory(sync?.id ?? null);
  const entries = Array.isArray(data) ? data : [];
  const when = (iso: string) => new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeStyle: "short", timeZone: displayTimeZone() }).format(new Date(iso));
  const countsLine = (entry: (typeof entries)[number], figure: typeof formatCount): string =>
    t_i18n(entry.missing ? "{added} added, {updated} updated, {removed} removed, {missing} no longer returned" : "{added} added, {updated} updated, {removed} removed", {
      added: figure(locale, entry.added ?? 0),
      updated: figure(locale, entry.updated ?? 0),
      removed: figure(locale, entry.removed ?? 0),
      missing: figure(locale, entry.missing ?? 0),
    });
  return (
    <SlideOver open={sync !== null} onClose={onClose} label={t_i18n("History of {name}", { name })} width="w-[480px]">
      <div className="flex items-center justify-between gap-3 border-b border-elevation-subtle px-5 py-4">
        <h2 className="title-sm">{t_i18n("History of {name}", { name })}</h2>
        <Button variant="ghost" size="icon" aria-label={t_i18n("Close")} onClick={onClose}>
          <Icon name="x" size={16} aria-hidden />
        </Button>
      </div>
      <div className="flex-1 overflow-y-auto px-5 py-4" data-testid="organization-sources.history">
        {isLoading ? (
          <Spinner label={t_i18n("Loading...")} />
        ) : isError ? (
          <Alert severity="error" title={t_i18n("The history could not be read")} action={<Button variant="secondary" onClick={() => void refetch()}>{t_i18n("Try again")}</Button>} />
        ) : entries.length === 0 ? (
          <p className="text-default-secondary">{t_i18n("No run changed the profile yet.")}</p>
        ) : (
          <ol className="space-y-3">
            {entries.map((entry) => (
              <li key={`${entry.at}-${entry.action}`} className="rounded-md border border-elevation-subtle p-3" data-testid="organization-sources.history-entry">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-medium">{when(entry.at)}</span>
                  {entry.error ? <Badge variant="destructive">{t_i18n("Failed")}</Badge> : <Badge variant="outline">{t_i18n(HISTORY_KIND_LABELS[historyKindOf(entry)])}</Badge>}
                </div>
                {/* Built from the entry's fields, never the backend's English summary (UX r1 B7). */}
                {entry.error ? (
                  <p className="text-feedback-error-primary">{entry.error}</p>
                ) : entry.added !== null || entry.updated !== null || entry.removed !== null ? (
                  <p className="text-default-secondary">
                    {countsLine(entry, formatCount)}
                    {countsLine(entry, exactCount) !== countsLine(entry, formatCount) && (
                      <InfoTip label={t_i18n("Exact numbers")} content={countsLine(entry, exactCount)} className="ml-1 align-text-bottom" />
                    )}
                  </p>
                ) : null}
                {entry.by && <p className="content-compact text-default-secondary">{t_i18n("By {who}", { who: entry.by })}</p>}
              </li>
            ))}
          </ol>
        )}
      </div>
    </SlideOver>
  );
}
