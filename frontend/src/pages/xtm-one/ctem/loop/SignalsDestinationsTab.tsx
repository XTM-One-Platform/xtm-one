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
 * run lands and shows its counts). A reader sees the cards without the controls.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import { Checkbox, Icon, Radio, RadioGroup, Spinner } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { OverflowMenu } from "@/components/ui/overflow-menu";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { Tip } from "@/components/ui/tooltip";
import { SearchableSelect } from "@/components/ui/searchable-select";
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
  usePurgeDestinationSource,
  useSwitchDestination,
  useSyncDestinationNow,
  type DestinationFindingFilters,
  type DestinationModuleState,
  type DestinationModuleView,
  type DestinationPreview,
  type DestinationZero,
} from "@/hooks/api/useCtemSignalsApi";
import { useCtemRights } from "@/hooks/useCtemRights";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { CTEM_PRODUCT_INFO, INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { formatList } from "@/lib/format-list";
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
/**
 * The asset scope of a findings push (#5136, Sam 12 Dec 2026): three nested levels, each a subset of the one above.
 * The default is the inventory level, the findings on the assets of the inventory whether or not they opened a case.
 */
const FINDING_SCOPES = ["all", "inventory", "cases"] as const;
type FindingScope = (typeof FINDING_SCOPES)[number];
/** @i18n-keys */
const SCOPE_LABEL = {
  all: "All findings",
  inventory: "Findings on the assets of the inventory",
  cases: "Findings on the assets of the inventory that opened a case",
} as const satisfies Record<FindingScope, string>;
/** @i18n-keys */
const SCOPE_DESCRIPTION = {
  all: "Every finding the filters select, with its asset when it has one, and the findings with no asset in the inventory.",
  inventory: "Only the findings on an asset of the inventory, whether or not they opened a case.",
  cases: "Only the findings on an asset of the inventory that passed the gates and opened a case.",
} as const satisfies Record<FindingScope, string>;

function findingScope(raw: string | undefined): FindingScope {
  return (FINDING_SCOPES as readonly string[]).includes(raw ?? "") ? (raw as FindingScope) : "inventory";
}
const SEVERITIES = ["critical", "high", "medium", "low"] as const;
/** @i18n-keys */
const SEVERITY_LABEL = {
  critical: "Critical (severity)",
  high: "High (severity)",
  medium: "Medium (severity)",
  low: "Low (severity)",
} as const satisfies Record<(typeof SEVERITIES)[number], string>;
/**
 * Why a finding in scope stayed home, by the reason the run counted (#5062, `skipped` of the destination's last run):
 * the card lists each with its count, so a run that pushed 0 says why. A reason not named here reads "Other reason".
 * @i18n-keys
 */
const SKIP_REASON_LABEL = {
  not_on_inventory: "Not on an asset of the inventory",
  not_a_case: "Did not open a case",
  asset_not_pushed: "Asset not pushed by this sync",
  asset_unresolved: "Asset not found in the module",
  asset_ambiguous: "Asset matches several in the module",
  asset_without_identity: "Asset without an identifier",
  no_cve: "No CVE, not accepted by the module",
  kind_not_supported: "Kind of finding not supported",
} as const;

/** The filters a zero names, in the order the run applied them (#5136, `zero.removed_by` of the last run). @i18n-keys */
const ZERO_STEP_LABEL = {
  provider: "Sources",
  kind: "Kinds of finding",
  severity: "Severity",
  kev: "CISA KEV list",
  cvss: "Minimum CVSS score",
  epss: "Minimum EPSS score",
} as const;

/**
 * Why a run found nothing (#5136): an empty findings layer says no source wrote a finding yet; else the filter that
 * removed the most is named with its count, so the fix is in reach.
 */
function zeroText(
  zero: DestinationZero | null | undefined,
  t_i18n: (key: string, values?: Record<string, string | number>) => string,
  count: (value: number) => string,
  list: (items: string[]) => string,
): string {
  if (!zero || typeof zero.layer_open !== "number") return t_i18n("Nothing found: no open finding matches the filters on the pushed assets.");
  if (zero.layer_open === 0) return t_i18n("Nothing found: no source has written an open finding yet. Check the source syncs in Inventory sources.");
  const step = zero.biggest && zero.biggest in ZERO_STEP_LABEL ? (zero.biggest as keyof typeof ZERO_STEP_LABEL) : null;
  if (!step) return t_i18n("Nothing found: no open finding matches the filters on the pushed assets.");
  // #5173: the Sources filter names the providers it left out with their open findings, so the one to add is in reach.
  const left = Object.entries(zero.removed_providers ?? {}).filter(([, value]) => value > 0);
  if (step === "provider" && left.length > 0) {
    return t_i18n("Nothing found: {count, plural, one {# open finding} other {# open findings}}, the filter Sources left out {sources}.", {
      count: zero.layer_open,
      sources: list(left.map(([p, value]) => t_i18n("{source} ({count})", { source: providerDisplayName(p), count: count(value) }))),
    });
  }
  return t_i18n("Nothing found: {count, plural, one {# open finding} other {# open findings}}, the filter {filter} removed {removed} of them.", {
    count: zero.layer_open,
    filter: t_i18n(ZERO_STEP_LABEL[step]),
    removed: count(zero.removed_by?.[step] ?? 0),
  });
}

function skipReasonLabel(reason: string): string {
  return reason in SKIP_REASON_LABEL ? SKIP_REASON_LABEL[reason as keyof typeof SKIP_REASON_LABEL] : "Other reason";
}

function moduleName(module: string): string {
  return CTEM_PRODUCT_INFO[module]?.name ?? INTEGRATION_PROVIDER_NAMES[module] ?? module;
}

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

function PurgedSources({ view }: { view: DestinationModuleView }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const purge = usePurgeDestinationSource();
  const sources = useEveryCtemAddedSource();
  const [provider, setProvider] = useState("");
  const run = view.destination;
  if (!run) return null;
  // The sources this module receives, by display name (UX r1 B3 on #4816): the providers of the added sources, less those
  // already purged; never a free-text provider key.
  const purged = new Set(run.purged_providers.map((p) => p.toLowerCase()));
  const choices = [...new Set((sources.data ?? []).map((s) => s.provider.toLowerCase()))]
    .filter((p) => !purged.has(p));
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
    // @container: at 1080 the card is too narrow for the picker and Purge side by side in es (placeholder 109/102 px,
    // #4816 round 2 self-check), so the picker takes the full width and Purge sits under it, right-aligned.
    <div className="@container space-y-2" data-testid="ctem-destination-purged">
      {run.purged_providers.length > 0 && (
        <ul className="space-y-1">
          {run.purged_providers.map((p) => (
            <li key={p} className="flex items-center justify-between gap-2 content-base">
              <span className="truncate">{t_i18n("{source} purged", { source: providerDisplayName(p) })}</span>
              <Button size="sm" variant="secondary" onClick={() => write(p, true)} disabled={purge.isPending}>
                {t_i18n("Restore")}
              </Button>
            </li>
          ))}
        </ul>
      )}
      {choices.length > 0 && (
        <SettingsField id={`ctem-destination-purge-${view.module}`} label={t_i18n("Purge a source")} helper={t_i18n("Its findings are withdrawn at the next run.")}>
          <div className="flex flex-col gap-2 @xs:flex-row @xs:items-center">
            <SearchableSelect
              id={`ctem-destination-purge-${view.module}`}
              aria-labelledby={settingsFieldLabelId(`ctem-destination-purge-${view.module}`)}
              className="min-w-0 flex-1"
              searchable="auto"
              value={provider}
              onValueChange={setProvider}
              placeholder={t_i18n("Choose a source")}
              options={choices.map((p) => ({ value: p, label: providerDisplayName(p) }))}
            />
            <Button size="sm" variant="secondary" className="self-end @xs:self-auto" disabled={!provider || purge.isPending} onClick={() => write(provider, false)}>
              {t_i18n("Purge")}
            </Button>
          </div>
        </SettingsField>
      )}
    </div>
  );
}

