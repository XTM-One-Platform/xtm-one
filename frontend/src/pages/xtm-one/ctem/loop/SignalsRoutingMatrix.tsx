// SPDX-License-Identifier: Apache-2.0

/**
 * The routing matrix of the signals configuration (#4686 slice 3c), for administrators: the added sources as rows, the
 * trigger paths (in lens order) and the destinations as columns, drawn through the shared DataTable. A checkbox where
 * the source's provider can feed the path writes or removes its routes (`/ctem-signals/routes`); a dash where it cannot.
 * Destinations are shown off until their slices ship (#4639 S2 to S4). The table scrolls sideways when the paths do not
 * fit, the Source column pinned at the left edge and the column headers wrapped on as many lines as they need; a column can be resized and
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
  useCtemSignalPaths,
  useCtemSignalRoutes,
  useCtemSourceCatalog,
  useEveryCtemAddedSource,
  type CtemAddedSource,
  type CtemSignalPath,
} from "@/hooks/api/useCtemSignalsApi";
import { useFormatter } from "@/i18n";
import { DESTINATION_MODULES } from "./signals-configuration";
import { matrixRoutable, matrixRouted, matrixToggle } from "./signals-overview-model";
import { addedSourceKey, addedSourceName, providerDisplayName } from "./signals-sources-model";

const LENS_ORDER = ["inside", "outside", "world"] as const;

export function SignalsRoutingMatrix() {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  // Every added source, never one page of the Sources table: the matrix lists them all, and an untick of a provider-wide
  // route rebuilds it from the whole list so no integration off the page loses its route (#4756 review).
  const sources = useEveryCtemAddedSource();
  const paths = useCtemSignalPaths();
  const routes = useCtemSignalRoutes();
  const catalog = useCtemSourceCatalog();
  const change = useChangeCtemRoutes();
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
        wrapHeader: true,
        cell: (row) =>
          matrixRoutable(providers.get(row.provider), p.id) ? (
            <span className="inline-flex" data-testid="ctem-signals-matrix-cell" data-path={p.id}>
              <SelectionBox
                checked={matrixRouted(row, p.id, stored)}
                onToggle={() => toggle(row, p, !matrixRouted(row, p.id, stored))}
                disabled={change.isPending}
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
        hint: t_i18n("This destination ships in a coming release"),
        hideable: true,
        wrapHeader: true,
        cell: () => (
          <SelectionBox
            checked={false}
            onToggle={() => undefined}
            disabled
            reason={t_i18n("This destination ships in a coming release")}
            label={t_i18n("Push findings to {module}", { module: providerDisplayName(m) })}
          />
        ),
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
