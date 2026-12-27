// SPDX-License-Identifier: Apache-2.0

/**
 * The page of one trigger path (#4686 slices 3a and 3b), `/ctem/signals/configuration/paths/<id>`: what the path
 * catches, its status, the case opening switch, and the integrations routed to it. By default a path shows only what
 * feeds it: "Add integrations" opens a picker of the added sources that can feed it (the suggested ones first), with
 * "Add a new source" for one not added yet; Remove stops one integration feeding the path, the others kept. Below, its
 * settings (`SignalPathSettings`): every source the path can be fed by, configured in place (the provisioned sources
 * with their run-as, the PIR selection, the attack surface pass with its stale-asset threshold, the custom webhooks).
 */
import { useMemo, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { Checkbox, Chip, Icon, type IconName } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CompactFigure } from "@/components/ui/compact-figure";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { EntityPageHeader, EntityPageHeaderSkeleton } from "@/components/ui/entity-page-header";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { useToast } from "@/components/ui/toast";
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  useChangeCtemRoutes,
  useCtemAddedSources,
  useCtemSignalPaths,
  useCtemSignalRoutes,
  useCtemSourceCatalog,
  type CtemAddedSource,
  type CtemRouteRef,
  type CtemSignalPath,
  type CtemSourceRef,
} from "@/hooks/api/useCtemSignalsApi";
import { useCtemRights } from "@/hooks/useCtemRights";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { AddSourceDialog } from "./AddSourceDialog";
import { CaseOpeningSwitch } from "../CaseOpeningSwitch";
import { SignalPathSettings } from "./SignalPathSettings";
import { connectedProviders, PATH_ICON, PATH_STATUS_TONE, pathStatus, pathStatusLabel } from "./signal-sources";
import { configurationHref, signalPathHref, signalSourceHref } from "./signals-configuration";
import { signalsHref } from "./signals-route";
import {
  addedSourceKey,
  addedSourceName,
  addSourceRoutes,
  feedsOfPath,
  PATH_FEED_STATE_LABEL,
  pathFeedState,
  pickableForPath,
  providerDisplayName,
  removeFromPathChanges,
  type PathFeed,
} from "./signals-sources-model";

/** The added sources one read holds (the API pages at 200). */
const SOURCES_READ = 200;

