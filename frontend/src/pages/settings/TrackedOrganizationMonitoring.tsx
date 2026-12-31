// SPDX-License-Identifier: Apache-2.0

/**
 * The monitoring of the tracked organizations on their list and in their window (#7464): the switch with its real
 * state, the volume it would bring, the primary assets that depend on the organization, and the bulk change. The
 * switch is a field of the form: it is saved with it, like every other field of the window.
 */
import { type ReactNode, useId } from "react";
import { Chip, Link, Spinner } from "@filigran/design-system";
import { Link as RouterLink } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { IN_APP_LINK_CLASS } from "@/components/ui/in-app-link";
import { MultiSelect } from "@/components/ui/multi-select";
import { SettingsCard, SettingsField, settingsFieldHintId, SettingsSwitchField } from "@/components/ui/settings-form";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useOrganizationContext } from "@/hooks/api/useOrganizationContextApi";
import { type MonitoringDetail, type MonitoringStatus, type Organization, useMonitoringPreview, useSwitchMonitoring } from "@/hooks/api/useOrganizationsApi";
import { useFormatter } from "@/i18n";
import { formatCount } from "@/lib/number-format";
import { platformSourceFixRoute } from "@/pages/xtm-one/ctem/loop/platform-sources";

import { MONITORING_STATE_LABEL, MONITORING_STATE_TONE, monitoringReason, previewText, REQUIREMENT_FIX_LABEL, requirementText } from "./tracked-organization-monitoring";

/** The state as a chip; what is wrong with it is one hover or focus away, never a bare status. */
export function MonitoringChip({ status }: { status: MonitoringStatus }) {
  const { t_i18n } = useFormatter();
  const reason = monitoringReason(status, t_i18n);
  const chip = (
    <Chip
      label={t_i18n(MONITORING_STATE_LABEL[status.state])}
      severity={MONITORING_STATE_TONE[status.state]}
      className="shrink-0"
      data-testid="settings.organizations.monitoring-state"
      data-state={status.state}
    />
  );
  return reason ? (
    <Tip content={reason}>
      <span tabIndex={0} aria-label={`${t_i18n(MONITORING_STATE_LABEL[status.state])}: ${reason}`}>
        {chip}
      </span>
    </Tip>
  ) : (
    chip
  );
}

/** How many reports and incidents named the organization lately, or that OpenCTI could not count them. */
function Volume({ organizationId, enabled }: { organizationId: string; enabled: boolean }) {
  const { t_i18n, locale } = useFormatter();
  const preview = useMonitoringPreview(organizationId, enabled);
  if (!enabled) return null;
  if (preview.isError) return <span className="text-feedback-error-primary">{t_i18n("OpenCTI could not count the reports and incidents that name it.")}</span>;
  if (!preview.data)
    return (
      <span className="inline-flex items-center gap-1.5 text-default-secondary">
        <Spinner size="sm" tone="inherit" /> {t_i18n("Counting in OpenCTI...")}
      </span>
    );
  return <span data-testid="settings.organizations.monitoring-preview">{previewText(preview.data, locale, t_i18n)}</span>;
}

