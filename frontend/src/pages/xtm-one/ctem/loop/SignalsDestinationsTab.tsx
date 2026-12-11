// SPDX-License-Identifier: Apache-2.0

/**
 * The Destinations tab of the signals configuration (#4787): one card per module (OpenCRQ, OpenCTI, OpenAEV), live.
 *
 * Each card reads its state from `GET /exposure-findings/destination-modules`: Not connected (no connection to the
 * module), Not supported (the module answers it has no push for findings yet), Off, On or Paused. An administrator
 * enables a module through a dialog (the run-as user, the kinds the module accepts and the `finding_*` filters, a
 * Preview of what the next run would push and withdraw, then Enable), edits its filters, pauses or resumes it,
 * disables it (the findings XTM One pushed are withdrawn at the next run, confirmed first), and purges or restores a
 * source of it. A reader sees the cards without the controls.
 */
import { useState } from "react";
import { Checkbox } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { SettingsField, settingsFieldLabelId } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { ModuleRunAsField } from "@/components/module-run-as/ModuleRunAsField";
import {
  useDestinationModules,
  useEnableDestination,
  usePreviewDestination,
  usePurgeDestinationSource,
  useSwitchDestination,
  type DestinationFindingFilters,
  type DestinationModuleState,
  type DestinationModuleView,
  type DestinationPreview,
} from "@/hooks/api/useCtemSignalsApi";
import { useAuth } from "@/hooks/useAuth";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { CTEM_PRODUCT_INFO, INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { DESTINATION_MODULES, DESTINATION_PURPOSE, DESTINATION_STATE_LABEL, type DestinationModule } from "./signals-configuration";

const STATE_VARIANT: Record<DestinationModuleState, "outline" | "secondary" | "success" | "warning"> = {
  not_connected: "outline",
  not_supported: "outline",
  off: "secondary",
  on: "success",
  paused: "warning",
};
/** The finding kinds by name. @i18n-keys */
const KIND_LABEL = { vulnerability: "Vulnerabilities", code_flaw: "Code flaws" } as const;
const SEVERITIES = ["critical", "high", "medium", "low"] as const;
/** @i18n-keys */
const SEVERITY_LABEL = {
  critical: "Critical (severity)",
  high: "High (severity)",
  medium: "Medium (severity)",
  low: "Low (severity)",
} as const satisfies Record<(typeof SEVERITIES)[number], string>;

function moduleName(module: string): string {
  return CTEM_PRODUCT_INFO[module]?.name ?? INTEGRATION_PROVIDER_NAMES[module] ?? module;
}

function toggle(list: string[], value: string, on: boolean): string[] {
  return on ? [...new Set([...list, value])] : list.filter((v) => v !== value);
}

function EnableDialog({ view, onClose }: { view: DestinationModuleView; onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const name = moduleName(view.module);
  const [runAs, setRunAs] = useState(view.run_as_user_id ?? "");
  const [kinds, setKinds] = useState<string[]>(view.filters.finding_kinds ?? view.kinds);
  const [severities, setSeverities] = useState<string[]>(view.filters.finding_severities ?? []);
  const [kev, setKev] = useState(view.filters.finding_kev === true);
  const [minCvss, setMinCvss] = useState(view.filters.finding_min_cvss?.toString() ?? "");
  const [preview, setPreview] = useState<DestinationPreview | null>(null);
  const previewing = usePreviewDestination();
  const enabling = useEnableDestination();
  const cvss = minCvss.trim() === "" ? undefined : Number(minCvss);
  const cvssInvalid = cvss !== undefined && (Number.isNaN(cvss) || cvss < 0 || cvss > 10);

  const filters: DestinationFindingFilters = view.filterable
    ? {
        finding_kinds: kinds,
        ...(severities.length ? { finding_severities: severities } : {}),
        ...(kev ? { finding_kev: true } : {}),
        ...(cvss !== undefined && !cvssInvalid ? { finding_min_cvss: cvss } : {}),
      }
    : {};
  const changed = () => setPreview(null);
  const body = { module: view.module, run_as_user_id: runAs, filters };
  const ready = runAs !== "" && !cvssInvalid && (!view.filterable || kinds.length > 0);

  const runPreview = () =>
    previewing.mutate(body, {
      onSuccess: setPreview,
      onError: (err) => toast({ title: t_i18n("The preview could not run"), description: err.message, variant: "error" }),
    });
  const submit = () =>
    enabling.mutate(body, {
      onSuccess: () => {
        toast({ title: t_i18n("Findings push to {module} enabled", { module: name }), variant: "success" });
        onClose();
      },
      onError: (err) => toast({ title: t_i18n("The destination was not enabled"), description: err.message, variant: "error" }),
    });

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent size="lg" data-testid="ctem-destination-enable-dialog" data-module={view.module}>
        <DialogHeader>
          <DialogTitle>{t_i18n("Push findings to {module}", { module: name })}</DialogTitle>
          <DialogDescription>{t_i18n(DESTINATION_PURPOSE[view.module])}</DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-4">
          <ModuleRunAsField
            module={view.module}
            value={runAs}
            onChange={(id) => {
              setRunAs(id);
              changed();
            }}
          />
          {view.filterable ? (
            <>
              <SettingsField id="ctem-destination-kinds" label={t_i18n("Kinds of finding")} helper={t_i18n("Secrets never leave XTM One.")}>
                <div className="flex flex-wrap gap-4">
                  {view.kinds.map((kind) => (
                    <Checkbox
                      key={kind}
                      id={`ctem-destination-kind-${kind}`}
                      label={kind in KIND_LABEL ? t_i18n(KIND_LABEL[kind as keyof typeof KIND_LABEL]) : kind}
                      checked={kinds.includes(kind)}
                      onCheckedChange={(on) => {
                        setKinds((list) => toggle(list, kind, on === true));
                        changed();
                      }}
                    />
                  ))}
                </div>
              </SettingsField>
              <SettingsField id="ctem-destination-severities" label={t_i18n("Severity")} helper={t_i18n("None ticked: every severity.")}>
                <div className="flex flex-wrap gap-4">
                  {SEVERITIES.map((s) => (
                    <Checkbox
                      key={s}
                      id={`ctem-destination-severity-${s}`}
                      label={t_i18n(SEVERITY_LABEL[s])}
                      checked={severities.includes(s)}
                      onCheckedChange={(on) => {
                        setSeverities((list) => toggle(list, s, on === true));
                        changed();
                      }}
                    />
                  ))}
                </div>
              </SettingsField>
              <SettingsField
                id="ctem-destination-min-cvss"
                label={t_i18n("Minimum CVSS score")}
                helper={t_i18n("Empty: no minimum. From 0 to 10.")}
                error={cvssInvalid ? t_i18n("Enter a score from 0 to 10.") : undefined}
              >
                <Input
                  id="ctem-destination-min-cvss"
                  aria-labelledby={settingsFieldLabelId("ctem-destination-min-cvss")}
                  inputMode="decimal"
                  value={minCvss}
                  aria-invalid={cvssInvalid || undefined}
                  onChange={(e) => {
                    setMinCvss(e.target.value);
                    changed();
                  }}
                  className="max-w-40"
                />
              </SettingsField>
              <Checkbox
                id="ctem-destination-kev"
                label={t_i18n("Only the findings on the CISA KEV list")}
                checked={kev}
                onCheckedChange={(on) => {
                  setKev(on === true);
                  changed();
                }}
              />
            </>
          ) : (
            <p className="content-base text-default-secondary">
              {t_i18n("{module} receives the open vulnerabilities with a CVE on the assets of your inventory.", { module: name })}
            </p>
          )}
          {preview && (
            <p className="content-base" data-testid="ctem-destination-preview" data-state={preview.state}>
              {preview.state === "ok"
                ? t_i18n("The next run pushes {push, plural, one {# finding} other {# findings}} and withdraws {withdraw, plural, one {# finding} other {# findings}}.", {
                    push: preview.push,
                    withdraw: preview.withdraw,
                  })
                : preview.state === "not_supported"
                  ? t_i18n("Module does not support this push yet")
                  : preview.error}
            </p>
          )}
        </DialogBody>
        <DialogFooter className="flex flex-wrap justify-end gap-2">
          <Button variant="secondary" onClick={onClose}>
            {t_i18n("Cancel")}
          </Button>
          <Button variant="secondary" disabled={!ready || previewing.isPending} onClick={runPreview} data-testid="ctem-destination-preview-button">
            {t_i18n("Preview")}
          </Button>
          <Button disabled={!ready || enabling.isPending} onClick={submit} data-testid="ctem-destination-enable-submit">
            {view.state === "off" ? t_i18n("Enable") : t_i18n("Save")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function PurgedSources({ view }: { view: DestinationModuleView }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const purge = usePurgeDestinationSource();
  const [provider, setProvider] = useState("");
  const run = view.destination;
  if (!run) return null;
  const write = (p: string, restore: boolean) =>
    purge.mutate(
      { syncId: run.sync_id, provider: p, restore },
      {
        onSuccess: () => {
          setProvider("");
          toast({ title: restore ? t_i18n("Source restored") : t_i18n("Source purged"), variant: "success" });
        },
        onError: (err) => toast({ title: t_i18n("The destination was not changed"), description: err.message, variant: "error" }),
      },
    );
  return (
    <div className="space-y-2" data-testid="ctem-destination-purged">
      {run.purged_providers.length > 0 && (
        <ul className="space-y-1">
          {run.purged_providers.map((p) => (
            <li key={p} className="flex items-center justify-between gap-2 content-base">
              <span className="truncate">{t_i18n("{source} purged", { source: moduleName(p) })}</span>
              <Button size="sm" variant="secondary" onClick={() => write(p, true)} disabled={purge.isPending}>
                {t_i18n("Restore")}
              </Button>
            </li>
          ))}
        </ul>
      )}
      <div className="flex items-end gap-2">
        <SettingsField id={`ctem-destination-purge-${view.module}`} label={t_i18n("Purge a source")} helper={t_i18n("Its findings are withdrawn at the next run.")}>
          <Input
            id={`ctem-destination-purge-${view.module}`}
            aria-labelledby={settingsFieldLabelId(`ctem-destination-purge-${view.module}`)}
            value={provider} placeholder="tenable" onChange={(e) => setProvider(e.target.value)} />
        </SettingsField>
        <Button size="sm" variant="secondary" disabled={!provider.trim() || purge.isPending} onClick={() => write(provider.trim(), false)}>
          {t_i18n("Purge")}
        </Button>
      </div>
    </div>
  );
}

function DestinationCard({ module, view, admin }: { module: DestinationModule; view?: DestinationModuleView; admin: boolean }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const n = useNumberFormat();
  const [confirmDialog, confirm] = useConfirm();
  const [editing, setEditing] = useState(false);
  const switching = useSwitchDestination();
  const name = moduleName(module);
  const state = view?.state;
  const run = view?.destination;

  const act = async (action: "pause" | "resume" | "disable") => {
    if (action === "disable") {
      const ok = await confirm({
        title: t_i18n("Disable the push to {module}?", { module: name }),
        description: t_i18n("The findings XTM One pushed to {module} are withdrawn at the next run.", { module: name }),
        confirmLabel: t_i18n("Disable"),
        variant: "danger",
      });
      if (!ok) return;
    }
    switching.mutate(
      { module, action },
      { onError: (err) => toast({ title: t_i18n("The destination was not changed"), description: err.message, variant: "error" }) },
    );
  };

  return (
    <Card data-testid="ctem-signals-destination" data-module={module} data-state={state ?? "loading"} className="flex flex-col">
      {confirmDialog}
      <CardHeader className="flex flex-row items-center justify-between gap-3 space-y-0">
        <CardTitle className="flex min-w-0 items-center gap-2">
          <ProviderLogo provider={module} className="size-5 shrink-0" decorative />
          <span className="truncate">{name}</span>
        </CardTitle>
        {state && (
          <Badge variant={STATE_VARIANT[state]} data-testid="ctem-signals-destination-state">
            {t_i18n(DESTINATION_STATE_LABEL[state])}
          </Badge>
        )}
      </CardHeader>
      <CardContent className="flex flex-1 flex-col gap-3 content-base">
        <p className="text-default-secondary">{t_i18n(DESTINATION_PURPOSE[module])}</p>
        {state === "not_connected" && <p className="text-default-secondary">{t_i18n("Connect {module} in Integrations to push findings to it.", { module: name })}</p>}
        {state === "not_supported" && <p className="text-default-secondary">{t_i18n("Module does not support this push yet")}</p>}
        {run && (state === "on" || state === "paused") && (
          <dl className="grid grid-cols-3 gap-2" data-testid="ctem-destination-counts">
            <div>
              <dt className="content-compact text-default-secondary">{t_i18n("Pushed")}</dt>
              <dd>{n.count(run.pushed)}</dd>
            </div>
            <div>
              <dt className="content-compact text-default-secondary">{t_i18n("Withdrawn")}</dt>
              <dd>{n.count(run.withdrawn)}</dd>
            </div>
            <div>
              <dt className="content-compact text-default-secondary">{t_i18n("Rejected")}</dt>
              <dd>{n.count(run.rejected)}</dd>
            </div>
            <div className="col-span-3">
              <dt className="content-compact text-default-secondary">{t_i18n("Last good push")}</dt>
              <dd>{run.last_success_at ? <DateTimeCell value={run.last_success_at} /> : t_i18n("Never")}</dd>
            </div>
            {run.error && <p className="col-span-3 text-feedback-error-primary">{run.error}</p>}
          </dl>
        )}
        {admin && view && (state === "on" || state === "paused") && <PurgedSources view={view} />}
        {admin && view && (
          <div className="mt-auto flex flex-wrap justify-end gap-2">
            {state === "off" && (
              <Button size="sm" onClick={() => setEditing(true)} data-testid="ctem-destination-enable">
                {t_i18n("Enable")}
              </Button>
            )}
            {(state === "on" || state === "paused") && (
              <>
                <Button size="sm" variant="secondary" onClick={() => setEditing(true)}>
                  {t_i18n("Edit filters")}
                </Button>
                <Button size="sm" variant="secondary" disabled={switching.isPending} onClick={() => act(state === "on" ? "pause" : "resume")}>
                  {state === "on" ? t_i18n("Pause") : t_i18n("Resume")}
                </Button>
                <Button size="sm" variant="secondary" disabled={switching.isPending} onClick={() => act("disable")} data-testid="ctem-destination-disable">
                  {t_i18n("Disable")}
                </Button>
              </>
            )}
          </div>
        )}
      </CardContent>
      {editing && view && <EnableDialog view={view} onClose={() => setEditing(false)} />}
    </Card>
  );
}

export function SignalsDestinationsTab() {
  const { t_i18n } = useFormatter();
  const { isAdmin: admin } = useAuth();
  const { data, isError } = useDestinationModules(admin);
  const byModule = new Map((data?.modules ?? []).map((m) => [m.module, m]));
  return (
    // The @container makes @3xl:grid-cols-3 apply: three cards side by side at 1080 and 1728 (UX r1 B4 on #4670).
    <div className="@container space-y-3" data-testid="ctem-signals-destinations">
      <p className="content-base text-default-secondary">
        {t_i18n("Push the findings of your sources to the other modules of the XTM Platform. Every destination is off by default.")}
      </p>
      {isError && <p className="content-base text-feedback-error-primary">{t_i18n("The destinations could not be read.")}</p>}
      <div className="grid grid-cols-1 gap-4 @3xl:grid-cols-3">
        {DESTINATION_MODULES.map((m) => (
          <DestinationCard key={m} module={m} view={byModule.get(m)} admin={admin} />
        ))}
      </div>
    </div>
  );
}
