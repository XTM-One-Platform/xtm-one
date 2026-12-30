// SPDX-License-Identifier: Apache-2.0

/**
 * Add, update and bulk-update dialog of the CTEM Inventory's rows (#1367, point 2, Sam 23 Nov 2026: "more normal
 * management", as in OpenAEV). One dialog for the assets and the asset groups: Add creates a row entered by hand,
 * Update changes one row, the bulk form changes the selected rows. Since #1543 each write is one row API call (the
 * asset record or the group, by id), never the whole profile. A field a platform sync sends is locked on its rows
 * (point 3): it renders disabled with the reason, and the backend, which gives the list of the fields a synced row takes
 * (#7355: the criticality is one), refuses the same change. The owner (#5205) is a
 * team or a person picked as on the asset page, set through the owner API once the rows are written, never the free
 * text `owner` of the row; only an administrator sees it.
 */
import { useEffect, useState } from "react";
import { Textarea } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { MultiSelect } from "@/components/ui/multi-select";
import { TagInput } from "@/components/ui/tag-input";
import { SearchableSelect, type SelectOption } from "@/components/ui/searchable-select";
import { SettingsField, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { Skeleton } from "@/components/ui/skeleton";
import { useToast } from "@/components/ui/toast";
import { useAssetGroupOwner, useEffectiveOwners, useSetOwner, type EffectiveOwner, type OwnerChoice, type OwnerLabel } from "@/hooks/api/useAssetOwnersApi";
import {
  type AssetRecord,
  useAssetGroups,
  useAssetRecord,
  useCreateAssetGroup,
  useCreateAssetRecord,
  useEditableFields,
  useRefreshAssets,
  useUpdateAssetGroups,
  useUpdateAssetRecords,
  isAssetNotFound,
  type RowPatch,
  type RowsOutcome,
} from "@/hooks/api/useInventoryApi";
import { useAuth } from "@/hooks/useAuth";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { ASSET_CATEGORY_LABELS, ASSET_CRITICALITY_LABELS, parseTypeValue, typeOptions, typeValue } from "@/lib/asset-taxonomy";
import { ENVIRONMENT_LABELS, EXPOSURE_LABELS } from "@/lib/organization-import-filters";
import type { GroupMembershipRule } from "@/lib/organization-profile";
import { criticalityLines, noLevelLine, recordCriticality } from "./criticality-origin";
import { sourceLabel } from "./inventory";
import { AssetOwnerInput, NO_OWNER, OwnerSelect, assetPickerOwners, fallbackLabel, ownerChoice, ownerValue } from "./AssetOwner";
import { fieldEditable, isSyncedRow, membershipRuleOf, nameProblem, newAssetGroupRow, newAssetRow, ownerSubjects, rowPatches, type InventorySection, type RowRef } from "./inventory-entries";

/** What the dialog does: create a row, change one (by id), or change the selected rows. */
export type EntryDialogMode = { kind: "add" } | { kind: "update"; id: string } | { kind: "bulk"; rows: RowRef[] };

/** The value of a bulk select that leaves the field as each row has it. */
const KEEP = "__keep__";
/** The select's value while the row's owner could not be read: matches no choice, so the field shows its placeholder. */
const UNREAD_OWNER = "__unread__";
/** The value of a select for "no value" (a Select item cannot be the empty string). */
const NONE = "__none__";

type Draft = Record<string, string>;
/** The values of one row the form starts from. */
type RowValues = RowRef & Record<string, unknown>;
/** The owner one row starts from (#5205): set on it, what removing it leaves, or unreadable. */
interface RowOwner {
  current: OwnerLabel | null;
  fallback: EffectiveOwner | null;
  unavailable: boolean;
}
/** The owner writes of one save: the subjects written and the ones the API refused. */
interface OwnersOutcome {
  written: number;
  failed: number;
}
const NO_ROW_OWNER: RowOwner = { current: null, fallback: null, unavailable: false };

const text = (value: unknown) => (typeof value === "string" ? value : "");
/** A list field of the draft (kept as JSON in the string draft). */
const listOf = (value: string | undefined): string[] => {
  try {
    const parsed: unknown = JSON.parse(value || "[]");
    return Array.isArray(parsed) ? parsed.filter((v): v is string => typeof v === "string") : [];
  } catch {
    return [];
  }
};

function draftOf(section: InventorySection, row: RowValues | undefined, bulk: boolean): Draft {
  // The asset owner of a bulk form starts empty, which keeps each row's own (#5583 UX r2 B2).
  if (bulk) return { criticality: KEEP, internet_facing: KEEP, environment: KEEP, group: KEEP, asset_owner: "" };
  if (section === "asset_groups") {
    const g = row ?? (newAssetGroupRow({}) as unknown as RowValues);
    const rule = (g.membership_rule ?? {}) as Partial<GroupMembershipRule>;
    return {
      name: text(g.name),
      description: text(g.description),
      criticality: text(g.criticality) || "unknown",
      environment: text(g.environment) || NONE,
      internet_facing: text(g.internet_facing) || "unknown",
      rule_tags: JSON.stringify(rule.tags ?? []),
      rule_categories: JSON.stringify(rule.categories ?? []),
      rule_name_contains: rule.name_contains ?? "",
    };
  }
  const a = row ?? (newAssetRow({}) as unknown as RowValues);
  return {
    name: text(a.name),
    description: text(a.description),
    tags: JSON.stringify(a.tags ?? []),
    type: typeValue(text(a.category), text(a.subcategory)),
    criticality: text(a.criticality) || "unknown",
    environment: text(a.environment) || NONE,
    internet_facing: text(a.internet_facing) || "unknown",
    group: text(a.group) || NONE,
    asset_owner: text(a.asset_owner),
  };
}

/** The patch a draft sets: a kept bulk field sets nothing; the owner is never in it (#5205: the owner API sets it). */
function patchOf(section: InventorySection, draft: Draft, bulk: boolean): RowPatch {
  const out: RowPatch = {};
  const take = (key: string) => {
    const value = draft[key];
    if (value === undefined || value === KEEP) return;
    out[key] = value === NONE ? "" : key === "name" || key === "description" ? value.trim() : value;
  };
  const keys = section === "asset_groups" ? ["name", "description", "criticality", "environment", "internet_facing"] : ["name", "description", "criticality", "environment", "internet_facing", "group"];
  keys.forEach(take);
  // The membership rule of a group (#1773): one value, set whole from its three fields.
  if (section === "asset_groups" && !bulk) out.membership_rule = membershipRuleOf(listOf(draft.rule_tags), listOf(draft.rule_categories), draft.rule_name_contains ?? "");
  if (section === "assets_exposure" && draft.type && !bulk) Object.assign(out, parseTypeValue(draft.type));
  if (section === "assets_exposure" && !bulk) out.tags = listOf(draft.tags);
  // The asset owner (#5583 UX r2 B2), a local field a sync never sends: an empty bulk value keeps each row's own.
  if (section === "assets_exposure" && draft.asset_owner !== undefined) {
    const assetOwner = draft.asset_owner.trim();
    if (assetOwner || !bulk) out.asset_owner = assetOwner;
  }
  return out;
}

/** Past it the count of the signals to check again is not exact (the backend stops there, `COUNT_MAX`). */
const COUNTED_SIGNALS_MAX = 10_000;

type Translate = ReturnType<typeof useFormatter>["t_i18n"];
/** How a count is written: compact in the toast, exact in its tip. */
type Figure = (count: number) => string;

/** What a write says of the signals held on the changed assets (#7355); empty when none is to be checked again. */
function recheckNote(count: number | null | undefined, t: Translate, figure: Figure): string {
  if (count === null) return t("The signals on the watchlist for these assets will be checked again.");
  if (!count) return "";
  if (count > COUNTED_SIGNALS_MAX) return t("More than {shown} signals on the watchlist will be checked again. Cases open a few at a time.", { shown: figure(COUNTED_SIGNALS_MAX) });
  return t("{count, plural, one {{shown} signal on the watchlist will be checked again.} other {{shown} signals on the watchlist will be checked again. Cases open a few at a time.}}", { count, shown: figure(count) });
}

/** The written assets whose source keeps its own level over the one *picked* (#7355), one sentence per source. */
function keptLevelNotes(records: RowsOutcome["records"], picked: unknown, t: Translate, figure: Figure): string[] {
  if (typeof picked !== "string") return [];
  const kept = new Map<string, number>();
  for (const { source, criticality } of records ?? []) if (criticality !== picked) kept.set(source, (kept.get(source) ?? 0) + 1);
  return [...kept].map(([source, count]) =>
    t("{count, plural, one {{shown} asset keeps the criticality {source} sends.} other {{shown} assets keep the criticality {source} sends.}}", { count, shown: figure(count), source: sourceLabel(t, source) }),
  );
}

interface InventoryEntryDialogProps {
  section: InventorySection;
  mode: EntryDialogMode | null;
  onOpenChange: (open: boolean) => void;
  /** Called once the rows are written (the caller clears its selection). */
  onSaved?: () => void;
}

/** The dialog's title per list and mode. @i18n-keys */
const DIALOG_TITLES = {
  assets_exposure: { add: "Add an asset", update: "Update the asset", bulk: "Update the selected assets" },
  asset_groups: { add: "Add an asset group", update: "Update the asset group", bulk: "Update the selected asset groups" },
} as const;

function dialogTitle(section: InventorySection, mode: EntryDialogMode): string {
  return DIALOG_TITLES[section][mode.kind];
}

export function InventoryEntryDialog({ section, mode, onOpenChange, onSaved }: InventoryEntryDialogProps) {
  const open = mode !== null;
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {mode && <EntryLoader key={JSON.stringify(mode)} section={section} mode={mode} onClose={() => onOpenChange(false)} onSaved={onSaved} />}
    </Dialog>
  );
}

