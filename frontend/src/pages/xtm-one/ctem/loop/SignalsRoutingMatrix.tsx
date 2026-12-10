// SPDX-License-Identifier: Apache-2.0

/**
 * The routing matrix of the signals configuration (#4686 slice 3c), for administrators: the added sources as rows, the
 * trigger paths (grouped by lens) and the destinations as columns. A checkbox where the source's provider can feed the
 * path writes or removes its routes (`/ctem-signals/routes`); a dash where it cannot. Destinations are shown off until
 * their slices ship (#4639 S2 to S4). The source column stays put while the paths scroll.
 */
import { Fragment } from "react";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { SelectionBox } from "@/components/ui/list-control-bar";
import { Skeleton } from "@/components/ui/skeleton";
import { useToast } from "@/components/ui/toast";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  useChangeCtemRoutes,
  useCtemSignalPaths,
  useCtemSignalRoutes,
  useCtemSourceCatalog,
  type CtemAddedSource,
  type CtemSignalPath,
} from "@/hooks/api/useCtemSignalsApi";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { DESTINATION_MODULES } from "./signals-configuration";
import { matrixRoutable, matrixRouted, matrixToggle } from "./signals-overview-model";
import { addedSourceKey, addedSourceName, providerDisplayName } from "./signals-sources-model";

const LENS_ORDER = ["inside", "outside", "world"] as const;
/** @i18n-keys */
const LENS_HEADING = { inside: "Inside", outside: "Outside", world: "World" } as const;

export function SignalsRoutingMatrix({ rows }: { rows: readonly CtemAddedSource[] }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const paths = useCtemSignalPaths();
  const routes = useCtemSignalRoutes();
  const catalog = useCtemSourceCatalog();
  const change = useChangeCtemRoutes();
  if (paths.isLoading || routes.isLoading || catalog.isLoading) return <Skeleton className="h-48 w-full" data-testid="ctem-signals-matrix-loading" />;
  const stored = routes.data?.routes ?? [];
  const providers = new Map((catalog.data?.providers ?? []).map((p) => [p.provider, p]));
  const byLens = LENS_ORDER.map((lens) => ({ lens, paths: (paths.data?.paths ?? []).filter((p) => p.default_lens === lens) })).filter((g) => g.paths.length > 0);
  const ordered: CtemSignalPath[] = byLens.flatMap((g) => g.paths);
  const toggle = (row: CtemAddedSource, path: CtemSignalPath, next: boolean) => {
    const provider = providers.get(row.provider);
    if (!provider) return;
    change.mutate(matrixToggle(row, path.id, next, provider, stored, rows), {
      onError: (err) => toast({ title: t_i18n("The routes were not changed"), description: err.message, variant: "error" }),
    });
  };
  return (
    <div className="overflow-x-auto rounded-md border border-elevation-subtle-soft" data-testid="ctem-signals-matrix">
      <table className="w-full border-collapse content-compact">
        <thead>
          <tr>
            <th scope="col" rowSpan={2} className="sticky left-0 z-10 bg-elevation-surface px-3 py-2 text-left font-medium">
              {t_i18n("Source")}
            </th>
            {byLens.map((g) => (
              <th key={g.lens} scope="colgroup" colSpan={g.paths.length} className="border-l border-elevation-subtle-soft px-2 py-1 text-left font-medium text-default-secondary">
                {t_i18n(LENS_HEADING[g.lens])}
              </th>
            ))}
            <th scope="colgroup" colSpan={DESTINATION_MODULES.length} className="border-l border-elevation-subtle-soft px-2 py-1 text-left font-medium text-default-secondary">
              {t_i18n("Destinations")}
            </th>
          </tr>
          <tr>
            {ordered.map((p, at) => (
              <th
                key={p.id}
                scope="col"
                className={cn(
                  "h-32 w-10 min-w-10 px-1 pb-2 align-bottom font-normal",
                  (at === 0 || ordered[at - 1].default_lens !== p.default_lens) && "border-l border-elevation-subtle-soft",
                )}
              >
                <Tip content={p.description ? `${t_i18n(p.label)}: ${t_i18n(p.description)}` : t_i18n(p.label)}>
                  <span tabIndex={0} className="mx-auto block max-h-28 rounded-sm [writing-mode:vertical-rl] rotate-180 truncate text-left" data-testid="ctem-signals-matrix-path">
                    {t_i18n(p.label)}
                  </span>
                </Tip>
              </th>
            ))}
            {DESTINATION_MODULES.map((m, at) => (
              <th key={m} scope="col" className={at === 0 ? "w-10 min-w-10 border-l border-elevation-subtle-soft px-1 pb-2 align-bottom font-normal" : "w-10 min-w-10 px-1 pb-2 align-bottom font-normal"}>
                <span className="mx-auto block max-h-28 [writing-mode:vertical-rl] rotate-180 truncate text-left">{providerDisplayName(m)}</span>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const name = addedSourceName(row, providerDisplayName);
            const provider = providers.get(row.provider);
            return (
              <tr key={addedSourceKey(row)} className="border-t border-elevation-subtle-soft hover:bg-elevation-hover" data-testid="ctem-signals-matrix-row">
                <th scope="row" className="sticky left-0 z-10 bg-elevation-surface px-3 py-1.5 text-left font-normal">
                  <span className="flex min-w-[10rem] max-w-[16rem] items-center gap-2">
                    <ProviderLogo provider={row.provider} className="size-4 shrink-0" decorative />
                    <TruncatedText text={name} className="min-w-0" />
                  </span>
                </th>
                {ordered.map((p) => (
                  <td key={p.id} className="px-1 py-1.5 text-center">
                    {matrixRoutable(provider, p.id) ? (
                      <span className="inline-flex" data-testid="ctem-signals-matrix-cell" data-path={p.id}>
                        <SelectionBox
                          checked={matrixRouted(row, p.id, stored)}
                          onToggle={() => toggle(row, p, !matrixRouted(row, p.id, stored))}
                          disabled={change.isPending}
                          label={t_i18n("Route {source} to {path}", { source: name, path: t_i18n(p.label) })}
                        />
                      </span>
                    ) : (
                      <span className="text-default-secondary" aria-label={t_i18n("{source} cannot feed {path}", { source: name, path: t_i18n(p.label) })}>
                        -
                      </span>
                    )}
                  </td>
                ))}
                {DESTINATION_MODULES.map((m, at) => (
                  <Fragment key={m}>
                    <td className={at === 0 ? "border-l border-elevation-subtle-soft px-1 py-1.5 text-center" : "px-1 py-1.5 text-center"}>
                      <SelectionBox
                        checked={false}
                        onToggle={() => undefined}
                        disabled
                        reason={t_i18n("This destination ships in a coming release")}
                        label={t_i18n("Push findings to {module}", { module: providerDisplayName(m) })}
                      />
                    </td>
                  </Fragment>
                ))}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