function DestinationCard({ module, view, admin, onRetry }: { module: DestinationModule; view?: DestinationModuleView; admin: boolean; onRetry: () => void }) {
  const { locale, t_i18n } = useFormatter();
  const { toast } = useToast();
  const n = useNumberFormat();
  const [confirmDialog, confirm] = useConfirm();
  const [editing, setEditing] = useState(false);
  const switching = useSwitchDestination();
  const syncing = useSyncDestinationNow();
  const name = moduleName(module);
  const state = view?.state;
  const run = view?.destination;
  const runStatus = view?.run_status ?? null;
  // #5062: the findings in scope that stayed home, by reason, largest first.
  const skipped = Object.entries(run?.skipped ?? {})
    .filter(([, count]) => count > 0)
    .sort((a, b) => b[1] - a[1]);
  const skippedTotal = skipped.reduce((sum, [, count]) => sum + count, 0);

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
        {state === "not_connected" && (
          <p className="text-default-secondary">
            {admin ? t_i18n("Connect {module} in Integrations to push findings to it.", { module: name }) : t_i18n("{module} is not connected.", { module: name })}
          </p>
        )}
        {state === "unreachable" && <ModuleNoAnswer module={module} cause={view?.unreachable_cause ?? ""} onRetry={onRetry} admin={admin} />}
        {state === "not_supported" && <p className="text-default-secondary">{t_i18n("Module does not support this push yet")}</p>}
        {run && (state === "on" || state === "paused") && (
          <dl className="grid grid-cols-2 gap-2" data-testid="ctem-destination-counts">
            {/* Matched is always a cell ("Never" before the first run), so the four counts stay 2 by 2 (UX r1 B4 on #5061). */}
            <div data-testid="ctem-destination-matched">
              <dt className="content-compact text-default-secondary">{t_i18n("Findings matched")}</dt>
              <dd>{typeof run.matched === "number" ? n.count(run.matched) : t_i18n("Never")}</dd>
            </div>
            <div>
              <dt className="content-compact text-default-secondary">{t_i18n("Findings pushed")}</dt>
              <dd>{n.count(run.pushed)}</dd>
            </div>
            <div>
              <dt className="content-compact text-default-secondary">{t_i18n("Findings withdrawn")}</dt>
              <dd>{n.count(run.withdrawn)}</dd>
            </div>
            <div>
              <dt className="content-compact text-default-secondary">{t_i18n("Findings rejected")}</dt>
              <dd>{n.count(run.rejected)}</dd>
            </div>
            <div className="col-span-2" data-testid="ctem-destination-last-run">
              <dt className="content-compact text-default-secondary">{t_i18n("Last run")}</dt>
              <dd>{run.last_run_at ? <DateTimeCell value={run.last_run_at} /> : t_i18n("Never")}</dd>
            </div>
            <div className="col-span-2">
              <dt className="content-compact text-default-secondary">{t_i18n("Last good push")}</dt>
              <dd>{run.last_success_at ? <DateTimeCell value={run.last_success_at} /> : t_i18n("Never")}</dd>
            </div>
            {typeof run.in_scope === "number" && (
              <div className="col-span-2" data-testid="ctem-destination-in-scope">
                <dt className="content-compact text-default-secondary">{t_i18n("Findings in scope")}</dt>
                <dd>{n.count(run.in_scope)}</dd>
              </div>
            )}
            {skippedTotal > 0 && (
              <div className="col-span-2" data-testid="ctem-destination-skipped">
                <dt className="content-compact text-default-secondary">{t_i18n("Findings skipped, by reason")}</dt>
                <dd>
                  <ul className="flex flex-col gap-0.5">
                    {skipped.map(([reason, count]) => (
                      <li key={reason} className="flex items-baseline justify-between gap-3" data-reason={reason}>
                        <span className="min-w-0 break-words">{t_i18n(skipReasonLabel(reason))}</span>
                        <span className="shrink-0 tabular-nums">{n.count(count)}</span>
                      </li>
                    ))}
                  </ul>
                </dd>
              </div>
            )}
            <div className="col-span-2" data-testid="ctem-destination-scope-level">
              <dt className="content-compact text-default-secondary">{t_i18n("Which findings")}</dt>
              <dd className="break-words">{t_i18n(SCOPE_LABEL[findingScope(view?.filters.finding_scope)])}</dd>
            </div>
            {(view?.filters.finding_providers?.length ?? 0) > 0 && (
              <div className="col-span-2" data-testid="ctem-destination-sources">
                <dt className="content-compact text-default-secondary">{t_i18n("Sources")}</dt>
                <dd className="break-words">{formatList((view?.filters.finding_providers ?? []).map(providerDisplayName), locale)}</dd>
              </div>
            )}
            {!run.error && run.pushed === 0 && typeof run.matched === "number" && (
              <p className="col-span-2 content-compact text-default-secondary" data-testid="ctem-destination-nothing">
                {run.matched > 0
                  ? t_i18n("Nothing new: {count, plural, one {# matching finding is} other {# matching findings are}} already in {module}.", { count: run.matched, module: name })
                  : skippedTotal > 0
                    ? t_i18n("Nothing pushed: every finding in scope was skipped, see the reasons above.")
                    : zeroText(run.zero, t_i18n, n.count, (items) => formatList(items, locale))}
              </p>
            )}
            {run.partial && (
              <p className="col-span-2 content-compact text-default-secondary" data-testid="ctem-destination-partial">
                {t_i18n("The last run read only part of the findings, so it withdrew nothing.")}
              </p>
            )}
            {run.error && (
              <div className="col-span-2">
                <ModuleNoAnswer module={module} cause={run.error} lastRun admin={admin} />
              </div>
            )}
          </dl>
        )}
        {state === "on" && runStatus && (
          <p className="content-compact text-default-secondary" role="status" data-testid="ctem-destination-run-status">
            {runStatus === "running" ? t_i18n("Sync running...") : t_i18n("Sync queued: it starts within a minute.")}
          </p>
        )}
        {admin && view && (state === "on" || state === "paused") && <PurgedSources view={view} />}
        {admin && view && (
          <div className="mt-auto flex flex-wrap items-center justify-end gap-2">
            {state === "off" && (
              <Button size="sm" onClick={() => setEditing(true)} data-testid="ctem-destination-enable">
                {t_i18n("Enable")}
              </Button>
            )}
            {(state === "on" || state === "paused") && (
              // One row at 1080 and 1728 in every locale (UX r1 B4 on #4816, B3 on #5061): Sync now as an icon button
              // with its tooltip (the Run now of Settings > Organization > Sources syncs), Edit filters as the button,
              // Pause or Resume and Disable in the shared OverflowMenu, as on the Sources rows.
              <>
                {state === "on" && (
                  <Tip content={t_i18n("Sync now")}>
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-6 w-6"
                      aria-label={t_i18n("Sync {name} now", { name })}
                      onClick={syncNow}
                      disabled={Boolean(runStatus) || syncing.isPending}
                      data-testid="ctem-destination-sync-now"
                    >
                      {syncing.isPending ? <Spinner size="sm" tone="inherit" label={t_i18n("Sync running...")} /> : <Icon name="play" size={16} aria-hidden />}
                    </Button>
                  </Tip>
                )}
                <Button size="sm" variant="secondary" onClick={() => setEditing(true)}>
                  {t_i18n("Edit filters")}
                </Button>
                <OverflowMenu
                  label={t_i18n("Actions for {name}", { name })}
                  busy={switching.isPending}
                  items={[
                    state === "on"
                      ? { id: "pause", label: t_i18n("Pause"), glyph: "circle-stop", onSelect: () => void act("pause") }
                      : { id: "resume", label: t_i18n("Resume"), glyph: "circle-play", onSelect: () => void act("resume") },
                    { id: "disable", label: t_i18n("Disable"), glyph: "ban", destructive: true, separatorBefore: true, onSelect: () => void act("disable") },
                  ]}
                />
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
  // Every CTEM right reads the destinations (#5130); `admin` keeps the switches and settings an administrator's.
  const { configure: admin } = useCtemRights();
  const { data, isError, refetch } = useDestinationModules();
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
          <DestinationCard key={m} module={m} view={byModule.get(m)} admin={admin} onRetry={() => void refetch()} />
        ))}
      </div>
    </div>
  );
}
