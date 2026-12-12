// SPDX-License-Identifier: Apache-2.0

/**
 * Suggested owners to map (#5152): the owner texts a sync suggested that no account (email) or team (name) matched,
 * listed for administrators on the inventory sources page. Each row names the asset or asset group it was suggested
 * for (a link to its page), the text and the source; Set owner opens the team and people picker in the row, and the
 * row leaves the list once an owner is set. Nothing to map draws no card.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { SettingsCard } from "@/components/ui/settings-form";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useAssetGroupOwner, useEffectiveOwners, useUnresolvedOwners, type EffectiveOwner, type UnresolvedOwner } from "@/hooks/api/useAssetOwnersApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { formatCount } from "@/lib/number-format";
import { OwnerPicker, assetPickerOwners } from "./AssetOwner";
import { INVENTORY_PATH, assetGroupPath, sourceLabel } from "./inventory";

/** The page of the asset or group a suggestion names; `null` when it no longer exists. */
export function unresolvedSubjectPath(row: Pick<UnresolvedOwner, "subject_kind" | "subject_id">): string | null {
  if (!row.subject_id) return null;
  return row.subject_kind === "asset_group" ? assetGroupPath(row.subject_id) : `${INVENTORY_PATH}/assets/${row.subject_id}`;
}

/**
 * The row picker opens on what the subject resolves to today (UX r2 B1 on #5179), as on the asset and group pages:
 * an asset's effective owner through `assetPickerOwners`, a group's own owner; "No owner" only when nothing remains.
 */
function UnresolvedRow({ row, effective, loading }: { row: UnresolvedOwner; effective: EffectiveOwner | undefined; loading: boolean }) {
  const { t_i18n } = useFormatter();
  const [editing, setEditing] = useState(false);
  const isGroup = row.subject_kind === "asset_group";
  const groupRead = useAssetGroupOwner(isGroup && editing ? (row.subject_id ?? undefined) : undefined);
  const picker = isGroup ? { current: groupRead.data?.owner ?? null, fallback: null } : assetPickerOwners(effective);
  const href = unresolvedSubjectPath(row);
  const kind = row.subject_kind === "asset_group" ? t_i18n("Asset group") : t_i18n("Asset");
  const name = row.subject_name || (row.subject_kind === "asset_group" ? t_i18n("Deleted asset group") : t_i18n("Deleted asset"));
  const labelId = `unresolved-owner-${row.subject_kind}-${row.subject_key}`;
  return (
    <li className="space-y-2 px-3 py-2" data-testid="ctem-inventory.unresolved-owners.row">
      <div className="grid items-center gap-2 sm:grid-cols-[minmax(0,16rem)_minmax(0,1fr)_auto]">
        <span id={labelId} className="min-w-0">
          {href ? (
            <Link to={href} className="block min-w-0 rounded-sm font-medium outline-none focus-visible:ring-2 focus-visible:ring-focus">
              <TruncatedText text={name} />
            </Link>
          ) : (
            <TruncatedText text={name} className="text-default-secondary" />
          )}
          <span className="block content-caption text-default-secondary">{kind}</span>
        </span>
        <span className="min-w-0">
          <TruncatedText text={row.text} />
          {row.suggested_by && (
            <span className="block content-caption text-default-secondary">{t_i18n("Suggested by {source}", { source: sourceLabel(t_i18n, row.suggested_by) })}</span>
          )}
        </span>
        {href && !editing && (
          <Button variant="secondary" size="sm" onClick={() => setEditing(true)} aria-describedby={labelId} disabled={!isGroup && loading}>
            {t_i18n("Set owner")}
          </Button>
        )}
      </div>
      {editing && href && (!isGroup || !groupRead.isLoading) && (
        <OwnerPicker subject={row.subject_kind} id={row.subject_id ?? ""} {...picker} labelledBy={labelId} onDone={() => setEditing(false)} />
      )}
    </li>
  );
}

export function UnresolvedOwnersCard() {
  const { t_i18n, locale } = useFormatter();
  const { isAdmin } = useAuth();
  const read = useUnresolvedOwners(isAdmin);
  const rows = read.data?.items ?? [];
  const assetIds = rows.filter((r) => r.subject_kind === "asset" && r.subject_id).map((r) => r.subject_id as string);
  const owners = useEffectiveOwners(isAdmin ? assetIds : []);
  if (!isAdmin || rows.length === 0) return null;
  return (
    <SettingsCard
      data-testid="ctem-inventory.unresolved-owners"
      title={t_i18n("Suggested owners to map")}
      meta={formatCount(locale, rows.length)}
      description={t_i18n("Owners a source suggested that match no account email and no team name. Set the owner of each asset or asset group by hand; the suggestion leaves the list.")}
    >
      <ul className="divide-y divide-[var(--border-elevation-subtle)] rounded-sm border border-elevation-subtle">
        {rows.map((row) => (
          <UnresolvedRow
            key={`${row.subject_kind}:${row.subject_key}`}
            row={row}
            effective={row.subject_id ? owners.data?.items[row.subject_id] : undefined}
            loading={owners.isLoading}
          />
        ))}
      </ul>
    </SettingsCard>
  );
}
