// SPDX-License-Identifier: Apache-2.0

/**
 * The page of one added signal source (#4686 slice 3b), `/ctem/signals/configuration/sources/<provider:integration>`,
 * opened from a row of the Sources tab or of a path page. Everything about the source in one place:
 * - first, when its signed calls are refused and none was accepted since (#7523): since when and what to do;
 * - Overview: its provider, its state, who added it and when;
 * - Produces (#7468): one tile per item, its signals with their own count then the inventory it feeds;
 * - Routing: the trigger paths it feeds, a path added (the catalog's paths it can feed) or removed there;
 * - Destinations: the modules its findings are pushed to, each with its live state, or Purged when this source's
 *   findings are purged from it (#4787);
 * - Connection: its integration (opened in Integrations), the run-as user of each source XTM One provisions on it
 *   (`PlatformSourceEnableDialog`), and for a custom webhook its setup, secret rotation, test delivery and mapping
 *   (`WebhookSourceDialog`);
 * - Activity: its findings of the last 30 days, its last finding, and its signals;
 * - Findings reader (#5219): for a source with a findings reader of its own, its last run and the "Assets from
 *   findings" option (match only, or create the asset in the inventory);
 * - Findings: every finding it produced, paged on the server (`SourceFindingsSection`, #5213).
 * Pause keeps its routes; Remove takes them with it, the confirmation naming the paths it feeds.
 */
import { useMemo, useState, type ReactNode } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { Alert, Checkbox, Icon, type IconName } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CompactFigure } from "@/components/ui/compact-figure";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { EntityPageHeader, EntityPageHeaderSkeleton } from "@/components/ui/entity-page-header";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { SegmentedFilter } from "@/components/ui/segmented-filter";
import { SettingsField } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { ToneBadge, type HotTone } from "@/components/ui/tone-badge";
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  useChangeCtemRoutes,
  useChangeCtemSources,
  useCtemAddedSources,
  useCtemPlatformSources,
  useCtemSignalPaths,
  useCtemSignalRoutes,
  useCtemSourceCatalog,
  useCtemWebhookSources,
  useDestinationModules,
  useSetAssetsFromFindings,
  type AssetsFromFindings,
  type CtemAddedSource,
  type CtemPlatformSource,
  type CtemSignalPath,
} from "@/hooks/api/useCtemSignalsApi";
import { useCtemRights } from "@/hooks/useCtemRights";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { formatShortDateTimeIntl } from "@/lib/relative-time";
import { cn } from "@/lib/utils";
import { FACT_TILE_CLASS } from "../fact-tile";
import { PlatformSourceEnableDialog, RunAsName } from "./PlatformSourceControls";
import { ProducedCard, SignalCount } from "./ProducedItems";
import { PLATFORM_SOURCE_FIX, PLATFORM_SOURCE_REASON } from "./platform-sources";
import { PATH_ICON } from "./signal-sources";
import { configurationHref, DESTINATION_MODULES, DESTINATION_STATE_LABEL, DESTINATION_STATE_TONE, signalPathHref } from "./signals-configuration";
import { signalsHref } from "./signals-route";
import {
  ADDED_SOURCE_STATE_LABEL,
  addedSourceKey,
  addedSourceName,
  addedSourceState,
  addSourceRoutes,
  providerDisplayName,
  PATH_FEED_STATE_LABEL,
  type PathFeedState,
  removeFromPathChanges,
  SOURCE_STATE_TONE,
  sourcePathState,
  sourceRefOfKey,
  sourcesOfPath,
} from "./signals-sources-model";
import { WebhookSourceDialog } from "./WebhookSourceDialog";
import { SourceFindingsSection } from "./SourceFindingsSection";

/** The tone of a routed path's state on the source page, as the path page draws its rows. */
const PATH_STATE_TONE: Record<PathFeedState, HotTone> = { ...SOURCE_STATE_TONE, waiting: "yellow", excluded: "neutral" };

/** The kind word of a source XTM One provisions on its integration. @i18n-keys */
const PLATFORM_KIND_LABEL = { listener: "Live listener", pir_playbook: "PIR playbook" } as const satisfies Record<CtemPlatformSource["kind"], string>;