/**
 * Reads the row an update starts from (one record, or the group from the group list), then mounts the form. A read
 * that fails stays in the dialog (UX round 1 on #1551, B1): a row removed since the list loaded (404, or a group no
 * longer in the list) says so and refreshes the list; any other failure offers Retry. Both offer Close.
 */
function EntryLoader({ section, mode, onClose, onSaved }: { section: InventorySection; mode: EntryDialogMode; onClose: () => void; onSaved?: () => void }) {
  const { t_i18n } = useFormatter();
  const { isAdmin } = useAuth();
  const isGroup = section === "asset_groups";
  const groups = useAssetGroups({ throwOnError: false });
  const record = useAssetRecord(!isGroup && mode.kind === "update" ? mode.id : undefined);
  // What a synced row takes from a person (#7355): the backend's list, never a copy here.
  const editable = useEditableFields(mode.kind !== "add");
  // The owner one row starts from (#5205), for an administrator: an asset's effective owner, a group's own owner.
  const ownerAssetId = isAdmin && !isGroup && mode.kind === "update" ? ((record.data as AssetRecord | undefined)?.asset_id ?? undefined) : undefined;
  const assetOwner = useEffectiveOwners(ownerAssetId ? [ownerAssetId] : []);
  const groupOwner = useAssetGroupOwner(isAdmin && isGroup && mode.kind === "update" ? mode.id : undefined);
  let rowOwner: RowOwner = NO_ROW_OWNER;
  let ownerPending = false;
  if (isAdmin && mode.kind === "update") {
    if (isGroup) {
      ownerPending = groupOwner.isLoading;
      rowOwner = { current: groupOwner.data?.owner ?? null, fallback: null, unavailable: groupOwner.isError };
    } else if (ownerAssetId) {
      ownerPending = assetOwner.isLoading;
      rowOwner = { ...assetPickerOwners(assetOwner.data?.items[ownerAssetId]), unavailable: assetOwner.isError };
    } else if (record.data) {
      // A record the identity engine has not matched to an asset yet has no owner to set.
      rowOwner = { ...NO_ROW_OWNER, unavailable: true };
    }
  }
  let row: RowValues | undefined;
  if (mode.kind === "update") {
    row = isGroup ? (groups.data?.items.find((g) => g.id === mode.id) as RowValues | undefined) : (record.data as RowValues | undefined);
    const read = isGroup ? groups : record;
    const gone = isGroup ? Boolean(groups.data) && !row : record.isError && isAssetNotFound(record.error);
    if (!row && (gone || read.isError)) {
      return <EntryReadFailure section={section} mode={mode} gone={gone} onRetry={() => void read.refetch()} onClose={onClose} />;
    }
    if (row && isSyncedRow(row) && editable.isError) {
      return <EntryReadFailure section={section} mode={mode} gone={false} onRetry={() => void editable.refetch()} onClose={onClose} />;
    }
    if (!row || ownerPending || (isSyncedRow(row) && !editable.data)) {
      return (
        <DialogContent size="md" data-testid="ctem-entry-dialog">
          <DialogHeader>
            <DialogTitle>{t_i18n(dialogTitle(section, mode))}</DialogTitle>
          </DialogHeader>
          <DialogBody className="space-y-3">
            <Skeleton className="h-8 w-full" />
            <Skeleton className="h-8 w-full" />
          </DialogBody>
        </DialogContent>
      );
    }
  }
  if (mode.kind === "bulk" && mode.rows.some(isSyncedRow) && editable.isError) {
    return <EntryReadFailure section={section} mode={mode} gone={false} onRetry={() => void editable.refetch()} onClose={onClose} />;
  }
  return (
    <EntryForm
      section={section}
      mode={mode}
      row={row}
      rowOwner={rowOwner}
      canSetOwner={isAdmin}
      groups={groups.data?.items ?? []}
      editable={editable.data?.[section]}
      onClose={onClose}
      onSaved={onSaved}
    />
  );
}

