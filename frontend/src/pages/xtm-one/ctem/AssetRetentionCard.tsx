// SPDX-License-Identifier: Apache-2.0

/**
 * CTEM > Inventory > Configuration, "Stale and removed assets" (#7459): after how many days unseen an asset is marked
 * stale, and after how many it leaves the inventory. The first is `attack_surface.stale_after_days`, the one threshold
 * the signals, cases and health checks read. The card says what the two ages do to the inventory as it stands, while
 * they are typed too. Read by everyone; Edit and Save for administrators, like `PUT /organization`.
 */
import { useId, useState } from "react";
import { Icon } from "@filigran/design-system";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  SettingsCard,
  SettingsField,
  SettingsFieldGrid,
  SettingsSaveBar,
  SettingsSwitchField,
  settingsFieldHintId,
  settingsFieldLabelId,
} from "@/components/ui/settings-form";
import { SettingsReadField, SettingsReadGrid } from "@/components/ui/settings-read-view";
import { useToast } from "@/components/ui/toast";
import { useAssetRetentionPreview } from "@/hooks/api/useInventoryApi";
import { useOrganizationContext, usePatchOrganizationContext } from "@/hooks/api/useOrganizationContextApi";
import { useAuth } from "@/hooks/useAuth";
import { useDebounce } from "@/hooks/useDebounce";
import { useFormatter } from "@/i18n";
import { ASSET_RETENTION_BOUNDS, ATTACK_SURFACE_BOUNDS, DEFAULT_ASSET_RETENTION, DEFAULT_ATTACK_SURFACE, boundedInteger } from "@/lib/organization-profile";

interface Draft {
  stale: string;
  enabled: boolean;
  remove: string;
}

/** What the two ages do to the inventory as it stands, from the server's own judgement. */
function RetentionPreview({ stale, remove, enabled }: { stale: number | null; remove: number | null; enabled: boolean }) {
  const { t_i18n } = useFormatter();
  const { data, isError } = useAssetRetentionPreview(useDebounce(stale, 400), useDebounce(remove, 400));
  if (isError) return <p className="content-compact text-default-secondary">{t_i18n("The assets concerned could not be counted.")}</p>;
  if (!data) return <p className="content-compact text-default-secondary">{t_i18n("Counting the assets concerned")}</p>;
  const kept = Object.values(data.kept).reduce((total, n) => total + n, 0);
  return (
    <div className="space-y-1 content-compact text-default-secondary" role="status" data-testid="ctem-inventory.retention.preview">
      <p>{t_i18n("{count, plural, =0 {No asset is stale today.} one {# asset is stale today.} other {# assets are stale today.}}", { count: data.stale })}</p>
      {enabled && (
        <p>
          {data.complete
            ? t_i18n("{count, plural, =0 {No asset would be removed at the next daily check.} one {# asset would be removed at the next daily check.} other {# assets would be removed at the next daily check.}}", { count: data.to_remove })
            : t_i18n("{count, plural, one {At least # asset would be removed at the next daily check.} other {At least # assets would be removed at the next daily check.}}", { count: data.to_remove })}
        </p>
      )}
      {enabled && kept > 0 && (
        <p>
          {t_i18n("{count, plural, one {# asset unseen for as long stays: a person added it, a source still lists it, or its source has not looked since.} other {# assets unseen for as long stay: a person added them, a source still lists them, or their source has not looked since.}}", { count: kept })}
        </p>
      )}
    </div>
  );
}

