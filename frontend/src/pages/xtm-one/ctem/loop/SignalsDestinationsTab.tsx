// SPDX-License-Identifier: Apache-2.0

/**
 * The Destinations tab of the signals configuration (#4787): one card per module (OpenCRQ, OpenCTI, OpenAEV), live.
 *
 * Each card reads its state from `GET /exposure-findings/destination-modules`: Not connected (no connection to the
 * module), Not supported (the module answers it has no push for findings yet), Off, On or Paused. An administrator
 * enables a module through a dialog (the run-as user, the kinds the module accepts and the `finding_*` filters, a
 * Preview of what the next run would push and withdraw, then Enable), edits its filters, pauses or resumes it,
 * disables it (the findings XTM One pushed are withdrawn at the next run, confirmed first), purges or restores a
 * source of it, and runs it now with Sync now (#5058: queued for the next scheduler tick, the card read again until the
 * run lands and shows its counts). A reader sees the cards without the controls. The card itself is compact (#5267):
 * KPI tiles with the bars of the last runs, chips, the actions in its header and menu, a failed run behind a button.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import { Checkbox, Chip, Icon, Radio, RadioGroup, Spinner } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { OverflowMenu } from "@/components/ui/overflow-menu";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { Tip } from "@/components/ui/tooltip";
import { Input } from "@/components/ui/input";
import { MultiSelect } from "@/components/ui/multi-select";
import { SettingsField, settingsFieldLabelId } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { ModuleRunAsField } from "@/components/module-run-as/ModuleRunAsField";
import {
  useDestinationModules,
  useEnableDestination,
  useEveryCtemAddedSource,
  useOpenCtiDestinationMarkings,
  usePreviewDestination,
  useSwitchDestination,
  useSyncDestinationNow,
  type DestinationFindingFilters,
  type DestinationModuleState,
  type DestinationModuleView,
  type DestinationPreview,
} from "@/hooks/api/useCtemSignalsApi";
import { useCtemRights } from "@/hooks/useCtemRights";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useNow } from "@/hooks/useTick";
import { useFormatter } from "@/i18n";
import { formatList } from "@/lib/format-list";
import { formatTimeAgoLine } from "@/lib/relative-time";
import { PurgeSourceDialog, RunErrorDialog, SkippedBar, StatTile, failedRunLabel, series } from "./DestinationCardParts";
import { FINDING_SCOPES, SCOPE_LABEL, findingScope, moduleName, pushedInfo, zeroText, type FindingScope } from "./destination-labels";
import { DESTINATION_MODULES, DESTINATION_PURPOSE, DESTINATION_STATE_LABEL, type DestinationModule } from "./signals-configuration";
import { providerDisplayName } from "./signals-sources-model";

const STATE_VARIANT: Record<DestinationModuleState, "outline" | "secondary" | "success" | "warning" | "destructive"> = {
  not_connected: "outline",
  unreachable: "destructive",
  not_supported: "outline",
  off: "secondary",
  on: "success",
  paused: "warning",
};
/** The finding kinds by name. @i18n-keys */
const KIND_LABEL = {
  vulnerability: "Vulnerabilities",
  code_flaw: "Code flaws",
  misconfiguration: "Misconfigurations",
  exposure: "Exposures",
} as const;
/** @i18n-keys */
const SCOPE_DESCRIPTION = {
  all: "Every finding the filters select, with its asset when it has one, and the findings with no asset in the inventory.",
  inventory: "Only the findings on an asset of the inventory, whether or not they opened a case.",
  cases: "Only the findings on an asset of the inventory that passed the gates and opened a case.",
} as const satisfies Record<FindingScope, string>;
const SEVERITIES = ["critical", "high", "medium", "low"] as const;
/** @i18n-keys */
const SEVERITY_LABEL = {
  critical: "Critical (severity)",
  high: "High (severity)",
  medium: "Medium (severity)",
  low: "Low (severity)",
} as const satisfies Record<(typeof SEVERITIES)[number], string>;
function toggle(list: string[], value: string, on: boolean): string[] {
  return on ? [...new Set([...list, value])] : list.filter((v) => v !== value);
}