/** The dialog's own error state when the row it updates cannot be read: the list behind it stays on screen. */
function EntryReadFailure({
  section,
  mode,
  gone,
  onRetry,
  onClose,
}: {
  section: InventorySection;
  mode: EntryDialogMode;
  gone: boolean;
  onRetry: () => void;
  onClose: () => void;
}) {
  const { t_i18n } = useFormatter();
  const refreshAssets = useRefreshAssets();
  // Once per failure: the list behind the dialog drops the row that no longer exists.
  useEffect(() => {
    if (gone) refreshAssets();
  }, [gone, refreshAssets]);
  return (
    <DialogContent size="md" data-testid="ctem-entry-dialog">
      <DialogHeader>
        <DialogTitle>{t_i18n(dialogTitle(section, mode))}</DialogTitle>
      </DialogHeader>
      <DialogBody>
        <p role="alert" className="content-compact text-feedback-error-tertiary" data-testid="ctem-entry-read-failure">
          {gone ? t_i18n("This entry no longer exists. The list is refreshed.") : t_i18n("This entry could not be loaded.")}
        </p>
      </DialogBody>
      <DialogFooter>
        <Button variant="outline" onClick={onClose}>
          {t_i18n("Close")}
        </Button>
        {!gone && <Button onClick={onRetry}>{t_i18n("Retry")}</Button>}
      </DialogFooter>
    </DialogContent>
  );
}