export function AssetRetentionCard() {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const { isAdmin } = useAuth();
  const id = useId();
  const { data: context } = useOrganizationContext();
  const save = usePatchOrganizationContext();
  const [draft, setDraft] = useState<Draft | null>(null);

  const surface = { ...DEFAULT_ATTACK_SURFACE, ...(context?.profile.attack_surface ?? {}) };
  const saved = { ...DEFAULT_ASSET_RETENTION, ...(context?.profile.asset_retention ?? {}) };
  // An asset is never removed before it is stale: a stale age saved earlier above the removal age wins (backend `effective_days`).
  const retention = { ...saved, remove_after_days: Math.max(saved.remove_after_days, surface.stale_after_days + 1) };
  const stale = draft ? boundedInteger(draft.stale, ATTACK_SURFACE_BOUNDS.stale_after_days) : surface.stale_after_days;
  const remove = draft ? boundedInteger(draft.remove, ASSET_RETENTION_BOUNDS.remove_after_days) : retention.remove_after_days;
  const enabled = draft ? draft.enabled : retention.enabled;
  const tooEarly = enabled && stale !== null && remove !== null && remove <= stale;
  const blocked = stale === null || remove === null || tooEarly;
  const dirty = draft !== null && (stale !== surface.stale_after_days || remove !== retention.remove_after_days || enabled !== retention.enabled);

  const onSave = () => {
    if (!context || stale === null || remove === null || blocked) return;
    save.mutate(
      {
        fields: { attack_surface: { ...surface, stale_after_days: stale }, asset_retention: { enabled, remove_after_days: remove } },
        revision: context.revision ?? null,
      },
      {
        onSuccess: () => {
          setDraft(null);
          toast({ title: t_i18n("Stale and removed assets saved. The next check applies it."), variant: "success" });
        },
        onError: (err) => toast({ title: t_i18n("Stale and removed assets were not saved"), description: err.message, variant: "error" }),
      },
    );
  };

  const staleInfo = t_i18n("Counted from the newest date any of its sources saw the asset. A stale asset stays in the inventory, marked, and its signals and cases follow the same limit.");
  const removeInfo = t_i18n("A removed asset comes back by itself when a source sees it again, with the owner, groups and tags people had set.");
  const days = (count: number) => t_i18n("{count, plural, one {# day unseen} other {# days unseen}}", { count });

  return (
    <SettingsCard
      data-testid="ctem-inventory.retention"
      title={t_i18n("Stale and removed assets")}
      description={t_i18n("When an asset no source sees any more is marked stale, and when it leaves the inventory.")}
      action={
        !draft && isAdmin ? (
          <Button
            variant="secondary"
            className="gap-1.5"
            disabled={!context}
            aria-label={t_i18n("Edit {name}", { name: t_i18n("Stale and removed assets") })}
            onClick={() => setDraft({ stale: String(surface.stale_after_days), enabled: retention.enabled, remove: String(retention.remove_after_days) })}
            data-testid="ctem-inventory.retention.edit"
          >
            <Icon name="pencil" size={16} aria-hidden /> {t_i18n("Edit")}
          </Button>
        ) : undefined
      }
    >
      <div className="space-y-4">
        {!draft ? (
          <SettingsReadGrid>
            <SettingsReadField label={t_i18n("Stale after")} info={staleInfo} value={days(surface.stale_after_days)} />
            <SettingsReadField label={t_i18n("Removed after")} info={removeInfo} value={retention.enabled ? days(retention.remove_after_days) : t_i18n("Never")} />
          </SettingsReadGrid>
        ) : (
          <>
            <SettingsFieldGrid>
              <SettingsField
                id={`${id}-stale`}
                label={t_i18n("Stale after (days)")}
                info={staleInfo}
                helper={t_i18n("Days unseen, 1 to 365. Default 30.")}
                error={stale === null ? t_i18n("A whole number from {min} to {max}.", ATTACK_SURFACE_BOUNDS.stale_after_days) : undefined}
              >
                <Input
                  id={`${id}-stale`}
                  inputMode="numeric"
                  aria-labelledby={settingsFieldLabelId(`${id}-stale`)}
                  aria-describedby={settingsFieldHintId(`${id}-stale`)}
                  value={draft.stale}
                  onChange={(e) => setDraft({ ...draft, stale: e.target.value })}
                />
              </SettingsField>
            </SettingsFieldGrid>
            <SettingsSwitchField
              id={`${id}-enabled`}
              label={t_i18n("Remove the assets no source sees any more")}
              helper={t_i18n("Off: they stay in the inventory, marked stale.")}
              info={removeInfo}
              checked={draft.enabled}
              onCheckedChange={(on) => setDraft({ ...draft, enabled: on })}
            >
              {draft.enabled && (
                <SettingsFieldGrid>
                  <SettingsField
                    id={`${id}-remove`}
                    label={t_i18n("Removed after (days)")}
                    helper={t_i18n("Days unseen, more than the stale limit. Default 90.")}
                    error={
                      remove === null
                        ? t_i18n("A whole number from {min} to {max}.", ASSET_RETENTION_BOUNDS.remove_after_days)
                        : tooEarly
                          ? t_i18n("An asset is removed after it is stale: enter more than {count, plural, one {# day} other {# days}}.", { count: stale ?? 0 })
                          : undefined
                    }
                  >
                    <Input
                      id={`${id}-remove`}
                      inputMode="numeric"
                      aria-labelledby={settingsFieldLabelId(`${id}-remove`)}
                      aria-describedby={settingsFieldHintId(`${id}-remove`)}
                      value={draft.remove}
                      onChange={(e) => setDraft({ ...draft, remove: e.target.value })}
                    />
                  </SettingsField>
                </SettingsFieldGrid>
              )}
            </SettingsSwitchField>
          </>
        )}
        {!blocked && <RetentionPreview stale={stale} remove={remove} enabled={enabled} />}
        {draft && <SettingsSaveBar dirty={dirty} saving={save.isPending} saveDisabled={!dirty || blocked} onSave={onSave} onCancel={() => setDraft(null)} />}
      </div>
    </SettingsCard>
  );
}