/**
 * A module that did not answer, said in the person's language with the fix (UX r1 B1/B2 on #4816): the named state in
 * the error token, a link to Integrations, and the module's own cause kept visible as a secondary line, never masked.
 */
function ModuleNoAnswer({
  module,
  cause,
  lastRun,
  onRetry,
  admin = true,
}: {
  module: string;
  cause: string;
  lastRun?: boolean;
  onRetry?: () => void;
  /** A CTEM viewer (#5130 UX r1 B1) reads the state alone: the fix in Integrations is an administrator's. */
  admin?: boolean;
}) {
  const { t_i18n } = useFormatter();
  const name = moduleName(module);
  const message = admin
    ? lastRun
      ? t_i18n("The last run to {module} failed: check its Base URL and token in Integrations.", { module: name })
      : t_i18n("{module} did not answer: check its Base URL and token in Integrations.", { module: name })
    : lastRun
      ? t_i18n("The last run to {module} failed.", { module: name })
      : t_i18n("{module} did not answer.", { module: name });
  return (
    <div className="space-y-1" data-testid="ctem-destination-no-answer" role="alert">
      <p className="content-base text-feedback-error-primary">{message}</p>
      {cause && <p className="content-compact break-words text-default-secondary">{cause}</p>}
      <div className="flex flex-wrap items-center gap-3 content-compact">
        {admin && (
          <Link to="/integrations" className="text-accent hover:underline">
            {t_i18n("Open Integrations")}
          </Link>
        )}
        {onRetry && (
          <Button size="sm" variant="secondary" onClick={onRetry}>
            {t_i18n("Retry")}
          </Button>
        )}
      </div>
    </div>
  );
}