function EntryForm({
  section,
  mode,
  row,
  rowOwner,
  canSetOwner,
  groups,
  editable,
  onClose,
  onSaved,
}: {
  section: InventorySection;
  mode: EntryDialogMode;
  row: RowValues | undefined;
  rowOwner: RowOwner;
  canSetOwner: boolean;
  groups: { id: string; name: string }[];
  /** The fields a synced row takes from a person; undefined until they are read (a bulk form opens meanwhile). */
  editable: string[] | undefined;
  onClose: () => void;
  onSaved?: () => void;
}) {
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const numbers = useNumberFormat();
  const isGroup = section === "asset_groups";
  const createAsset = useCreateAssetRecord();
  const updateAssets = useUpdateAssetRecords();
  const createGroup = useCreateAssetGroup();
  const updateGroups = useUpdateAssetGroups();
  const setOwner = useSetOwner();
  const synced = mode.kind === "bulk" && mode.rows.some(isSyncedRow);
  const pending = (synced && !editable) || createAsset.isPending || updateAssets.isPending || createGroup.isPending || updateGroups.isPending || setOwner.isPending;
  const bulk = mode.kind === "bulk";
  const [draft, setDraft] = useState<Draft>(() => draftOf(section, row, bulk));
  // The owner picked (#5205): a bulk form keeps each row's owner until a choice is made, Update opens on the row's own.
  const ownerStart = bulk ? KEEP : mode.kind === "update" ? ownerValue(rowOwner.current) : NO_OWNER;
  const [ownerDraft, setOwnerDraft] = useState(ownerStart);
  const ownerWanted = canSetOwner && !rowOwner.unavailable && ownerDraft !== ownerStart;
  const ownerPinned: SelectOption[] = bulk
    ? [
        { value: KEEP, label: t_i18n("Keep as is") },
        { value: NO_OWNER, label: t_i18n("Remove the CTEM owner set on the rows") },
      ]
    : // One term for "nothing set" in Add and Update (UX r1 B3 on #5208); never a pinned choice while the owner is unknown (B2).
      rowOwner.unavailable
      ? []
      : [{ value: NO_OWNER, label: mode.kind === "update" ? fallbackLabel(rowOwner.fallback, t_i18n) : t_i18n("No owner") }];
  const ownersNotSaved = (count: number) =>
    mode.kind === "update" ? t_i18n("The CTEM owner was not saved") : t_i18n("{count, plural, one {The CTEM owner of # row was not saved.} other {The CTEM owners of # rows were not saved.}}", { count });
  /** Set the owner picked on each asset or group, through the owner API; a refused write is counted, never thrown. */
  const writeOwners = async (ids: readonly string[], owner: OwnerChoice): Promise<OwnersOutcome> => {
    const settled = await Promise.allSettled(ids.map((id) => setOwner.mutateAsync({ subject: isGroup ? "asset_group" : "asset", id, owner })));
    return { written: settled.filter((s) => s.status === "fulfilled").length, failed: settled.filter((s) => s.status === "rejected").length };
  };
  const [error, setError] = useState("");
  const set = (key: string) => (value: string) => setDraft((d) => ({ ...d, [key]: value }));
  const groupNames = groups.map((g) => g.name).filter((n) => n.trim());
  // A field the row's source sends is locked on that row (the bulk form skips the rows it cannot change).
  const locked = (key: string) => mode.kind === "update" && Boolean(row) && !fieldEditable(row!, key, editable ?? []);
  // Why a field is locked: its source sent the value, or is the only one that may and sent none (#7355).
  const lockedHelper = (key: string) => {
    const source = sourceLabel(t_i18n, row?.source ?? "");
    const value = text(row?.[key]);
    return value && value !== "unknown" ? t_i18n("Sent by {source}, which keeps it up to date.", { source }) : t_i18n("Only {source} can set it, and it sends no value.", { source });
  };
  // Where the saved criticality comes from; a level just picked reads the field's own helper.
  const criticalityHelper = () => {
    const plain = t_i18n("How much harm a compromise of this asset would cause.");
    if (mode.kind !== "update" || !row || draft.criticality !== (text(row.criticality) || "unknown")) return plain;
    const asset = row as unknown as AssetRecord;
    const lines = criticalityLines(recordCriticality(asset), t_i18n, intl.locale);
    return lines.length ? lines.map((line) => <span key={line} className="block">{line}</span>) : noLevelLine(asset, t_i18n);
  };

  const title = t_i18n(dialogTitle(section, mode));

  const done = (locks: number, outcome?: RowsOutcome, owners?: OwnersOutcome, picked?: unknown) => {
    const problems = [...(outcome?.refused.map((r) => r.reason) ?? []), ...(owners?.failed ? [ownersNotSaved(owners.failed)] : [])];
    if (problems.length > 0) {
      setError(problems.join("\n"));
      if ((outcome?.written ?? 0) === 0 && (owners?.written ?? 0) === 0) return;
    }
    const notes = (figure: Figure) =>
      [
        locks ? t_i18n("{count, plural, one {{shown} synced row kept the values its source sends} other {{shown} synced rows kept the values their source sends}}", { count: locks, shown: figure(locks) }) : "",
        ...keptLevelNotes(outcome?.records, picked, t_i18n, figure),
        recheckNote(outcome?.signalsToCheck, t_i18n, figure),
      ]
        .filter(Boolean)
        .join("\n");
    const shown = notes(numbers.count);
    const exact = notes(numbers.exactCount);
    toast({
      title: mode.kind === "add" ? t_i18n("Entry added") : t_i18n("Changes saved"),
      description: shown || undefined,
      descriptionTip: exact === shown ? undefined : exact,
      variant: "success",
    });
    onSaved?.();
    if (problems.length === 0) onClose();
  };

  const onSubmit = () => {
    const patch = patchOf(section, draft, bulk);
    // A level left as it was is not sent: named, it would replace the one a person set and a source outranks (#7355).
    if (!isGroup && mode.kind === "update" && patch.criticality === (text(row?.criticality) || "unknown")) delete patch.criticality;
    if (!bulk && !locked("name")) {
      const problem = nameProblem(isGroup ? groups : [], typeof patch.name === "string" ? patch.name : "", mode.kind === "update" ? mode.id : undefined);
      if (problem) {
        setError(problem === "empty" ? t_i18n("Give it a name.") : t_i18n("Another entry entered by hand already has this name."));
        return;
      }
    }
    const onError = (e: Error) => setError(e.message);
    const owner = ownerChoice(ownerDraft);
    if (mode.kind === "add") {
      const value = isGroup ? newAssetGroupRow(patch as never) : newAssetRow(patch as never);
      // The strings of the new row, and a group's membership rule (#1773); never the legacy free-text owner (#5205).
      const body = Object.fromEntries(
        Object.entries(value).filter(([key, v]) => key !== "owner" && (typeof v === "string" || key === "membership_rule" || key === "tags")),
      ) as RowPatch;
      // The owner picked is set once the row exists; the row is added either way, a refused owner is said in a toast.
      const added = (subject: string | null | undefined) => {
        if (!ownerWanted) return done(0);
        void (subject ? writeOwners([subject], owner) : Promise.resolve({ written: 0, failed: 1 })).then((o) => {
          if (o.failed) toast({ title: t_i18n("The CTEM owner was not saved"), description: ownersNotSaved(o.failed), variant: "error" });
          done(0);
        });
      };
      if (isGroup) createGroup.mutate(body, { onSuccess: (created) => added(created.id), onError });
      else createAsset.mutate(body, { onSuccess: (created) => added(created.asset_id), onError });
      return;
    }
    const rows = mode.kind === "update" ? [row!] : mode.rows;
    const { patches, locked: locks } = rowPatches(rows, patch, editable ?? []);
    const ownerIds = ownerWanted ? ownerSubjects(section, rows) : [];
    if (patches.length === 0 && ownerIds.length === 0) {
      if (locks) done(locks);
      else onClose();
      return;
    }
    // One write per row; the rows of one bulk form share a patch once the locked fields are left out.
    const groupsOfPatch = new Map<string, { ids: string[]; patch: RowPatch }>();
    for (const p of patches) {
      const key = JSON.stringify(p.patch);
      const entry = groupsOfPatch.get(key) ?? { ids: [], patch: p.patch as RowPatch };
      entry.ids.push(p.id);
      groupsOfPatch.set(key, entry);
    }
    const update = isGroup ? updateGroups : updateAssets;
    const rowsWrite: Promise<RowsOutcome | undefined> =
      patches.length === 0
        ? Promise.resolve(undefined)
        : Promise.all([...groupsOfPatch.values()].map((g) => update.mutateAsync(g))).then((outcomes) => ({
            written: outcomes.reduce((n, o) => n + o.written, 0),
            refused: outcomes.flatMap((o) => o.refused),
            signalsToCheck: outcomes.some((o) => o.signalsToCheck === null) ? null : outcomes.reduce((n, o) => n + (o.signalsToCheck ?? 0), 0),
            records: outcomes.flatMap((o) => o.records ?? []),
          }));
    // The rows first, then the owner of each asset or group they are (#5205).
    void rowsWrite
      .then(async (outcome) => done(locks, outcome, ownerIds.length > 0 ? await writeOwners(ownerIds, owner) : undefined, patch.criticality))
      .catch(onError);
  };

  // The fixed vocabularies keep their order; the asset groups are the organization's own (any length): searchable past a handful.
  const select = (key: string, options: Record<string, string>, opts: { none?: boolean; sort?: boolean } = {}) => {
    const pinned: SelectOption[] = [
      ...(bulk ? [{ value: KEEP, label: t_i18n("Keep as is") }] : []),
      ...(opts.none && !bulk ? [{ value: NONE, label: t_i18n("None") }] : []),
    ];
    return (
      <SearchableSelect
        id={`entry-${key}`}
        aria-labelledby={settingsFieldLabelId(`entry-${key}`)}
        options={Object.entries(options).map(([value, label]) => ({ value, label }))}
        pinned={pinned}
        sort={opts.sort ?? false}
        searchable="auto"
        value={draft[key]}
        onValueChange={set(key)}
        disabled={locked(key)}
        className="w-full"
      />
    );
  };
  const translated = (labels: Record<string, string>) => Object.fromEntries(Object.entries(labels).map(([k, v]) => [k, t_i18n(v)]));

  return (
    <DialogContent size="md" data-testid="ctem-entry-dialog">
      <DialogHeader>
        <DialogTitle>{title}</DialogTitle>
        {bulk && (
          <DialogDescription>
            {t_i18n("{count, plural, one {Applies to # row. A synced row keeps the exposure its source sends.} other {Applies to # rows. A synced row keeps the exposure its source sends.}}", {
              count: mode.rows.length,
            })}
          </DialogDescription>
        )}
      </DialogHeader>
      <DialogBody className="space-y-4">
        {!bulk && (
          <SettingsField
            id="entry-name"
            label={t_i18n("Name")}
            required
            helper={locked("name") ? lockedHelper("name") : isGroup ? t_i18n("A unique name for the group, for example Payment platform.") : t_i18n("The name your teams use for this asset, for example payments-api-prod.")}
            info={
              isGroup
                ? t_i18n("Shown in the inventory and on every asset of the group. Two groups cannot share a name. Required.")
                : t_i18n("Shown in the inventory, in CTEM cases and in briefings. Use the name OpenCTI, OpenAEV and OpenCRQ know, so the agents match their data to this asset. Required.")
            }
          >
            <Input id="entry-name" aria-labelledby={settingsFieldLabelId("entry-name")} value={draft.name} onChange={(e) => set("name")(e.target.value)} disabled={locked("name")} maxLength={200} />
          </SettingsField>
        )}
        {!bulk && !isGroup && (
          <SettingsField
            id="entry-type"
            label={t_i18n("Category")}
            helper={locked("category") ? lockedHelper("category") : t_i18n("What kind of asset this is, for example Web application.")}
            info={t_i18n("The asset type of the OpenAEV taxonomy. CTEM agents read it to match vulnerabilities and attack paths to the asset. Left as a generic asset, nothing is matched by type.")}
          >
            <SearchableSelect
              id="entry-type"
              aria-labelledby={settingsFieldLabelId("entry-type")}
              options={typeOptions(t_i18n)}
              sort={false}
              value={draft.type}
              onValueChange={set("type")}
              disabled={locked("category")}
              className="w-full"
            />
          </SettingsField>
        )}
        {!bulk && (
          <SettingsField
            id="entry-description"
            label={t_i18n("Description")}
            helper={isGroup ? t_i18n("What the group holds and why it matters, in one or two sentences.") : t_i18n("What the asset does and why it matters, in one or two sentences.")}
            info={
              isGroup
                ? t_i18n("Shown on the group and read by the CTEM agents when they explain why a case matters. Left empty, the group has no description.")
                : t_i18n("Shown on the asset. No source sends it, so a sync never changes it. Left empty, the asset has no description.")
            }
          >
            <Textarea id="entry-description" aria-labelledby={settingsFieldLabelId("entry-description")} rows={3} value={draft.description} onChange={(e) => set("description")(e.target.value)} disabled={locked("description")} maxLength={1000} />
          </SettingsField>
        )}
        {(!isGroup || !bulk) && (
          <SettingsField
            id="entry-criticality"
            label={t_i18n("Criticality")}
            helper={
              locked("criticality")
                ? lockedHelper("criticality")
                : isGroup
                  ? t_i18n("The criticality a member takes when it has none of its own.")
                  : criticalityHelper()
            }
            info={t_i18n("Very high, high, medium or low, as in OpenAEV. CTEM agents read it to rank the cases on this asset. Left unknown, the agents cannot weigh its cases by criticality.")}
          >
            {select("criticality", translated(ASSET_CRITICALITY_LABELS))}
          </SettingsField>
        )}
        <SettingsField
          id="entry-internet_facing"
          label={t_i18n("Exposure")}
          helper={locked("internet_facing") ? lockedHelper("internet_facing") : t_i18n("Whether it can be reached from the internet.")}
          info={t_i18n("An internet-facing asset is the first an attacker reaches. CTEM agents read it to rank the cases. Left unknown, the agents cannot weigh its exposure.")}
        >
          {select("internet_facing", translated(EXPOSURE_LABELS))}
        </SettingsField>
        <SettingsField
          id="entry-environment"
          label={t_i18n("Environment")}
          helper={t_i18n("Where it runs, for example Production.")}
          info={t_i18n("Production, staging, development, test or other. CTEM agents read it to tell a production asset from a test one. Left empty, no environment is set.")}
        >
          {select("environment", translated(ENVIRONMENT_LABELS), { none: true })}
        </SettingsField>
        {canSetOwner && (
          <SettingsField
            id="entry-owner"
            label={t_i18n("CTEM owner")}
            helper={
              rowOwner.unavailable
                ? t_i18n("The CTEM owner could not be loaded. The other fields still save.")
                : t_i18n("The team or person who fixes its exposures, for example Payments team.")
            }
            info={t_i18n("A team or a person of this platform. CTEM cases name the CTEM owner as the one to act. An asset without a CTEM owner of its own takes its group's, else the default case owner.")}
          >
            <OwnerSelect
              id="entry-owner"
              labelledBy={settingsFieldLabelId("entry-owner")}
              current={bulk ? null : rowOwner.current}
              pinned={ownerPinned}
              // An owner that could not be read shows no value, never a pinned "No owner" (UX r1 B2 on #5208).
              value={rowOwner.unavailable ? UNREAD_OWNER : ownerDraft}
              placeholder={rowOwner.unavailable ? t_i18n("Not loaded") : undefined}
              onValueChange={setOwnerDraft}
              disabled={rowOwner.unavailable}
              className="w-full"
            />
          </SettingsField>
        )}
        {!isGroup && (
          <SettingsField
            id="entry-asset_owner"
            label={t_i18n("Asset owner")}
            helper={
              bulk
                ? t_i18n("Accountable person or group; does not route cases. Left empty, each row keeps its own.")
                : t_i18n("Accountable person or group; does not route cases.")
            }
            info={t_i18n("Pick a user or group of your directory, or type a name. Shown on the asset and read by the CTEM agents; never used to assign a case.")}
          >
            <AssetOwnerInput value={draft.asset_owner ?? ""} onChange={set("asset_owner")} placeholder={bulk ? t_i18n("Keep as is") : undefined} />
          </SettingsField>
        )}
        {!isGroup && (
          <SettingsField
            id="entry-group"
            label={t_i18n("Asset group")}
            helper={t_i18n("The group of the business service this asset serves.")}
            info={t_i18n("Groups gather the assets of one business service, so cases and briefings can be read per group. Left empty, the asset belongs to no group.")}
          >
            {select("group", Object.fromEntries(groupNames.map((g) => [g, g])), { none: true, sort: true })}
          </SettingsField>
        )}
        {!isGroup && !bulk && (
          <SettingsField
            id="entry-tags"
            label={t_i18n("Tags")}
            helper={row && isSyncedRow(row) ? t_i18n("Add your own tags, for example pci. A tag its source sends stays.") : t_i18n("Words that gather assets, for example pci.")}
            info={t_i18n("An asset group can take every asset carrying a tag. The tags you add are kept at each sync. Left empty, no tag is added.")}
          >
            <TagInput id="entry-tags" suggestFromPlatformTags={false} value={listOf(draft.tags)} onChange={(tags) => set("tags")(JSON.stringify(tags))} disabled={locked("tags")} />
          </SettingsField>
        )}
        {isGroup && !bulk && (
          <fieldset className="space-y-3 border-t border-elevation-subtle-soft pt-3" data-testid="ctem-entry-membership-rule">
            <legend className="font-medium">{t_i18n("Membership rule")}</legend>
            <p className="content-compact text-default-secondary">
              {t_i18n("Assets also join the group when they match one of these, besides those naming it. Left empty, members are named one by one.")}
            </p>
            <SettingsField
              id="entry-rule_tags"
              label={t_i18n("Tags")}
              helper={t_i18n("Assets carrying one of these tags, for example pci.")}
              info={t_i18n("The tags of the inventory rows. An asset carrying one of them joins the group. Left empty, tags add no member.")}
            >
              <TagInput id="entry-rule_tags" value={listOf(draft.rule_tags)} onChange={(tags) => set("rule_tags")(JSON.stringify(tags))} disabled={locked("membership_rule")} />
            </SettingsField>
            <SettingsField
              id="entry-rule_categories"
              label={t_i18n("Categories")}
              helper={t_i18n("Assets of one of these categories, for example {category}.", { category: t_i18n(ASSET_CATEGORY_LABELS.web_application) })}
              info={t_i18n("The asset categories of the inventory. An asset of one of them joins the group. Left empty, categories add no member.")}
            >
              {/* UX round 1 B6: the closed category list, by its labels, never the raw keys. */}
              <MultiSelect
                id="entry-rule_categories"
                aria-label={t_i18n("Categories")}
                aria-describedby={settingsFieldHintId("entry-rule_categories")}
                options={[
                  ...Object.entries(ASSET_CATEGORY_LABELS).map(([value, label]) => ({ value, label: t_i18n(label) })),
                  ...listOf(draft.rule_categories)
                    .filter((value) => !(value in ASSET_CATEGORY_LABELS))
                    .map((value) => ({ value, label: value })),
                ]}
                selected={listOf(draft.rule_categories)}
                onToggle={(value) => {
                  const current = listOf(draft.rule_categories);
                  set("rule_categories")(JSON.stringify(current.includes(value) ? current.filter((v) => v !== value) : [...current, value]));
                }}
                disabled={locked("membership_rule")}
                placeholder={t_i18n("None")}
                searchPlaceholder={t_i18n("Search a category")}
                emptyOptionsLabel={t_i18n("No category")}
                noMatchLabel={t_i18n("No match")}
              />
            </SettingsField>
            <SettingsField
              id="entry-rule_name_contains"
              label={t_i18n("Name contains")}
              helper={t_i18n("Assets whose name holds this text, case ignored.")}
              info={t_i18n("Example: payments. An asset whose name holds it joins the group. Left empty, the name adds no member.")}
            >
              <Input id="entry-rule_name_contains" aria-labelledby={settingsFieldLabelId("entry-rule_name_contains")} value={draft.rule_name_contains} onChange={(e) => set("rule_name_contains")(e.target.value)} disabled={locked("membership_rule")} maxLength={200} />
            </SettingsField>
          </fieldset>
        )}
        {error && (
          <p className="whitespace-pre-line content-compact text-feedback-error-tertiary" role="alert">
            {error}
          </p>
        )}
      </DialogBody>
      <DialogFooter>
        <Button variant="outline" onClick={onClose}>
          {t_i18n("Cancel")}
        </Button>
        <Button onClick={onSubmit} disabled={pending} data-testid="ctem-entry-save">
          {mode.kind === "add" ? t_i18n("Add") : t_i18n("Save")}
        </Button>
      </DialogFooter>
    </DialogContent>
  );
}