/** The picker of "Add integrations": the added sources that can feed the path, the suggested ones first. */
function AddIntegrationsDialog({
  path,
  open,
  onOpenChange,
  sources,
  fed,
}: {
  path: CtemSignalPath;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sources: readonly CtemAddedSource[];
  /** The keys of what already feeds the path: never offered again. */
  fed: ReadonlySet<string>;
}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const catalog = useCtemSourceCatalog(open);
  const change = useChangeCtemRoutes();
  const [picked, setPicked] = useState<string[]>([]);
  const [adding, setAdding] = useState(false);
  const providers = useMemo(() => catalog.data?.providers ?? [], [catalog.data]);
  const pickable = pickableForPath(sources, providers, path.id, fed);
  const close = (next: boolean) => {
    if (!next) setPicked([]);
    onOpenChange(next);
  };
  const submit = () => {
    const routes: CtemRouteRef[] = [];
    for (const key of picked) {
      const row = sources.find((s) => addedSourceKey(s) === key);
      const provider = row && providers.find((p) => p.provider === row.provider);
      if (!row || !provider) continue;
      const ref: CtemSourceRef = { provider: row.provider, integration_id: row.integration_id };
      routes.push(...addSourceRoutes(provider, [ref], [path.id]));
    }
    change.mutate(
      { remove: [], add: routes },
      {
        onSuccess: () => {
          toast({ title: t_i18n("{count, plural, =0 {No integration added} one {Integration added} other {# integrations added}}", { count: picked.length }), variant: "success" });
          close(false);
        },
        onError: (err) => toast({ title: t_i18n("The routes were not changed"), description: err.message, variant: "error" }),
      },
    );
  };
  return (
    <>
      <Dialog open={open && !adding} onOpenChange={close}>
        <DialogContent className="max-w-xl" data-testid="ctem-path-add-integrations">
          <DialogHeader>
            <DialogTitle>{t_i18n("Add integrations to {path}", { path: t_i18n(path.label) })}</DialogTitle>
            <DialogDescription>{t_i18n("Pick the added sources to route to this path. The suggested ones feed it by default.")}</DialogDescription>
          </DialogHeader>
          <DialogBody className="space-y-2">
            {catalog.isLoading && <div className="h-16 animate-pulse rounded-md bg-elevation-hover" aria-hidden />}
            {!catalog.isLoading && pickable.length === 0 && (
              <p className="content-base text-default-secondary">{t_i18n("No compatible source is added yet. Add a new source to route it here.")}</p>
            )}
            {pickable.map(({ source, suggested }) => {
              const key = addedSourceKey(source);
              return (
                <div key={key} className="flex min-w-0 items-center gap-2" data-testid="ctem-path-add-integration" data-source={key}>
                  <Checkbox
                    id={`ctem-path-add-${key}`}
                    label={addedSourceName(source)}
                    checked={picked.includes(key)}
                    onCheckedChange={(on) => setPicked((list) => (on === true ? [...list, key] : list.filter((k) => k !== key)))}
                  />
                  <ProviderLogo provider={source.provider} className="size-4 shrink-0" decorative />
                  <span className="truncate content-compact text-default-secondary">{providerDisplayName(source.provider)}</span>
                  {suggested && (
                    <Badge variant="outline" className="shrink-0 whitespace-nowrap">
                      {t_i18n("Suggested")}
                    </Badge>
                  )}
                </div>
              );
            })}
          </DialogBody>
          <DialogFooter className="sm:justify-between">
            <Button variant="ghost" onClick={() => setAdding(true)} data-testid="ctem-path-add-new-source">
              <Icon name="plus" size={16} aria-hidden />
              {t_i18n("Add a new source")}
            </Button>
            <span className="flex gap-2">
              <Button variant="secondary" onClick={() => close(false)}>
                {t_i18n("Cancel")}
              </Button>
              <Button onClick={submit} disabled={picked.length === 0 || change.isPending} data-testid="ctem-path-add-integrations-submit">
                {t_i18n("Add")}
              </Button>
            </span>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <AddSourceDialog
        open={adding}
        onOpenChange={setAdding}
        initialPath={path.id}
        // The new source was added with this path ticked: its route is written, so the picker closes with it.
        onAdded={() => close(false)}
      />
    </>
  );
}