/** The routing picker: the paths the catalog says this source can feed and it does not feed yet. */
function AddPathsDialog({
  source,
  paths,
  open,
  onOpenChange,
}: {
  source: CtemAddedSource;
  paths: readonly CtemSignalPath[];
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const catalog = useCtemSourceCatalog(open);
  const change = useChangeCtemRoutes();
  const [picked, setPicked] = useState<string[]>([]);
  const provider = useMemo(() => catalog.data?.providers.find((p) => p.provider === source.provider), [catalog.data, source.provider]);
  const pickable = paths.filter((p) => provider?.paths.includes(p.id) && !source.paths.includes(p.id));
  const close = (next: boolean) => {
    if (!next) setPicked([]);
    onOpenChange(next);
  };
  const submit = () => {
    if (!provider) return;
    const routes = addSourceRoutes(provider, [{ provider: source.provider, integration_id: source.integration_id }], picked);
    change.mutate(
      { remove: [], add: routes },
      {
        onSuccess: () => {
          toast({ title: t_i18n("{count, plural, =0 {No path added} one {Path added} other {# paths added}}", { count: picked.length }), variant: "success" });
          close(false);
        },
        onError: (err) => toast({ title: t_i18n("The routes were not changed"), description: err.message, variant: "error" }),
      },
    );
  };
  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent className="max-w-xl" data-testid="ctem-source-add-paths">
        <DialogHeader>
          <DialogTitle>{t_i18n("Route {name} to trigger paths", { name: addedSourceName(source) })}</DialogTitle>
          <DialogDescription>{t_i18n("Pick the trigger paths this source feeds. Only the paths it can feed are listed.")}</DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-2">
          {catalog.isLoading && <div className="h-16 animate-pulse rounded-md bg-elevation-hover" aria-hidden />}
          {!catalog.isLoading && pickable.length === 0 && (
            <p className="content-base text-default-secondary">{t_i18n("This source already feeds every path it can feed.")}</p>
          )}
          {pickable.map((p) => (
            <div key={p.id} className="flex min-w-0 items-center gap-2" data-testid="ctem-source-add-path" data-path={p.id}>
              <Checkbox
                id={`ctem-source-add-path-${p.id}`}
                label={t_i18n(p.label)}
                checked={picked.includes(p.id)}
                onCheckedChange={(on) => setPicked((list) => (on === true ? [...list, p.id] : list.filter((k) => k !== p.id)))}
              />
            </div>
          ))}
        </DialogBody>
        <DialogFooter>
          <Button variant="secondary" onClick={() => close(false)}>
            {t_i18n("Cancel")}
          </Button>
          <Button onClick={submit} disabled={picked.length === 0 || change.isPending} data-testid="ctem-source-add-paths-submit">
            {t_i18n("Add")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** The options of "Assets from findings" (#5219) and what each one does. @i18n-keys */
const ASSETS_FROM_FINDINGS_LABEL = { match_only: "Match only", create: "Create in inventory" } as const satisfies Record<AssetsFromFindings, string>;
const ASSETS_FROM_FINDINGS_HELP = {
  match_only: "A finding on no inventory asset is kept and pushed, without an asset.",
  create: "A finding on no inventory asset creates its asset from the finding's identity, owned by this source. The asset leaves once no open finding of this source sits on it.",
} as const satisfies Record<AssetsFromFindings, string>;

/**
 * How the findings of a source that never lists them whole close (#6858): each is checked at the source every hour,
 * with the last check or its error, or nothing closes them. A source read whole says it on its reader's card.
 */
function FindingsClose({ source }: { source: CtemAddedSource }) {
  const { t_i18n } = useFormatter();
  const checked = source.findings_close === "check" && Boolean(source.integration_id);
  if (!checked && source.findings_close !== "none") return null;
  const run = checked ? (source.last_check ?? null) : null;
  return (
    <div className="mt-4 space-y-2 content-compact text-default-secondary" data-testid="ctem-signal-source-findings-close">
      <p>
        {checked
          ? t_i18n("Each finding is checked at the source every hour: one fixed, ignored or deleted there closes here, one open again reopens.")
          : t_i18n("The findings of this source never close by themselves: it has no closed state to read.")}
      </p>
      {run && !run.error && (
        <p className="flex flex-wrap items-center gap-1.5">
          <span>{t_i18n("Last check")}</span>
          <DateTimeCell value={run.finished_at} />
        </p>
      )}
      {run?.error && (
        <p className="flex min-w-0 items-start gap-1.5 text-feedback-error-primary" data-testid="ctem-signal-source-check-error">
          <Icon name="circle-alert" size={16} className="mt-0.5 shrink-0" aria-hidden />
          <span className="min-w-0 break-words">{t_i18n("Last check failed: {error}", { error: run.error })}</span>
        </p>
      )}
    </div>
  );
}

/** A source whose signed calls are refused, none accepted since (#7523): since when, what to do, and where. */
function RefusedCallsNotice({ source, canConfigure, action }: { source: CtemAddedSource; canConfigure: boolean; action?: ReactNode }) {
  const { t_i18n, intl } = useFormatter();
  const refused = source.refused_calls;
  if (!refused || source.paused) return null;
  const at = (iso: string) => formatShortDateTimeIntl(intl, iso);
  const fix = canConfigure ? PLATFORM_SOURCE_FIX.calls_refused : PLATFORM_SOURCE_FIX.calls_refused_ask;
  return (
    <div data-testid="ctem-signal-source-refused-calls">
      <Alert
        severity="error"
        title={t_i18n(PLATFORM_SOURCE_REASON.calls_refused, { since: at(refused.since) })}
        description={
          <>
            {t_i18n(fix)} {t_i18n("Last refused call: {date}.", { date: at(refused.last_at) })}
          </>
        }
        action={canConfigure ? action : undefined}
      />
    </div>
  );
}

/** The last daily read of a source's cryptographic inventory (#7332): when it was made, or why it was not; an administrator also reads what to do. */
function CryptoRead({ source, canConfigure }: { source: CtemAddedSource; canConfigure: boolean }) {
  const { t_i18n } = useFormatter();
  const run = source.crypto_read;
  if (!run) return null;
  const product = providerDisplayName(source.provider);
  const why = () => {
    switch (run.reason) {
      case "no_account":
        return canConfigure
          ? t_i18n("Not read: this source accepts no account or credential of XTM One. Give an administrator an account there, or renew the credential of the connection. The next daily read uses it.")
          : t_i18n("Not read: this source accepts no account or credential of XTM One. An administrator can fix it.");
      case "outdated":
        return canConfigure
          ? t_i18n("Not read: this {product} version does not share the test results XTM One needs. Update {product}.", { product })
          : t_i18n("Not read: this {product} version does not share the test results XTM One needs. An administrator can fix it.", { product });
      case "unexpected":
        return t_i18n("Last read failed: unexpected error");
      default:
        return t_i18n("Last read failed: {error}", { error: run.error });
    }
  };
  return (
    <div className="mt-4 space-y-2 content-compact text-default-secondary" data-testid="ctem-signal-source-crypto-read">
      <p className="flex flex-wrap items-center gap-1.5">
        <span>{run.error ? t_i18n("Last attempt to read the cryptographic inventory") : t_i18n("Last read of the cryptographic inventory")}</span>
        <DateTimeCell value={run.finished_at} />
      </p>
      {run.error && (
        <p className="flex min-w-0 items-start gap-1.5 text-feedback-error-primary" data-testid="ctem-signal-source-crypto-error">
          <Icon name="circle-alert" size={16} className="mt-0.5 shrink-0" aria-hidden />
          <span className="min-w-0 break-words">{why()}</span>
        </p>
      )}
    </div>
  );
}

/**
 * The findings reader of a source (#5219): it reads the source's findings on its own schedule, whatever inventory
 * sync is configured, then reconciles them in the inventory. Its last run (read, kept, skipped, then matched, on no
 * asset, assets created and removed, or its error) and the source's "Assets from findings" option.
 */
function FindingsReaderCard({ source, canConfigure }: { source: CtemAddedSource; canConfigure: boolean }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const setMode = useSetAssetsFromFindings();
  const mode: AssetsFromFindings = source.assets_from_findings === "create" ? "create" : "match_only";
  const run = source.last_run ?? null;
  const reconciled = run && run.matched !== undefined;
  const change = (next: AssetsFromFindings) => {
    if (next === mode || !source.integration_id) return;
    setMode.mutate(
      { integrationId: source.integration_id, mode: next },
      {
        onSuccess: () => toast({ title: t_i18n("Option saved"), description: t_i18n("Applied at its next read."), variant: "success" }),
        onError: (err) => toast({ title: t_i18n("The option was not changed"), description: err.message, variant: "error" }),
      },
    );
  };
  return (
    <Card data-testid="ctem-signal-source-reader">
      <CardHeader>
        <CardTitle>{t_i18n("Findings reader")}</CardTitle>
        <p className="content-compact text-default-secondary">
          {t_i18n("Its findings are read on their own schedule, whatever inventory sync is configured.")}
        </p>
      </CardHeader>
      <CardContent className="space-y-4">
        {run ? (
          <>
            <dl className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4" data-testid="ctem-signal-source-reader-run">
              <Fact label={t_i18n("Last read")}>
                <DateTimeCell value={run.finished_at} />
              </Fact>
              <Fact label={t_i18n("Findings read")} testId="ctem-signal-source-reader-read">
                <ExactCount value={run.read} />
              </Fact>
              <Fact label={t_i18n("Findings kept")}>
                <ExactCount value={run.written} />
              </Fact>
              <Fact label={t_i18n("Findings skipped")}>
                <ExactCount value={run.skipped} />
              </Fact>
              {reconciled && (
                <>
                  <Fact label={t_i18n("Matched on an asset")} testId="ctem-signal-source-reader-matched">
                    <ExactCount value={run.matched ?? 0} />
                  </Fact>
                  <Fact label={t_i18n("On no asset")} testId="ctem-signal-source-reader-unmatched">
                    <ExactCount value={run.unmatched ?? 0} />
                  </Fact>
                  <Fact label={t_i18n("Assets created")} testId="ctem-signal-source-reader-created">
                    <ExactCount value={run.assets_created ?? 0} />
                  </Fact>
                  <Fact label={t_i18n("Assets removed")}>
                    <ExactCount value={run.assets_removed ?? 0} />
                  </Fact>
                </>
              )}
            </dl>
            {run.error && (
              <p className="flex min-w-0 items-start gap-1.5 content-compact text-feedback-error-primary" data-testid="ctem-signal-source-reader-error">
                <Icon name="circle-alert" size={16} className="mt-0.5 shrink-0" aria-hidden />
                <span className="min-w-0 break-words">{t_i18n("Last read failed: {error}", { error: run.error })}</span>
              </p>
            )}
          </>
        ) : (
          <p className="content-compact text-default-secondary" data-testid="ctem-signal-source-reader-never">
            {t_i18n("No reader ran on this source yet.")}
          </p>
        )}
        <SettingsField
          id="ctem-signal-source-assets-from-findings"
          label={t_i18n("Assets from findings")}
          helper={t_i18n(ASSETS_FROM_FINDINGS_HELP[mode])}
          info={t_i18n(
            "What this source's findings reader does with a finding that sits on no inventory asset. Match only (the default) keeps the finding, still pushed, with no asset. Create in inventory creates the asset from the finding's identity, owned by this source, and removes it once no open finding of this source sits on it. A change applies at the source's next read.",
          )}
        >
          {canConfigure ? (
            <SegmentedFilter
              options={(Object.keys(ASSETS_FROM_FINDINGS_LABEL) as AssetsFromFindings[]).map((key) => ({
                key,
                label: t_i18n(ASSETS_FROM_FINDINGS_LABEL[key]),
                tip: t_i18n(ASSETS_FROM_FINDINGS_HELP[key]),
                disabled: setMode.isPending,
              }))}
              value={mode}
              onChange={change}
              selection="radio"
              size="md"
              ariaLabel={t_i18n("Assets from findings")}
              testId="ctem-signal-source-assets-from-findings"
            />
          ) : (
            <p className="content-base" data-testid="ctem-signal-source-assets-from-findings" data-mode={mode}>
              {t_i18n(ASSETS_FROM_FINDINGS_LABEL[mode])}
            </p>
          )}
        </SettingsField>
      </CardContent>
    </Card>
  );
}

/** A count drawn compact ("128K"), its exact value on hover (UX r1 B1 on #5220, design standards s.5). */
function ExactCount({ value }: { value: number }) {
  const { count, exactCount } = useNumberFormat();
  return (
    <CompactFigure className="tabular-nums" exact={exactCount(value)}>
      {count(value)}
    </CompactFigure>
  );
}

/** One label and its value of the Overview and Activity cards. */
function Fact({ label, children, testId }: { label: string; children: ReactNode; testId?: string }) {
  return (
    <div className="flex min-w-0 flex-col gap-0.5" data-testid={testId}>
      <dt className="content-caption text-default-secondary">{label}</dt>
      <dd className="min-w-0 content-base">{children}</dd>
    </div>
  );
}

export default function SignalSourcePage() {
  const { t_i18n } = useFormatter();
  const navigate = useNavigate();
  const { toast } = useToast();
  // Every CTEM right reads the source (#5130); only an administrator pauses, removes, routes or configures it.
  const { configure: isAdmin } = useCtemRights();
  const { sourceKey: rawKey = "" } = useParams();
  const key = decodeURIComponent(rawKey);
  const ref = sourceRefOfKey(key);
  // The one source, read by its key (B4 of UX round 1 on #4760): never looked up in a first page of sources.
  const { data: added, isLoading, refetch } = useCtemAddedSources({ providers: [ref.provider], integrationId: ref.integration_id, offset: 0, limit: 1 }, !!ref.provider);
  const source = (added?.sources ?? []).find((s) => addedSourceKey(s) === key) ?? null;
  const destinations = useDestinationModules();
  // The state chip of each destination, coloured (#5284): On green, Off grey; Purged reads grey, nothing read is no chip.
  const destinationState = (module: string): { label: string; tone: HotTone } | null => {
    const view = destinations.data?.modules.find((d) => d.module === module);
    if (!view) return null;
    if (view.state === "on" && view.destination?.purged_providers.includes(ref.provider.toLowerCase())) return { label: t_i18n("Purged"), tone: "neutral" };
    return { label: t_i18n(DESTINATION_STATE_LABEL[view.state]), tone: DESTINATION_STATE_TONE[view.state] };
  };
  // The sources sharing its paths, for a Remove that rewrites an all-integrations route (read only when one is asked).
  const { data: pathPeers } = useCtemAddedSources({ providers: [ref.provider], offset: 0, limit: 200 }, isAdmin && !!source && source.paths.length > 0);
  const sources = pathPeers?.sources ?? (source ? [source] : []);
  const { data: pathData } = useCtemSignalPaths();
  const paths = pathData?.paths ?? [];
  const pathById = new Map(paths.map((p) => [p.id, p]));
  const { data: routeData } = useCtemSignalRoutes(isAdmin);
  const routes = routeData?.routes ?? [];
  const { data: platform } = useCtemPlatformSources();
  const lines = (platform?.sources ?? []).filter((s) => s.provider === ref.provider && s.integration_id === ref.integration_id);
  const { data: hooks } = useCtemWebhookSources(ref.provider === "webhook");
  const hook = ref.provider === "webhook" ? (hooks?.sources ?? []).find((w) => w.id === ref.integration_id) ?? null : null;
  const changeRoutes = useChangeCtemRoutes();
  const changeSources = useChangeCtemSources();
  const [ConfirmEl, confirm] = useConfirm();
  const [addingPaths, setAddingPaths] = useState(false);
  const [hookOpen, setHookOpen] = useState(false);
  const [enabling, setEnabling] = useState<CtemPlatformSource | null>(null);

  if (isLoading) {
    return (
      <div className="space-y-4" data-testid="ctem-signal-source-page">
        <EntityPageHeaderSkeleton backTo={configurationHref("sources")} backLabel="Back to Sources" descriptionLines={1} actions={2} />
      </div>
    );
  }
  if (!source) {
    return (
      <div className="space-y-4" data-testid="ctem-signal-source-page">
        <EntityPageHeader backTo={configurationHref("sources")} backLabel="Back to Sources" title={t_i18n("Signal source")} />
        <p className="content-base text-default-secondary" data-testid="ctem-signal-source-missing">
          {t_i18n("This signal source is not added, or it was removed.")}
        </p>
      </div>
    );
  }

  const name = addedSourceName(source);
  const state = addedSourceState(source);
  const fedLabels = source.paths.map((p) => t_i18n(pathById.get(p)?.label ?? p));

  const setPaused = (pause: boolean) =>
    changeSources.mutate(
      { action: pause ? "pause" : "resume", sources: [ref] },
      {
        onSuccess: () => toast({ title: pause ? t_i18n("Source paused") : t_i18n("Source resumed"), variant: "success" }),
        onError: (err) => toast({ title: t_i18n("The sources were not changed"), description: err.message, variant: "error" }),
      },
    );
  const removeSource = async () => {
    const ok = await confirm({
      title: t_i18n("Remove {name}?", { name }),
      description:
        fedLabels.length === 0
          ? t_i18n("It feeds no trigger path. The signals already recorded stay.")
          : t_i18n("Its routes to {paths} are removed with it. The signals already recorded stay.", { paths: fedLabels.join(", ") }),
      confirmLabel: t_i18n("Remove"),
      variant: "danger",
    });
    if (!ok) return;
    changeSources.mutate(
      { action: "remove", sources: [ref] },
      {
        onSuccess: () => {
          toast({ title: t_i18n("Source removed"), variant: "success" });
          navigate(configurationHref("sources"));
        },
        onError: (err) => toast({ title: t_i18n("The sources were not changed"), description: err.message, variant: "error" }),
      },
    );
  };
  const removeFromPath = async (pathId: string) => {
    if (!source) return;
    const label = t_i18n(pathById.get(pathId)?.label ?? pathId);
    const ok = await confirm({
      title: t_i18n("Stop routing {name} to {path}?", { name, path: label }),
      description: t_i18n("Its signals to this path stop. The signals already recorded stay."),
      confirmLabel: t_i18n("Remove"),
      variant: "danger",
    });
    if (!ok) return;
    changeRoutes.mutate(removeFromPathChanges(pathId, source, routes, sourcesOfPath(sources, pathId)), {
      onSuccess: () => toast({ title: t_i18n("Path removed"), variant: "success" }),
      onError: (err) => toast({ title: t_i18n("The routes were not changed"), description: err.message, variant: "error" }),
    });
  };

  const fed = (source?.paths ?? []).map((id) => pathById.get(id)).filter((p): p is CtemSignalPath => !!p);
  const pathSignals = (id: string): number | null => (source.signals_unread ? null : (source.signals_by_path?.[id]?.signals_30d ?? 0));
  const pathColumns: DataTableColumn<CtemSignalPath>[] = [
    {
      key: "name",
      header: "Trigger path",
      fill: true,
      sortValue: (p) => t_i18n(p.label).toLowerCase(),
      csv: (p) => t_i18n(p.label),
      cell: (p) => (
        <span className="flex min-w-[10rem] items-center gap-2">
          <Icon name={(PATH_ICON[p.id] ?? "activity") as IconName} size={16} className="shrink-0 text-accent" aria-hidden />
          <TruncatedText text={t_i18n(p.label)} className="block" />
        </span>
      ),
    },
    {
      key: "signals",
      header: "Signals (30 days)",
      align: "right",
      hideable: true,
      firstSort: "desc",
      // The signals of this source on the path, never the path's own total (#7468).
      sortValue: (p) => pathSignals(p.id) ?? -1,
      csv: (p) => pathSignals(p.id) ?? "",
      cell: (p) => <SignalCount value={pathSignals(p.id)} testId="ctem-signal-source-path-signals" />,
    },
    {
      // The path page's word for this source on that path (B1 of UX round 2 on #4760): Not used here when the path
      // settings take it off, so the two pages never disagree on one route.
      key: "state",
      header: "State",
      sortValue: (p) => sourcePathState(source, p.id, p.sources),
      csv: (p) => t_i18n(PATH_FEED_STATE_LABEL[sourcePathState(source, p.id, p.sources)]),
      cell: (p) => {
        const pathState = sourcePathState(source, p.id, p.sources);
        return (
          <ToneBadge tone={PATH_STATE_TONE[pathState]} data-testid="ctem-signal-source-path-state" data-state={pathState}>
            {t_i18n(PATH_FEED_STATE_LABEL[pathState])}
          </ToneBadge>
        );
      },
    },
    {
      key: "last_signal",
      header: "Last signal",
      hideable: true,
      // Low priority: steps aside below 56rem (the card at 1080), still in Columns and the CSV.
      hideBelow: "4xl",
      sortValue: (p) => source.signals_by_path?.[p.id]?.last_signal_at ?? "",
      csv: (p) => source.signals_by_path?.[p.id]?.last_signal_at ?? "",
      cell: (p) => <DateTimeCell value={source.signals_by_path?.[p.id]?.last_signal_at ?? null} />,
    },
  ];
  const lineColumns: DataTableColumn<CtemPlatformSource>[] = [
    {
      key: "kind",
      header: "Provisioned source",
      fill: true,
      sortValue: (l) => t_i18n(PLATFORM_KIND_LABEL[l.kind]),
      csv: (l) => t_i18n(PLATFORM_KIND_LABEL[l.kind]),
      cell: (l) => <TruncatedText text={t_i18n(PLATFORM_KIND_LABEL[l.kind])} className="block" />,
    },
    {
      key: "state",
      header: "State",
      hideable: true,
      sortValue: (l) => (l.enabled ? 0 : 1),
      csv: (l) => (l.enabled ? "on" : "off"),
      cell: (l) => <span className="whitespace-nowrap">{l.enabled ? t_i18n("On") : t_i18n("Off")}</span>,
    },
    {
      key: "run_as",
      header: "Run as",
      sortValue: (l) => l.run_as_user_id ?? "",
      csv: (l) => l.run_as_user_id ?? "",
      cell: (l) => (l.run_as_user_id ? <RunAsName ids={l.run_as_user_id} /> : <span className="text-default-secondary">{t_i18n("None")}</span>),
    },
  ];

  return (
    <div className="space-y-4" data-testid="ctem-signal-source-page" data-source={key}>
      {ConfirmEl}
      {/* The shared entity header, as on the sibling path page (B1 of UX round 1 on #4760). */}
      <EntityPageHeader
        backTo={configurationHref("sources")}
        backLabel="Back to Sources"
        icon={<ProviderLogo provider={source.provider} className="size-6" decorative />}
        title={name}
        description={providerDisplayName(source.provider) === name ? null : providerDisplayName(source.provider)}
        badges={
          <ToneBadge tone={SOURCE_STATE_TONE[state]} data-testid="ctem-signal-source-state" data-state={state}>
            {t_i18n(ADDED_SOURCE_STATE_LABEL[state])}
          </ToneBadge>
        }
        actions={
          isAdmin ? (
            <>
              <Button variant="secondary" onClick={() => setPaused(!source.paused)} disabled={changeSources.isPending} data-testid="ctem-signal-source-pause">
                {source.paused ? t_i18n("Resume") : t_i18n("Pause")}
              </Button>
              <Button variant="secondary" onClick={() => void removeSource()} disabled={changeSources.isPending} data-testid="ctem-signal-source-remove">
                {t_i18n("Remove")}
              </Button>
            </>
          ) : undefined
        }
      />
      <>
          <RefusedCallsNotice
            source={source}
            canConfigure={isAdmin}
            action={
              hook ? (
                <Button variant="secondary" size="sm" onClick={() => setHookOpen(true)}>
                  {t_i18n("Webhook setup, secret and test")}
                </Button>
              ) : source.integration_id && source.provider !== "webhook" ? (
                <Button variant="secondary" size="sm" onClick={() => navigate(`/integrations/${encodeURIComponent(source.integration_id)}`)}>
                  {t_i18n("Open the integration")}
                </Button>
              ) : undefined
            }
          />
          <Card data-testid="ctem-signal-source-overview">
            <CardHeader>
              <CardTitle>{t_i18n("Overview")}</CardTitle>
            </CardHeader>
            <CardContent>
              <dl className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-3">
                <Fact label={t_i18n("Provider")}>{providerDisplayName(source.provider)}</Fact>
                <Fact label={t_i18n("Added on")}>
                  <DateTimeCell value={source.created_at} />
                </Fact>
                <Fact label={t_i18n("Added by")}>
                  {source.origin === "migration" ? t_i18n("Upgrade from the former routes") : source.created_by ? <RunAsName ids={source.created_by} /> : t_i18n("None")}
                </Fact>
              </dl>
              {source.paused && (
                <p className="pt-3 content-compact text-default-secondary" data-testid="ctem-signal-source-paused">
                  {t_i18n("Paused: its integration is not read. Its routes and destinations are kept for when it resumes.")}
                </p>
              )}
            </CardContent>
          </Card>

          <ProducedCard source={source} onRetry={() => void refetch()} />

          <Card data-testid="ctem-signal-source-routing">
            <CardHeader className="flex flex-row items-center justify-between gap-3 space-y-0">
              <CardTitle>{t_i18n("Trigger paths it feeds")}</CardTitle>
              {isAdmin && (
                <Button onClick={() => setAddingPaths(true)} data-testid="ctem-signal-source-add-paths">
                  <Icon name="plus" size={16} aria-hidden />
                  {t_i18n("Add paths")}
                </Button>
              )}
            </CardHeader>
            <CardContent className="@container">
              <DataTable
                rows={fed}
                columns={pathColumns}
                rowKey={(p) => p.id}
                defaultPageSize={25}
                storageKey="ctem-signal-source-paths"
                searchFields={(p) => [t_i18n(p.label), p.id]}
                noFilters="At most the 12 trigger paths, read whole: a search is enough"
                onRowClick={(p) => navigate(signalPathHref(p.id))}
                rowActions={
                  isAdmin
                    ? (p) => (
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={(e) => {
                            e.stopPropagation();
                            void removeFromPath(p.id);
                          }}
                          data-testid="ctem-signal-source-path-remove"
                        >
                          {t_i18n("Remove")}
                        </Button>
                      )
                    : undefined
                }
                emptyLabel={t_i18n("This source feeds no trigger path: its findings reach no case. Add a path to route them.")}
                rowTestId="ctem-signal-source-path"
              />
            </CardContent>
          </Card>

          <Card data-testid="ctem-signal-source-destinations">
            <CardHeader>
              <CardTitle>{t_i18n("Destinations")}</CardTitle>
            </CardHeader>
            <CardContent className="flex flex-wrap gap-2 content-base">
              {DESTINATION_MODULES.map((m) => (
                // The DS tile radius (`rounded-sm`, #5284), never a pill.
                <span key={m} className={cn("flex items-center gap-2 px-3 py-1.5", FACT_TILE_CLASS)} data-testid="ctem-signal-source-destination" data-module={m}>
                  <ProviderLogo provider={m} className="size-4 shrink-0" decorative />
                  {providerDisplayName(m)}
                  {(() => {
                    const state = destinationState(m);
                    return state ? (
                      <ToneBadge tone={state.tone} data-testid="ctem-signal-source-destination-state">
                        {state.label}
                      </ToneBadge>
                    ) : null;
                  })()}
                </span>
              ))}
            </CardContent>
          </Card>

          <Card data-testid="ctem-signal-source-connection">
            <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-3 space-y-0">
              <CardTitle>{t_i18n("Connection")}</CardTitle>
              <span className="flex flex-wrap gap-2">
                {isAdmin && source.integration_id && source.provider !== "webhook" && (
                  <Button variant="secondary" onClick={() => navigate(`/integrations/${encodeURIComponent(source.integration_id)}`)} data-testid="ctem-signal-source-integration">
                    {t_i18n("Open the integration")}
                  </Button>
                )}
                {isAdmin && !source.integration_id && (
                  <Button variant="secondary" onClick={() => navigate(`/integrations/new?provider=${encodeURIComponent(source.provider)}`)} data-testid="ctem-signal-source-connect">
                    {t_i18n("Connect")}
                  </Button>
                )}
                {isAdmin && hook && (
                  <Button variant="secondary" onClick={() => setHookOpen(true)} data-testid="ctem-signal-source-webhook">
                    {t_i18n("Webhook setup, secret and test")}
                  </Button>
                )}
              </span>
            </CardHeader>
            <CardContent className="@container space-y-3">
              {hook && (
                <dl className="grid grid-cols-1 gap-4 sm:grid-cols-3">
                  <Fact label={t_i18n("Receiver URL")}>
                    <TruncatedText text={hook.receiver_url} className="block font-mono" />
                  </Fact>
                  <Fact label={t_i18n("Secret rotated")}>
                    <DateTimeCell value={hook.secret_rotated_at} />
                  </Fact>
                  <Fact label={t_i18n("Last delivery")}>
                    <DateTimeCell value={hook.last_delivery_at} />
                  </Fact>
                </dl>
              )}
              {lines.length > 0 ? (
                <DataTable
                  rows={lines}
                  columns={lineColumns}
                  rowKey={(l) => `${l.kind}:${l.integration_id}`}
                  defaultPageSize={25}
                  storageKey="ctem-signal-source-lines"
                  searchFields={(l) => [t_i18n(PLATFORM_KIND_LABEL[l.kind]), l.integration_name]}
                  noFilters="At most two provisioned sources on one integration: a search is enough"
                  onRowClick={isAdmin ? (l) => setEnabling(l) : undefined}
                  rowActions={
                    isAdmin
                      ? (l) => (
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={(e) => {
                              e.stopPropagation();
                              setEnabling(l);
                            }}
                            data-testid="ctem-signal-source-run-as"
                          >
                            {t_i18n("Run as")}
                          </Button>
                        )
                      : undefined
                  }
                  emptyLabel={t_i18n("XTM One provisions nothing on this integration.")}
                  rowTestId="ctem-signal-source-line"
                />
              ) : (
                !hook && (
                  <p className="content-compact text-default-secondary" data-testid="ctem-signal-source-nothing-provisioned">
                    {t_i18n("XTM One provisions nothing on this integration: it reads it with the integration's own credentials.")}
                  </p>
                )
              )}
            </CardContent>
          </Card>

          <Card data-testid="ctem-signal-source-activity">
            <CardHeader className="flex flex-row items-center justify-between gap-3 space-y-0">
              <CardTitle>{t_i18n("Activity")}</CardTitle>
              {source.paths.length === 1 && (
                <Button variant="secondary" onClick={() => navigate(signalsHref({ path: source.paths[0] }))} data-testid="ctem-signal-source-open-signals">
                  {t_i18n("Open signals")}
                </Button>
              )}
            </CardHeader>
            <CardContent>
              <dl className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
                {/* #5598: the signals beside the findings, as on the Sources tab and the Overview. */}
                <Fact label={t_i18n("Signals (30 days)")} testId="ctem-signal-source-signals">
                  <SignalCount value={source.signals_30d} />
                </Fact>
                <Fact label={t_i18n("Last signal")}>
                  <DateTimeCell value={source.last_signal_at ?? null} />
                </Fact>
                <Fact label={t_i18n("Findings (30 days)")} testId="ctem-signal-source-findings">
                  <ExactCount value={source.findings_30d ?? 0} />
                </Fact>
                <Fact label={t_i18n("Last finding")}>
                  <DateTimeCell value={source.last_seen_at ?? null} />
                </Fact>
              </dl>
              <FindingsClose source={source} />
              <CryptoRead source={source} canConfigure={isAdmin} />
            </CardContent>
          </Card>

          {source.findings_reader && source.integration_id && <FindingsReaderCard source={source} canConfigure={isAdmin} />}

          <SourceFindingsSection provider={source.provider} integrationId={source.integration_id} pathLabel={(id) => t_i18n(pathById.get(id)?.label ?? id)} />

          {isAdmin && <AddPathsDialog source={source} paths={paths} open={addingPaths} onOpenChange={setAddingPaths} />}
          {isAdmin && hook && <WebhookSourceDialog open={hookOpen} pathId={hook.trigger_path} pathLabel={t_i18n(pathById.get(hook.trigger_path)?.label ?? hook.trigger_path)} source={hook} onClose={() => setHookOpen(false)} />}
          {isAdmin && (
            <PlatformSourceEnableDialog
              source={enabling}
              label={enabling ? `${providerDisplayName(enabling.provider)} ${t_i18n(PLATFORM_KIND_LABEL[enabling.kind])}` : ""}
              onClose={() => setEnabling(null)}
            />
          )}
      </>
    </div>
  );
}
