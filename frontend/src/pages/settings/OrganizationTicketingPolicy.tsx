// SPDX-License-Identifier: Apache-2.0

/**
 * Settings > Organization > CTEM case sync: the ticket eligibility policy (#4904).
 *
 * Which devices an agent's ticket may list, and whether it needs remediation steps:
 * a device last seen too long ago, whose owner account is disabled, or that the
 * inventory reads unmanaged, is left off the ticket and stays a member of the case.
 * An agent's ticket with no device left, or with no step when steps are required, is
 * not opened and kept for a person. Every rule is off by default; a person's own
 * create is never refused. Part of the whole-profile form, as OrganizationTicketingSync.
 */
import { Input } from "@/components/ui/input";
import { SettingsField, SettingsFieldGrid, SettingsSwitchField, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { SettingsReadField, SettingsReadGrid } from "@/components/ui/settings-read-view";
import { useFormatter } from "@/i18n";
import { ASSET_AGE_DAYS_MAX, ASSET_AGE_DAYS_MIN, assetAgeDaysOf, type TicketingSync } from "@/lib/organization-profile";

/**
 * The info bubble of each rule, the same text in read and edit mode: what it is, a real
 * example, what uses it and what happens when it is off. @i18n-keys
 */
const POLICY_INFO = {
  max_age:
    "Devices an agent's ticket lists must have been seen by an inventory source within this many days. Example: 7 leaves off a laptop last seen 15 days ago; it stays on the case. Used by the CTEM case sync when an agent opens a ticket. Empty: no limit.",
  enabled_owner:
    "An agent's ticket leaves off a device whose primary user the identity inventory reads disabled. Example: a departed employee's laptop. A device whose owner status is not known stays on the ticket. Off: owners are not checked.",
  managed:
    "An agent's ticket leaves off a device the inventory reads unmanaged or personal. Example: a personal phone enrolled for mail only. A device whose management is not known stays on the ticket. Off: every device is listed.",
  steps:
    "An agent's ticket needs at least one remediation step, approved at Mobilize or given by the agent. Example: no step approved, the ticket is kept for a person instead of opened empty. Off: a ticket may carry no step.",
} as const;

interface Props {
  sync: TicketingSync;
  editing: boolean;
  set: (patch: Partial<TicketingSync>) => void;
  idPrefix: string;
}

export function OrganizationTicketingPolicy({ sync, editing, set, idPrefix }: Props) {
  const { t_i18n } = useFormatter();
  const info = (key: keyof typeof POLICY_INFO) => t_i18n(POLICY_INFO[key]);
  const onOff = (value: boolean) => t_i18n(value ? "On" : "Off");

  // The group title and its line, the same in read and edit mode (UX round 1 of #5034, B1).
  const heading = (
    <div className="space-y-1">
      <p className="content-base font-semibold text-default-primary">{t_i18n("Ticket eligibility")}</p>
      <p className="content-compact text-default-secondary">
        {t_i18n("Applies to the tickets agents open. A device left off stays on the case; a ticket with nothing to act on is kept for a person.")}
      </p>
    </div>
  );

  if (!editing) {
    return (
      // Spans the whole row of the card's read grid, so the group starts on its own row.
      <div className="space-y-4 pt-2 md:col-span-full" data-testid="settings.organization.ticketing-policy">
        {heading}
        <SettingsReadGrid>
          <SettingsReadField
            label={t_i18n("Devices seen within")}
            info={info("max_age")}
            value={sync.max_asset_age_days ? t_i18n("{count, plural, one {# day} other {# days}}", { count: sync.max_asset_age_days }) : t_i18n("No limit")}
          />
          <SettingsReadField label={t_i18n("Owner account enabled")} info={info("enabled_owner")} value={onOff(sync.require_enabled_owner)} />
          <SettingsReadField label={t_i18n("Managed devices only")} info={info("managed")} value={onOff(sync.require_managed)} />
          <SettingsReadField label={t_i18n("Remediation steps required")} info={info("steps")} value={onOff(sync.require_steps)} />
        </SettingsReadGrid>
      </div>
    );
  }

  const ageId = `${idPrefix}-max-asset-age`;
  return (
    <div className="space-y-4" data-testid="settings.organization.ticketing-policy">
      {heading}
      <SettingsFieldGrid>
        <SettingsField id={ageId} label={t_i18n("Devices seen within")} helper={t_i18n("In days. Empty: no limit.")} info={info("max_age")}>
          <Input
            id={ageId}
            type="number"
            inputMode="numeric"
            min={ASSET_AGE_DAYS_MIN}
            max={ASSET_AGE_DAYS_MAX}
            aria-labelledby={settingsFieldLabelId(ageId)}
            aria-describedby={settingsFieldHintId(ageId)}
            placeholder={t_i18n("No limit")}
            value={sync.max_asset_age_days ?? ""}
            onChange={(e) => set({ max_asset_age_days: assetAgeDaysOf(e.target.value) })}
          />
        </SettingsField>
      </SettingsFieldGrid>
      <SettingsSwitchField
        id={`${idPrefix}-require-enabled-owner`}
        label={t_i18n("Owner account enabled")}
        helper={t_i18n("Leave off a device whose primary user account is disabled.")}
        info={info("enabled_owner")}
        checked={sync.require_enabled_owner}
        onCheckedChange={(checked) => set({ require_enabled_owner: checked })}
      />
      <SettingsSwitchField
        id={`${idPrefix}-require-managed`}
        label={t_i18n("Managed devices only")}
        helper={t_i18n("Leave off a device the inventory reads unmanaged or personal.")}
        info={info("managed")}
        checked={sync.require_managed}
        onCheckedChange={(checked) => set({ require_managed: checked })}
      />
      <SettingsSwitchField
        id={`${idPrefix}-require-steps`}
        label={t_i18n("Remediation steps required")}
        helper={t_i18n("Keep for a person an agent's ticket with no remediation step.")}
        info={info("steps")}
        checked={sync.require_steps}
        onCheckedChange={(checked) => set({ require_steps: checked })}
      />
    </div>
  );
}