/** The Monitoring card of the window: the switch, what it needs, what it would bring, and its state read in OpenCTI. */
export function MonitoringCard({
  organization,
  detail,
  failed,
  linkedId,
  checked,
  onChange,
  onPickOrganization,
}: {
  organization: Organization | undefined;
  detail: MonitoringDetail | undefined;
  failed: boolean;
  /** The OpenCTI organization chosen in the form, saved or not. */
  linkedId: string | null;
  checked: boolean;
  onChange: (on: boolean) => void;
  onPickOrganization: () => void;
}) {
  const { t_i18n } = useFormatter();
  const switchId = useId();
  const card = (children: ReactNode) => (
    <SettingsCard
      title={t_i18n("Monitoring")}
      description={t_i18n("Watches in OpenCTI the reports and incidents that name this organization, and records each one as an exposure event.")}
    >
      <div className="space-y-2 content-compact">{children}</div>
    </SettingsCard>
  );
  if (!organization) return card(<p className="text-default-secondary">{t_i18n("Create the organization first, then open it to turn on its monitoring.")}</p>);
  if (failed) return card(<p className="text-feedback-error-primary">{t_i18n("The state of the monitoring could not be read. Close this window and open it again.")}</p>);
  if (!detail)
    return card(
      <p className="inline-flex items-center gap-1.5 text-default-secondary">
        <Spinner size="sm" tone="inherit" /> {t_i18n("Checking in OpenCTI...")}
      </p>,
    );
  // The link is a field of this form: what is chosen now decides, not what was saved.
  const platform = detail.blocked_by === "not_linked" ? null : detail.blocked_by;
  const blocked = platform ?? (linkedId ? null : "not_linked");
  const linkSaved = linkedId === organization.opencti_organization_id;
  const reason = monitoringReason(detail, t_i18n);
  const fixRoute = detail.state === "error" ? platformSourceFixRoute(detail) : null;
  const fixLabel = platform && platform in REQUIREMENT_FIX_LABEL ? REQUIREMENT_FIX_LABEL[platform as keyof typeof REQUIREMENT_FIX_LABEL] : null;
  return card(
    <>
      <SettingsSwitchField id={switchId} label={t_i18n("Monitor this organization")} checked={checked} disabled={!!blocked && !checked} onCheckedChange={onChange} />
      {blocked && (
        <p data-testid="settings.organizations.monitoring-blocked">
          {requirementText(blocked, t_i18n)}{" "}
          {blocked === "not_linked" ? (
            <Link asChild size="compact" className={IN_APP_LINK_CLASS}>
              <button type="button" className="cursor-pointer" onClick={onPickOrganization}>
                {t_i18n("Choose its OpenCTI organization")}
              </button>
            </Link>
          ) : (
            fixLabel &&
            detail.blocked_fix_route && (
              <Link asChild size="compact" className={IN_APP_LINK_CLASS}>
                <RouterLink to={detail.blocked_fix_route}>{t_i18n(fixLabel)}</RouterLink>
              </Link>
            )
          )}
        </p>
      )}
      {!blocked && detail.monitoring !== "on" && (
        <p>
          {linkSaved ? <Volume organizationId={organization.id} enabled /> : <span className="text-default-secondary">{t_i18n("Save the new OpenCTI organization to see how many reports and incidents name it.")}</span>}
        </p>
      )}
      {(detail.monitoring === "on" || detail.state === "error") && (
        <p className="flex flex-wrap items-center gap-2" role="status">
          <Chip
            label={t_i18n(MONITORING_STATE_LABEL[detail.state])}
            severity={MONITORING_STATE_TONE[detail.state]}
            className="shrink-0"
            data-testid="settings.organizations.monitoring-detail-state"
            data-state={detail.state}
          />
          {detail.state === "connected" && <span className="text-default-secondary">{t_i18n("The trigger was just read in OpenCTI and watches this organization.")}</span>}
          {detail.state === "error" && <span className="text-feedback-error-primary">{reason}</span>}
          {/* The other pages a fix names are this one: turning the switch off and on is done here. */}
          {fixRoute === "/integrations" && (
            <Link asChild size="compact" className={IN_APP_LINK_CLASS}>
              <RouterLink to={fixRoute}>{t_i18n("Open integrations")}</RouterLink>
            </Link>
          )}
        </p>
      )}
    </>,
  );
}

/** The primary assets that depend on the organization: what decides whether an event about it opens a case. */
export function PrimaryAssetsField({
  detail,
  failed,
  value,
  onChange,
}: {
  detail: MonitoringDetail | undefined;
  failed: boolean;
  value: string[];
  onChange: (names: string[]) => void;
}) {
  const { t_i18n, locale } = useFormatter();
  const id = useId();
  const context = useOrganizationContext();
  const names = (context.data?.profile?.primary_assets ?? []).map((asset) => asset.name).filter(Boolean);
  const gone = detail?.unknown_primary_assets ?? [];
  const label = t_i18n("Primary assets that depend on it");
  const options = [...new Set([...names, ...value])].map((name) => ({ value: name, label: name, detail: gone.includes(name) ? t_i18n("No longer in the inventory") : undefined }));
  return (
    <SettingsField
      id={id}
      wide
      label={label}
      helper={
        detail && detail.held_events > 0 && detail.primary_assets.length > 0
          ? t_i18n(
              "{count, plural, one {{shown} past event about it is still on the watchlist and is being decided again.} other {{shown} past events about it are still on the watchlist and are being decided again, a few at a time.}}",
              { count: detail.held_events, shown: formatCount(locale, detail.held_events) },
            )
          : detail && detail.held_events > 0
          ? t_i18n(
              "{count, plural, one {{shown} past event about it waits on the watchlist because no primary asset is linked.} other {{shown} past events about it wait on the watchlist because no primary asset is linked.}} Linking one decides them again, a few at a time.",
              { count: detail.held_events, shown: formatCount(locale, detail.held_events) },
            )
          : t_i18n("An event about this organization opens a case only when a primary asset depends on it. With none, it stays on the watchlist.")
      }
      info={t_i18n("The primary assets of your organization that would be hit if this one were breached. Example: Secrets vault for a password manager. The case takes their criticality.")}
      error={failed ? t_i18n("The linked primary assets could not be read. Close this window and open it again.") : undefined}
    >
      <MultiSelect
        id={id}
        aria-label={label}
        aria-describedby={settingsFieldHintId(id)}
        options={options}
        selected={value}
        onChange={onChange}
        disabled={!detail}
        placeholder={t_i18n("Choose primary assets...")}
        searchPlaceholder={t_i18n("Search primary assets...")}
        emptyOptionsLabel={t_i18n("No primary asset in the inventory yet")}
        noMatchLabel={t_i18n("No primary asset matches")}
      />
    </SettingsField>
  );
}

