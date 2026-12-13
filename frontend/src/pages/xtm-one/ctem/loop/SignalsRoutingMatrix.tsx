// SPDX-License-Identifier: Apache-2.0

/**
 * The routing matrix of the signals configuration (#4686 slice 3c), for administrators: the added sources as rows, the
 * trigger paths (in lens order) and the destinations as columns, drawn through the shared DataTable. A checkbox where
 * the source's provider can feed the path writes or removes its routes (`/ctem-signals/routes`); a dash where it cannot.
 * A destination column (#4787) is ticked where the module receives findings and the source's are not purged from it;
 * the box purges or restores that source; a module not on (off, paused, not connected, not supported) shows its state. The table scrolls sideways when the paths do not
 * fit, the Source column pinned at the left edge; every column header holds on one line (#5284): a path label longer
 * than its column ends with an ellipsis and is named whole by the design-system tooltip. A column can be resized and
 * is remembered (storageKey).
 */
import { ProviderLogo } from "@/components/ui/provider-logo";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { SelectionBox } from "@/components/ui/list-control-bar";
import { Skeleton } from "@/components/ui/skeleton";
import { useToast } from "@/components/ui/toast";
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  useChangeCtemRoutes,
  useDestinationModules,
  usePurgeDestinationSource,
  useCtemSignalPaths,
  useCtemSignalRoutes,
  useCtemSourceCatalog,
  useEveryCtemAddedSource,
  type CtemAddedSource,
  type CtemSignalPath,
} from "@/hooks/api/useCtemSignalsApi";
import { useFormatter } from "@/i18n";
import { DESTINATION_MODULES } from "./signals-configuration";
import { DESTINATION_STATE_LABEL } from "./signals-configuration";
import { matrixRoutable, matrixRouted, matrixToggle } from "./signals-overview-model";
import { addedSourceKey, addedSourceName, providerDisplayName } from "./signals-sources-model";

const LENS_ORDER = ["inside", "outside", "world"] as const;
/** The width of a path column in px: its checkbox and a one-line label of about 16 characters (#5284). */
export const PATH_COLUMN_WIDTH = 160;

/** `readOnly` (a CTEM viewer, #5130): the same ticks, every box disabled; the routes and destinations are an administrator's to change. */
export function SignalsRoutingMatrix({ readOnly = false }: { readOnly?: boolean } = {}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  // Every added source, never one page of the Sources table: the matrix lists them all, and an untick of a provider-wide
  // route rebuilds it from the whole list so no integration off the page loses its route (#4756 review).
  const sources = useEveryCtemAddedSource();
  const paths = useCtemSignalPaths();
  const routes = useCtemSignalRoutes();
  const catalog = useCtemSourceCatalog();
  const change = useChangeCtemRoutes();
  const destinations = useDestinationModules();
  const purge = usePurgeDestinationSource();
  const moduleOf = new Map((destinations.data?.modules ?? []).map((m) => [m.module, m]));
  if (sources.isLoading || paths.isLoading || routes.isLoading || catalog.isLoading) return <Skeleton className="h-48 w-full" data-testid="ctem-signals-matrix-loading" />;
  const rows = sources.data ?? [];
  const stored = routes.data?.routes ?? [];
  const providers = new Map((catalog.data?.providers ?? []).map((p) => [p.provider, p]));
  const ordered: CtemSignalPath[] = LENS_ORDER.flatMap((lens) => (paths.data?.paths ?? []).filter((p) => p.default_lens === lens));
  const nameOf = (row: CtemAddedSource) => addedSourceName(row, providerDisplayName);
  const toggle = (row: CtemAddedSource, path: CtemSignalPath, next: boolean) => {
    const provider = providers.get(row.provider);
    if (!provider) return;
    change.mutate(matrixToggle(row, path.id, next, provider, stored, rows), {
      onError: (err) => toast({ title: t_i18n("The routes were not changed"), description: err.message, variant: "error" }),
    });
  };
  const columns: DataTableColumn<CtemAddedSource>[] = [
    {
      key: "source",
      header: "Source",
      // Pinned: the row keeps its name while the paths scroll sideways (UX r1 B1 on #4756).
      pinned: true,
      cell: (row) => (
        <span className="flex min-w-[10rem] max-w-[16rem] items-center gap-2">
          <ProviderLogo provider={row.provider} className="size-4 shrink-0" decorative />
          <TruncatedText text={nameOf(row)} className="min-w-0" />
        </span>
      ),
      sortValue: nameOf,
      csv: nameOf,
    },
    ...ordered.map(
      (p): DataTableColumn<CtemAddedSource> => ({
        key: `path:${p.id}`,
        header: t_i18n(p.label),
        hint: p.description ? t_i18n(p.description) : undefined,
        hideable: true,
        // One line, cut with its tooltip (#5284), never a header of two or three lines.
        width: PATH_COLUMN_WIDTH,
        cell: (row) =>
          matrixRoutable(providers.get(row.provider), p.id) ? (
            <span className="inline-flex" data-testid="ctem-signals-matrix-cell" data-path={p.id}>
              <SelectionBox
                checked={matrixRouted(row, p.id, stored)}
                onToggle={() => toggle(row, p, !matrixRouted(row, p.id, stored))}
                disabled={readOnly || change.isPending}
                label={t_i18n("Route {source} to {path}", { source: nameOf(row), path: t_i18n(p.label) })}
              />
            </span>
          ) : (
            <span className="text-default-secondary" aria-label={t_i18n("{source} cannot feed {path}", { source: nameOf(row), path: t_i18n(p.label) })}>
              -
            </span>
          ),
        csv: (row) => (matrixRouted(row, p.id, stored) ? "x" : ""),
      }),
    ),
    ...DESTINATION_MODULES.map(
      (m): DataTableColumn<CtemAddedSource> => ({
        key: `destination:${m}`,
        header: providerDisplayName(m),
        hideable: true,
        cell: (row) => {
          const view = moduleOf.get(m);
          const run = view?.destination;
          const live = view?.state === "on" && run;
          const pushed = Boolean(live && !run.purged_providers.includes(row.provider.toLowerCase()));
          return (
            <SelectionBox
              checked={pushed}
              onToggle={() =>
                run &&
                purge.mutate(
                  { syncId: run.sync_id, provider: row.provider, restore: !pushed },
                  { onError: (err) => toast({ title: t_i18n("The destination was not changed"), description: err.message, variant: "error" }) },
                )
              }
              disabled={readOnly || !live || purge.isPending}
              reason={view && !live ? t_i18n(DESTINATION_STATE_LABEL[view.state]) : undefined}
              label={t_i18n("Push the findings of {source} to {module}", { source: nameOf(row), module: providerDisplayName(m) })}
            />
          );
        },
      }),
    ),
  ];
  return (
    <div data-testid="ctem-signals-matrix">
      <DataTable
        rows={rows}
        columns={columns}
        rowKey={addedSourceKey}
        storageKey="ctem-signals-routing-matrix"
        searchFields={(row) => [nameOf(row), providerDisplayName(row.provider)]}
        searchPlaceholder={t_i18n("Search sources")}
        noFilters="the rows are the added sources; the matrix filters them by name, a path is a column the Columns chooser hides"
        emptyLabel={t_i18n("No source matches")}
        rowTestId="ctem-signals-matrix-row"
      />
    </div>
  );
}