function EnableDialog({ view, onClose }: { view: DestinationModuleView; onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const name = moduleName(view.module);
  const [runAs, setRunAs] = useState(view.run_as_user_id ?? "");
  // #5007: the sources whose findings this module receives (none chosen: every source), by display name; the providers of
  // the added sources, plus a saved one no longer added so it can be removed.
  const [providers, setProviders] = useState<string[]>((view.filters.finding_providers ?? []).map((p) => p.toLowerCase()));
  const addedSources = useEveryCtemAddedSource();
  // #5173: the providers the open findings layer holds, then the added sources and the saved ones, so a source whose
  // findings already reach the layer is never missing from the choices (listed alphabetically, like every picker). The
  // open count is the option's list detail only: the chip and the saved value name the source alone (UX r1 B1 of #5176).
  const layer = useDestinationModules().data?.layer_providers ?? {};
  const providerChoices = [...new Set([...Object.keys(layer), ...(addedSources.data ?? []).map((s) => s.provider.toLowerCase()), ...providers])];
  const providerOption = (p: string) => ({
    value: p,
    label: providerDisplayName(p),
    detail: typeof layer[p] === "number" ? t_i18n("{count, plural, one {# open finding} other {# open findings}}", { count: layer[p] }) : undefined,
  });
  const [kinds, setKinds] = useState<string[]>(view.filters.finding_kinds ?? view.kinds);
  const [severities, setSeverities] = useState<string[]>(view.filters.finding_severities ?? []);
  const [kev, setKev] = useState(view.filters.finding_kev === true);
  const [scope, setScope] = useState<FindingScope>(findingScope(view.filters.finding_scope));
  const [minCvss, setMinCvss] = useState(view.filters.finding_min_cvss?.toString() ?? "");
  const [markings, setMarkings] = useState<string[]>(view.filters.markings ?? []);
  const markingChoices = useOpenCtiDestinationMarkings(runAs, view.markings_choosable === true);
  // A marking is named by the label OpenCTI gives it, else the one saved with it, else a translated "not read": never
  // its raw STIX id (UX r1 B1 on #4961).
  const readMarkings = markingChoices.data?.markings ?? [];
  const savedLabels = Object.fromEntries((view.saved_markings ?? []).filter((m) => m.label).map((m) => [m.id, m.label]));
  const markingLabel = (id: string) => readMarkings.find((m) => m.id === id)?.label ?? savedLabels[id] ?? t_i18n("Marking not read");
  const [preview, setPreview] = useState<DestinationPreview | null>(null);
  const previewing = usePreviewDestination();
  const enabling = useEnableDestination();
  const cvss = minCvss.trim() === "" ? undefined : Number(minCvss);
  const cvssInvalid = cvss !== undefined && (Number.isNaN(cvss) || cvss < 0 || cvss > 10);

  const filters: DestinationFindingFilters = view.filterable
    ? {
        finding_kinds: kinds,
        ...(providers.length ? { finding_providers: providers } : {}),
        ...(severities.length ? { finding_severities: severities } : {}),
        ...(kev ? { finding_kev: true } : {}),
        finding_scope: scope,
        ...(cvss !== undefined && !cvssInvalid ? { finding_min_cvss: cvss } : {}),
        // Not edited here yet: kept as saved so a Save never wipes it (#5007).
        ...(view.filters.finding_min_epss !== undefined ? { finding_min_epss: view.filters.finding_min_epss } : {}),
        ...(view.markings_choosable && markings.length
          ? { markings, marking_labels: Object.fromEntries(markings.map((id) => [id, readMarkings.find((m) => m.id === id)?.label ?? savedLabels[id] ?? ""]).filter(([, label]) => label)) }
          : {}),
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
              <SettingsField id="ctem-destination-sources" label={t_i18n("Sources")} helper={t_i18n("None chosen: every source.")}>
                <MultiSelect
                  id="ctem-destination-sources"
                  options={providerChoices.map(providerOption)}
                  selected={providers}
                  onChange={(next) => {
                    setProviders(next);
                    changed();
                  }}
                  placeholder={t_i18n("Every source")}
                  searchPlaceholder={t_i18n("Search sources...")}
                  emptyOptionsLabel={addedSources.isFetching ? t_i18n("Reading the sources...") : t_i18n("No source added yet")}
                  noMatchLabel={t_i18n("No matching sources.")}
                />
              </SettingsField>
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
              {/* #5136 asset scope (Sam, 12 Dec 2026): one choice of three nested levels, replacing the cases-only box. */}
              <SettingsField id="ctem-destination-scope" label={t_i18n("Which findings")}>
                <RadioGroup
                  aria-labelledby={settingsFieldLabelId("ctem-destination-scope")}
                  value={scope}
                  onValueChange={(next) => {
                    setScope(findingScope(next));
                    changed();
                  }}
                  data-testid="ctem-destination-scope"
                >
                  {FINDING_SCOPES.map((s) => (
                    <Radio key={s} value={s} label={t_i18n(SCOPE_LABEL[s])} description={t_i18n(SCOPE_DESCRIPTION[s])} />
                  ))}
                </RadioGroup>
              </SettingsField>
              {view.markings_choosable && (
                <SettingsField
                  id="ctem-destination-markings"
                  label={t_i18n("Markings")}
                  helper={t_i18n("Set on every object pushed to {module}: systems, software, vulnerabilities and their relationships. None: unmarked.", { module: name })}
                >
                  <MultiSelect
                    id="ctem-destination-markings"
                    options={[
                      ...readMarkings.map((m) => ({ value: m.id, label: m.label })),
                      // A marking saved earlier that is not read (pending, failed, or no longer reached) stays visible by its name,
                      // so it can be removed.
                      ...markings.filter((id) => !readMarkings.some((m) => m.id === id)).map((id) => ({ value: id, label: markingLabel(id) })),
                    ]}
                    selected={markings}
                    onChange={(next) => {
                      setMarkings(next);
                      changed();
                    }}
                    disabled={runAs === ""}
                    placeholder={t_i18n("Choose markings")}
                    searchPlaceholder={t_i18n("Search markings...")}
                    emptyOptionsLabel={
                      markingChoices.isError
                        ? t_i18n("The markings could not be read from {module}.", { module: name })
                        : markingChoices.isFetching
                          ? t_i18n("Reading the markings from {module}...", { module: name })
                          : t_i18n("No markings available")
                    }
                    noMatchLabel={t_i18n("No matching markings.")}
                  />
                  {markingChoices.isFetching && !markingChoices.isError && (
                    <p className="content-compact text-default-secondary" data-testid="ctem-destination-markings-pending" role="status">
                      {t_i18n("Reading the markings from {module}...", { module: name })}
                    </p>
                  )}
                  {markingChoices.isError && (
                    <div data-testid="ctem-destination-markings-failed">
                      <ModuleNoAnswer module={view.module} cause={markingChoices.error?.message ?? ""} onRetry={() => void markingChoices.refetch()} />
                    </div>
                  )}
                </SettingsField>
              )}
            </>
          ) : (
            <p className="content-base text-default-secondary">
              {t_i18n("{module} receives the open vulnerabilities with a CVE on the assets of your inventory.", { module: name })}
            </p>
          )}
          {preview && (
            <div className="content-base" data-testid="ctem-destination-preview" data-state={preview.state}>
              {preview.state === "ok" ? (
                <p>
                  {t_i18n("The next run pushes {push, plural, one {# finding} other {# findings}} and withdraws {withdraw, plural, one {# finding} other {# findings}}.", {
                    push: preview.push,
                    withdraw: preview.withdraw,
                  })}
                </p>
              ) : preview.state === "not_supported" ? (
                <p className="text-default-secondary">{t_i18n("Module does not support this push yet")}</p>
              ) : (
                <ModuleNoAnswer module={view.module} cause={preview.error} onRetry={runPreview} />
              )}
            </div>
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

/** A fact of the card (scope, a source, a purged source) as a design system Chip; static, so never a tab stop. */
function FactChip({ label, testId }: { label: string; testId?: string }) {
  // The design system Chip names a cut label in its own Tooltip (cut at 250 px); no native title on top of it.
  return <Chip label={label} className="max-w-full" data-testid={testId} />;
}

/**
 * One destination card (#5267, Sam 13 Dec 2026): a header row (logo, name, state, the last run as a relative time with
 * the exact time in its tooltip, the actions), the last run's counts as KPI tiles with the bars of the last runs, the
 * skipped reasons as one stacked bar, the scope and the sources as chips, and one button for a failed run. No sentence
 * of explanation in the body; Purge a source and Pause, Resume, Disable live in the menu. Every module, one component.
 */
function DestinationCard({ module, view, admin, onRetry }: { module: DestinationModule; view?: DestinationModuleView; admin: boolean; onRetry: () => void }) {
  const { locale, t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const n = useNumberFormat();
  const now = useNow();
  const [confirmDialog, confirm] = useConfirm();
  const [editing, setEditing] = useState(false);
  const [purging, setPurging] = useState(false);
  const [showError, setShowError] = useState(false);
  const switching = useSwitchDestination();
  const syncing = useSyncDestinationNow();
  const name = moduleName(module);
  const state = view?.state;
  const run = view?.destination;
  const runStatus = view?.run_status ?? null;
  const live = state === "on" || state === "paused";
  const everRan = Boolean(run?.last_run_at);
  // #5062: the findings in scope that stayed home, by reason, largest first.
  const skipped = Object.entries(run?.skipped ?? {})
    .filter(([, count]) => count > 0)
    .sort((a, b) => b[1] - a[1]);
  const skippedTotal = skipped.reduce((sum, [, count]) => sum + count, 0);
  const history = run?.history ?? [];
  const sources = view?.filters.finding_providers ?? [];

  const syncNow = () =>
    // err.message is the server's detail (a 409 "paused: resume it first"), the global toast suppressed (UX r1 B2).
    syncing.mutate({ module }, { onError: (err) => toast({ title: t_i18n("The sync did not start"), description: err.message, variant: "error" }) });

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

  const lastRun = run?.last_run_at ? (
    <Tip content={<DateTimeCell value={run.last_run_at} />}>
      <span tabIndex={0} className="cursor-help whitespace-nowrap rounded-sm content-caption text-default-secondary focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-focus" data-testid="ctem-destination-last-run">
        {formatTimeAgoLine(intl, Date.parse(run.last_run_at), { line: (time) => t_i18n("Ran {time}", { time }), justNow: () => t_i18n("Ran just now"), fallback: run.last_run_at }, now)}
      </span>
    </Tip>
  ) : live ? (
    <span className="whitespace-nowrap content-caption text-default-secondary" data-testid="ctem-destination-last-run">
      {t_i18n("Never run")}
    </span>
  ) : null;

  return (
    <Card data-testid="ctem-signals-destination" data-module={module} data-state={state ?? "loading"} className="@container flex flex-col">
      {confirmDialog}
      {/* UX r1 B1 on #5279: the identity group wraps before it shrinks, so the name never collapses under the actions. */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-b border-elevation-subtle-soft px-4 py-3">
        <div className="flex min-w-48 flex-1 flex-wrap items-center gap-x-2 gap-y-1">
          <ProviderLogo provider={module} className="size-5 shrink-0" decorative />
          <h3 className="min-w-0 truncate title-xs">{name}</h3>
          {state && (
            <Badge variant={STATE_VARIANT[state]} className="shrink-0 whitespace-nowrap" data-testid="ctem-signals-destination-state">
              {t_i18n(DESTINATION_STATE_LABEL[state])}
            </Badge>
          )}
          {lastRun}
        </div>
        {admin && view && (
          <div className="flex shrink-0 items-center gap-1.5">
            {state === "off" && (
              <Button size="sm" onClick={() => setEditing(true)} data-testid="ctem-destination-enable">
                {t_i18n("Enable")}
              </Button>
            )}
            {live && (
              <>
                {state === "on" && (
                  <Tip content={t_i18n("Sync now")}>
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-7 w-7"
                      aria-label={t_i18n("Sync {name} now", { name })}
                      onClick={syncNow}
                      disabled={Boolean(runStatus) || syncing.isPending}
                      data-testid="ctem-destination-sync-now"
                    >
                      {syncing.isPending || runStatus ? <Spinner size="sm" tone="inherit" label={t_i18n("Sync running...")} /> : <Icon name="play" size={16} aria-hidden />}
                    </Button>
                  </Tip>
                )}
                <Button size="sm" variant="secondary" onClick={() => setEditing(true)}>
                  <span>{t_i18n("Edit filters")}</span>
                </Button>
                <OverflowMenu
                  label={t_i18n("Actions for {name}", { name })}
                  busy={switching.isPending}
                  items={[
                    state === "on"
                      ? { id: "pause", label: t_i18n("Pause"), glyph: "circle-stop", onSelect: () => void act("pause") }
                      : { id: "resume", label: t_i18n("Resume"), glyph: "circle-play", onSelect: () => void act("resume") },
                    ...(run ? [{ id: "purge", label: t_i18n("Purge a source..."), glyph: "eye-off" as const, onSelect: () => setPurging(true) }] : []),
                    { id: "disable", label: t_i18n("Disable"), glyph: "ban", destructive: true, separatorBefore: true, onSelect: () => void act("disable") },
                  ]}
                />
              </>
            )}
          </div>
        )}
      </div>
      <CardContent className="flex flex-1 flex-col gap-3 px-4 pb-4 pt-3 content-base">
        {(state === "off" || state === "not_connected" || state === "not_supported" || !state) && (
          <p className="content-compact text-default-secondary">{t_i18n(DESTINATION_PURPOSE[module])}</p>
        )}
        {state === "not_connected" && (
          <p className="content-compact text-default-secondary">
            {admin ? t_i18n("Connect {module} in Integrations to push findings to it.", { module: name }) : t_i18n("{module} is not connected.", { module: name })}
          </p>
        )}
        {state === "unreachable" && <ModuleNoAnswer module={module} cause={view?.unreachable_cause ?? ""} onRetry={onRetry} admin={admin} />}
        {state === "not_supported" && <p className="content-compact text-default-secondary">{t_i18n("Module does not support this push yet")}</p>}
        {run && live && !everRan && (
          <p className="content-compact text-default-secondary" data-testid="ctem-destination-never-run">
            {t_i18n("No run yet")}
          </p>
        )}
        {run && live && everRan && (
          <>
            {/* UX r1 B6 on #5279: one row of five from a 24rem card; the page grid keeps every card that wide. */}
            <div className="grid grid-cols-3 gap-2 @sm:grid-cols-5" data-testid="ctem-destination-counts">
              {/* Sam, 14 Dec 2026: each tile says what it counts and on which run; In scope is XTM One's side, never the module's. */}
              <StatTile
                label={t_i18n("Findings in scope")}
                value={typeof run.in_scope === "number" ? run.in_scope : null}
                info={t_i18n("Open findings XTM One holds that match the filters of this destination on the last run, before the rules of {module}. Not a count of what {module} holds.", { module: name })}
                testId="ctem-destination-in-scope"
              />
              <StatTile
                label={t_i18n("Findings pushed")}
                value={run.pushed}
                info={t_i18n(pushedInfo(module), { module: name })}
                history={series(history, "pushed")}
                testId="ctem-destination-pushed"
              />
              <StatTile
                label={t_i18n("Findings rejected")}
                value={run.rejected}
                info={t_i18n("Findings sent on the last run that {module} refused or did not record.", { module: name })}
                tone={run.rejected > 0 ? "error" : "neutral"}
                history={series(history, "rejected")}
                barTone="var(--color-feedback-error-primary)"
                testId="ctem-destination-rejected"
              />
              <StatTile
                label={t_i18n("Skipped findings")}
                value={skippedTotal}
                info={t_i18n("Findings in scope on the last run that were not sent to {module}, by reason in the bar below.", { module: name })}
                testId="ctem-destination-skipped-total"
              />
              <StatTile
                label={t_i18n("Findings withdrawn")}
                value={run.withdrawn}
                info={t_i18n("Findings removed from {module} on the last run: fixed, gone, outside the filters or purged.", { module: name })}
                history={series(history, "withdrawn")}
                barTone="var(--color-feedback-neutral-primary)"
                testId="ctem-destination-withdrawn"
              />
            </div>
            <SkippedBar skipped={skipped} />
            {run.interrupted_at && (
              // #5592: a run a restart cut keeps the counts of the last run that finished; one line says when, and the retry.
              <p className="content-compact text-default-secondary" data-testid="ctem-destination-interrupted">
                {run.retry_at
                  ? t_i18n("Interrupted at {time} by a restart, next try at {retry}.", {
                      time: intl.formatTime(run.interrupted_at, { timeStyle: "short" }),
                      retry: intl.formatTime(run.retry_at, { timeStyle: "short" }),
                    })
                  : t_i18n("Interrupted at {time} by a restart.", { time: intl.formatTime(run.interrupted_at, { timeStyle: "short" }) })}
              </p>
            )}
            {run.partial && (run.waiting ?? 0) > 0 && (
              // #5533 (Sam, 14 Dec 2026): a run cut by its time budget says what waits in one plain sentence, never a chip.
              // UX r1 B1/B2 on #5536: the count is compact with its exact value on hover; a block stored before #5533 (no count) says nothing.
              <p className="content-compact text-default-secondary" data-testid="ctem-destination-waiting" title={n.exactCount(run.waiting)}>
                {t_i18n("{count, plural, one {{waiting} finding waits} other {{waiting} findings wait}} for the next run; nothing is withdrawn until all are read.", {
                  count: run.waiting ?? 0,
                  waiting: n.count(run.waiting),
                })}
              </p>
            )}
            {!run.error && run.pushed === 0 && typeof run.matched === "number" && (
              <p
                className="content-compact text-default-secondary"
                data-testid="ctem-destination-nothing"
                title={run.matched >= 1000 ? n.exactCount(run.matched) : undefined}
              >
                {run.matched > 0
                  ? t_i18n("Nothing new: {count, plural, one {{matched} matching finding is} other {{matched} matching findings are}} already in {module}.", {
                      count: run.matched,
                      matched: n.count(run.matched),
                      module: name,
                    })
                  : skippedTotal > 0
                    ? t_i18n("Nothing pushed: every finding in scope was skipped, see the reasons above.")
                    : zeroText(run.zero, t_i18n, n.count, (items) => formatList(items, locale))}
              </p>
            )}
          </>
        )}
        {run && live && (
          <div className="mt-auto flex flex-wrap items-center gap-1.5">
            {/* UX r1 B3 on #5279: the design system Chip, as the Sources and Paths tabs draw it; none is a tab stop. */}
            <FactChip label={t_i18n(SCOPE_LABEL[findingScope(view?.filters.finding_scope)])} testId="ctem-destination-scope-level" />
            {sources.length > 0 ? (
              <span className="contents" data-testid="ctem-destination-sources">
                {sources.map((p) => (
                  <FactChip key={p} label={providerDisplayName(p)} />
                ))}
              </span>
            ) : (
              <FactChip label={t_i18n("Every source")} />
            )}
            {run.purged_providers.map((p) => (
              <FactChip key={`purged-${p}`} label={t_i18n("{source} purged", { source: providerDisplayName(p) })} testId="ctem-destination-purged-chip" />
            ))}
            {state === "on" && runStatus && (
              <span className="content-caption text-default-secondary" role="status" data-testid="ctem-destination-run-status">
                {runStatus === "running"
                  ? t_i18n("Sync running...")
                  : view?.waiting_for
                    ? t_i18n("Sync queued: waiting for the {module} run to finish.", { module: view.waiting_for })
                    : t_i18n("Sync queued: it starts within a minute.")}
              </span>
            )}
            {run.error && (
              // UX r1 B2 and A2 on #5279: never wider than the card (the label truncates, whole in its title), and not the destructive variant.
              <Button
                size="sm"
                variant="secondary"
                className="ml-auto min-w-0 max-w-full"
                title={failedRunLabel(run, t_i18n, n.count)}
                onClick={() => setShowError(true)}
                data-testid="ctem-destination-error-button"
              >
                <Icon name="triangle-alert" size={16} className="shrink-0 text-feedback-error-primary" aria-hidden />
                <span className="min-w-0 truncate">{failedRunLabel(run, t_i18n, n.count)}</span>
              </Button>
            )}
          </div>
        )}
      </CardContent>
      {editing && view && <EnableDialog view={view} onClose={() => setEditing(false)} />}
      {purging && view && <PurgeSourceDialog view={view} onClose={() => setPurging(false)} />}
      {showError && run && <RunErrorDialog module={module} run={run} admin={admin} onClose={() => setShowError(false)} />}
    </Card>
  );
}

export function SignalsDestinationsTab() {
  const { t_i18n } = useFormatter();
  // Every CTEM right reads the destinations (#5130); `admin` keeps the switches and settings an administrator's.
  const { configure: admin } = useCtemRights();
  const { data, isError, refetch } = useDestinationModules();
  const byModule = new Map((data?.modules ?? []).map((m) => [m.module, m]));
  return (
    // The @container drives the grid: three cards side by side from 72rem (1728), one full-width card per row below
    // (1080), so a card is never narrower than its row of five tiles (UX r1 B6 on #5279).
    <div className="@container space-y-3" data-testid="ctem-signals-destinations">
      <p className="content-base text-default-secondary">
        {t_i18n("Push the findings of your sources to the other modules of the XTM Platform. Every destination is off by default.")}
      </p>
      {isError && <p className="content-base text-feedback-error-primary">{t_i18n("The destinations could not be read.")}</p>}
      <div className="grid grid-cols-1 gap-4 @6xl:grid-cols-3">
        {DESTINATION_MODULES.map((m) => (
          <DestinationCard key={m} module={m} view={byModule.get(m)} admin={admin} onRetry={() => void refetch()} />
        ))}
      </div>
    </div>
  );
}
