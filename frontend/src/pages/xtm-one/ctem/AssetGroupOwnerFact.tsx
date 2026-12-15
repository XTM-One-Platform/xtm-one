// SPDX-License-Identifier: Apache-2.0

/**
 * The owner of one asset group (#5152): a platform account or a team, inherited by every asset of the group that has
 * no owner of its own. Every inventory reader sees it; an administrator changes it through the team and people picker.
 */
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { useAssetGroupOwner } from "@/hooks/api/useAssetOwnersApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { Fact } from "./AssetOverview";
import { OwnerPicker, ownerDetail, ownerName } from "./AssetOwner";

export function AssetGroupOwnerFact({ groupId }: { groupId: string }) {
  const { t_i18n } = useFormatter();
  const { isAdmin } = useAuth();
  const [editing, setEditing] = useState(false);
  const read = useAssetGroupOwner(groupId);
  const owner = read.data?.owner ?? null;
  const labelId = `asset-group-owner-${groupId}`;
  const name = ownerName(owner, t_i18n);
  const values = read.isError
    ? [<span key="unknown" className="text-default-secondary">{t_i18n("Owner unknown")}</span>]
    : name
      ? [
          name,
          <span key="detail" className="font-normal text-default-secondary">
            {[ownerDetail(owner, t_i18n), t_i18n("Its assets inherit it unless set on the asset")].filter(Boolean).join(" \u00b7 ")}
          </span>,
        ]
      : [<span key="none" className="font-normal text-default-secondary">{t_i18n("No owner")}</span>];
  return (
    <div className="min-w-0 space-y-2" data-testid="ctem-asset-group-owner">
      <div className="flex min-w-0 items-start justify-between gap-2">
        <span id={labelId} className="min-w-0">
          <Fact icon="user" label={t_i18n("CTEM owner")} values={values} />
        </span>
        {isAdmin && !editing && (
          <Button variant="ghost" size="sm" onClick={() => setEditing(true)} aria-describedby={labelId} disabled={read.isLoading}>
            {t_i18n("Change")}
          </Button>
        )}
      </div>
      {editing && <OwnerPicker subject="asset_group" id={groupId} current={owner} labelledBy={labelId} onDone={() => setEditing(false)} />}
    </div>
  );
}