/** Turn the monitoring of several organizations on or off: what each would bring, then what happened to each. */
export function BulkMonitoringDialog({
  organizations,
  statuses,
  monitoring,
  onClose,
}: {
  organizations: readonly Organization[];
  statuses: ReadonlyMap<string, MonitoringStatus>;
  monitoring: "on" | "off";
  onClose: () => void;
}) {
  const { t_i18n } = useFormatter();
  const change = useSwitchMonitoring();
  const results = change.data;
  const on = monitoring === "on";
  const changed = results?.filter((r) => !r.refused && r.state === (on ? "connected" : "off")).length ?? 0;
  const possible = organizations.filter((o) => !on || !statuses.get(o.id)?.blocked_by);
  const heading = on
    ? t_i18n("Turn on the monitoring of {count, plural, one {# organization} other {# organizations}}?", { count: organizations.length })
    : t_i18n("Turn off the monitoring of {count, plural, one {# organization} other {# organizations}}?", { count: organizations.length });
  const done = on
    ? t_i18n("{changed} of {count, plural, one {# organization is} other {# organizations are}} now monitored", { changed, count: organizations.length })
    : t_i18n("{changed} of {count, plural, one {# organization is} other {# organizations are}} no longer monitored", { changed, count: organizations.length });
  return (
    <Dialog open onOpenChange={(open) => !open && !change.isPending && onClose()}>
      <DialogContent size="md">
        <DialogHeader>
          <DialogTitle>{results ? done : heading}</DialogTitle>
          <DialogDescription>
            {on
              ? t_i18n("Watches in OpenCTI the reports and incidents that name them, and records each one as an exposure event.")
              : t_i18n("OpenCTI stops sending the reports and incidents that name them. The events already recorded are kept.")}
          </DialogDescription>
        </DialogHeader>
        <DialogBody className="-m-1 p-1">
          <ul className="content-compact" data-testid="settings.organizations.bulk-monitoring">
            {organizations.map((o) => {
              const result = results?.find((r) => r.organization_id === o.id);
              const missing = result ? result.refused : on ? statuses.get(o.id)?.blocked_by : null;
              const reason = missing ? requirementText(missing, t_i18n) : result ? monitoringReason(result, t_i18n) : "";
              return (
                <li key={o.id} className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-4 gap-y-1 py-2 [&+&]:border-t [&+&]:border-elevation-subtle-soft">
                  <TruncatedText text={o.name} className="font-medium" />
                  {result && <Chip label={t_i18n(MONITORING_STATE_LABEL[result.state])} severity={MONITORING_STATE_TONE[result.state]} className="shrink-0" />}
                  {reason ? <span className="col-span-2">{reason}</span> : on && !result && <span className="col-span-2"><Volume organizationId={o.id} enabled={!change.isPending} /></span>}
                </li>
              );
            })}
          </ul>
          {change.isError && <p className="mt-2 content-compact text-feedback-error-primary">{t_i18n("The monitoring was not changed. {detail}", { detail: change.error.message })}</p>}
        </DialogBody>
        <DialogFooter>
          {results ? (
            <Button onClick={onClose}>{t_i18n("Close")}</Button>
          ) : (
            <>
              <Button variant="secondary" onClick={onClose} disabled={change.isPending}>
                {t_i18n("Cancel")}
              </Button>
              <Button
                className="gap-1.5"
                disabled={possible.length === 0 || change.isPending}
                aria-busy={change.isPending || undefined}
                onClick={() => change.mutate({ organization_ids: organizations.map((o) => o.id), monitoring })}
              >
                {change.isPending && <Spinner size="sm" tone="inherit" />}
                {on ? t_i18n("Turn on") : t_i18n("Turn off")}
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