export default function SignalPathPage() {
  const { t_i18n } = useFormatter();
  const navigate = useNavigate();
  const { toast } = useToast();
  // Every CTEM right reads the path (#5130); only an administrator changes its routes and settings.
  const { configure: isAdmin } = useCtemRights();
  const { count, exactCount } = useNumberFormat();
  const { pathId = "" } = useParams();
  const { data, isLoading } = useCtemSignalPaths();
  const paths = data?.paths ?? [];
  const path = paths.find((p) => p.id === pathId) ?? null;
  const { data: added, isLoading: sourcesLoading, isError, refetch } = useCtemAddedSources({ offset: 0, limit: SOURCES_READ });
  const sources = added?.sources ?? [];
  const { data: routeData } = useCtemSignalRoutes();
  const routes = routeData?.routes ?? [];
  const change = useChangeCtemRoutes();
  const [ConfirmEl, confirm] = useConfirm();
  const [adding, setAdding] = useState(false);
  // A path chip of an opened source lands on that path's page with the same source opened (#2784).
  const [searchParams] = useSearchParams();
  const initialSource = searchParams.get("source");
  // What really feeds the path, from the data its status reads, merged with the added sources routed to it (B2 of UX
  // round 1 on #4753): the list, its count and the status never disagree.
  const routed = useMemo(() => (path ? feedsOfPath(path, sources) : []), [path, sources]);
  const fed = useMemo(() => new Set(routed.map((r) => addedSourceKey(r))), [routed]);

  if (isLoading) {
    return (
      <div className="space-y-4" data-testid="ctem-signal-path-page">
        <EntityPageHeaderSkeleton backTo={configurationHref("paths")} backLabel="Back to Paths" descriptionLines={1} actions={isAdmin ? 2 : 1} />
      </div>
    );
  }

  if (!path) {
    return (
      <div className="space-y-4" data-testid="ctem-signal-path-page">
        <EntityPageHeader backTo={configurationHref("paths")} backLabel="Back to Paths" title={t_i18n("Trigger path")} />
        <p className="content-base text-default-secondary" data-testid="ctem-signal-path-missing">{t_i18n("This trigger path does not exist.")}</p>
      </div>
    );
  }

  const remove = async (source: PathFeed) => {
    const name = addedSourceName(source);
    const ok = await confirm({
      title: t_i18n("Remove {name} from this path?", { name }),
      description: t_i18n("Its signals to this path stop. The signals already recorded stay."),
      confirmLabel: t_i18n("Remove"),
      variant: "danger",
    });
    if (!ok) return;
    change.mutate(removeFromPathChanges(pathId, source, routes, routed), {
      onSuccess: () => toast({ title: t_i18n("Integration removed"), variant: "success" }),
      onError: (err) => toast({ title: t_i18n("The routes were not changed"), description: err.message, variant: "error" }),
    });
  };

  const columns: DataTableColumn<PathFeed>[] = [
    {
      key: "name",
      header: "Source",
      fill: true,
      sortValue: (r) => addedSourceName(r).toLowerCase(),
      csv: (r) => addedSourceName(r),
      cell: (r) => (
        <span className="flex min-w-[10rem] items-center gap-2">
          <ProviderLogo provider={r.provider} className="size-4 shrink-0" decorative />
          {/* Zero intrinsic width: a long name never widens the table past its box, it truncates with the
              shared tooltip in the free width the fill column takes (B4 of UX round 3 on #4753, fr at 1080). */}
          <span className="w-0 min-w-0 flex-1" data-testid="ctem-signal-path-source-name">
            <TruncatedText text={addedSourceName(r)} className="block" />
            {r.integration_id ? (
              <TruncatedText text={providerDisplayName(r.provider)} className="block content-compact text-default-secondary" />
            ) : (
              r.builtIn && (
                <span className="block content-compact text-default-secondary" data-testid="ctem-signal-path-source-built-in">
                  {t_i18n("Built in")}
                </span>
              )
            )}
          </span>
        </span>
      ),
    },
    {
      // #5598: the signals beside the findings, as on the Sources tab.
      key: "signals",
      header: "Signals (30 days)",
      hint: t_i18n("Events recorded on a trigger path in the last 30 days from this source, as on the Overview. One finding seen again can record several signals; a finding no trigger path takes records none. A signal several sources saw counts for each of them, so the rows can add up to more than the total on the Overview."),
      align: "right",
      firstSort: "desc",
      hideable: true,
      sortValue: (r) => r.signals_30d ?? 0,
      csv: (r) => r.signals_30d ?? 0,
      cell: (r) => (
        <CompactFigure exact={exactCount(r.signals_30d ?? 0)} testId="ctem-signal-path-source-signals">
          {count(r.signals_30d ?? 0)}
        </CompactFigure>
      ),
    },
    {
      key: "last_signal",
      header: "Last signal",
      hint: t_i18n("When this source last recorded a signal. A dash: none in the last 30 days."),
      hideable: true,
      hideBelow: "4xl",
      firstSort: "desc",
      sortValue: (r) => r.last_signal_at ?? "",
      csv: (r) => r.last_signal_at ?? "",
      cell: (r) => <DateTimeCell value={r.last_signal_at ?? null} />,
    },
    {
      key: "findings",
      header: "Findings (30 days)",
      hint: t_i18n("Open findings this source read in the last 30 days, each counted once however often it is read again."),
      align: "right",
      firstSort: "desc",
      hideable: true,
      sortValue: (r) => r.findings_30d ?? 0,
      csv: (r) => r.findings_30d ?? 0,
      // The compact count with its exact value on hover (#5233).
      cell: (r) => (
        <CompactFigure exact={exactCount(r.findings_30d ?? 0)} testId="ctem-signal-path-source-findings">
          {count(r.findings_30d ?? 0)}
        </CompactFigure>
      ),
    },
    {
      key: "last_seen",
      header: "Last finding",
      hint: t_i18n("When this source last read an open finding. A dash: none in the last 30 days."),
      hideable: true,
      // Steps aside under 56rem of table, as the other CTEM tables' secondary columns do.
      hideBelow: "4xl",
      firstSort: "desc",
      sortValue: (r) => r.last_seen_at ?? "",
      csv: (r) => r.last_seen_at ?? "",
      cell: (r) => <DateTimeCell value={r.last_seen_at ?? null} />,
    },
    {
      key: "state",
      header: "State",
      sortValue: (r) => pathFeedState(r),
      csv: (r) => pathFeedState(r),
      cell: (r) => <span className="whitespace-nowrap" data-testid="ctem-signal-path-source-state" data-state={pathFeedState(r)}>{t_i18n(PATH_FEED_STATE_LABEL[pathFeedState(r)])}</span>,
    },
  ];

  return (
    <div className="space-y-4" data-testid="ctem-signal-path-page" data-path={pathId}>
      {ConfirmEl}
      {/* The shared entity header, as on the integration detail page (B1 of UX round 1 on #4753). */}
      <EntityPageHeader
        backTo={configurationHref("paths")}
        backLabel="Back to Paths"
        icon={<Icon name={(PATH_ICON[path.id] ?? "activity") as IconName} size={24} className="text-accent" aria-hidden />}
        title={t_i18n(path.label)}
        description={path.description ? t_i18n(path.description) : null}
        badges={<Chip label={pathStatusLabel(path, t_i18n)} severity={PATH_STATUS_TONE[pathStatus(path)]} data-testid="ctem-signal-path-page-status" />}
        actions={
          <>
            {(path.total ?? 0) > 0 && (
              <Button variant="secondary" onClick={() => navigate(signalsHref({ path: path.id }))} data-testid="ctem-signal-path-open-signals">
                {t_i18n("Open signals")} <CompactFigure exact={exactCount(path.total ?? 0)}>{count(path.total ?? 0)}</CompactFigure>
              </Button>
            )}
            {isAdmin && <CaseOpeningSwitch testId="ctem-signal-path-case-opening" />}
          </>
        }
      />
      <Card>
          <CardHeader className="flex flex-row items-center justify-between gap-3">
            <CardTitle>{t_i18n("Integrations routed to this path")}</CardTitle>
            {isAdmin && (
              <Button onClick={() => setAdding(true)} data-testid="ctem-signal-path-add">
                <Icon name="plus" size={16} aria-hidden />
                {t_i18n("Add integrations")}
              </Button>
            )}
          </CardHeader>
          <CardContent className="@container">
            <DataTable
              rows={routed}
              columns={columns}
              rowKey={(r) => addedSourceKey(r)}
              rowLines={2}
              defaultPageSize={25}
              searchFields={(r) => [addedSourceName(r), providerDisplayName(r.provider)]}
              filters={[
                {
                  key: "provider",
                  label: "Provider",
                  values: (r) => [r.provider],
                  options: [...new Set(routed.map((r) => r.provider))]
                    .map((p) => ({ value: p, label: providerDisplayName(p) }))
                    .sort((a, b) => a.label.localeCompare(b.label)),
                },
              ]}
              storageKey="ctem-signal-path-sources"
              rowActions={
                isAdmin
                  ? (r) =>
                      // The built-in pass is XTM One's own: it is not an integration and is never removed from here.
                      r.builtIn ? null : (
                        <Button variant="ghost" size="sm" onClick={() => void remove(r)} data-testid="ctem-signal-path-remove">
                          {t_i18n("Remove")}
                        </Button>
                      )
                  : undefined
              }
              isLoading={sourcesLoading}
              isError={isError}
              onRetry={() => void refetch()}
              emptyLabel={t_i18n("No source routes signals to this path yet.")}
              rowTestId="ctem-signal-path-source"
              // A row opens the source's page (#4686 slice 3b).
              onRowClick={(r) => navigate(signalSourceHref(addedSourceKey(r)))}
            />
          </CardContent>
      </Card>
      {isAdmin && <AddIntegrationsDialog path={path} open={adding} onOpenChange={setAdding} sources={sources} fed={fed} />}
      {/* Its own read-only mode for a CTEM viewer (#5130): the same rows, no switch, no configure. */}
      <SignalPathSettings
        key={path.id}
        path={path}
        paths={paths}
        connected={connectedProviders(paths)}
        initialSource={initialSource}
        onOpenPath={(id) => navigate(signalPathHref(id))}
      />
    </div>
  );
}
