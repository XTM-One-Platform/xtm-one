// SPDX-License-Identifier: Apache-2.0

/**
 * The Paths tab of the signals configuration (#4686 slice 3a): one row per trigger path, grouped by lens, that says
 * what the path catches, how many integrations feed it (a plain count, never "10 of 12": the catalog grows to
 * hundreds of sources), its signals of 30 days, its last signal and its status. A row opens the path's own page,
 * where integrations are added and removed; nothing is switched on or off from a pre-built list here.
 */
import { useEffect } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Chip, Icon, type IconName } from "@filigran/design-system";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { Tip } from "@/components/ui/tooltip";
import { useCtemAddedSources, useCtemSignalPaths, type CtemSignalPath } from "@/hooks/api/useCtemSignalsApi";
import { useAuth } from "@/hooks/useAuth";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { formatShortDateTimeIntl } from "@/lib/relative-time";
import { LENS_ICON, OPEN_PATH_PARAM, PATH_ICON, PATH_STATUS_LABEL, PATH_STATUS_ORDER, PATH_STATUS_TONE, pathStatus, pathStatusLabel } from "./signal-sources";
import { addedSourceName, feedsOfPath, integrationFeeds, type PathFeed } from "./signals-sources-model";
import { signalPathHref } from "./signals-configuration";

const LENSES = ["inside", "outside", "world"] as const;
/** @i18n-keys */
const LENS_HEADING = { inside: "Inside", outside: "Outside", world: "World" } as const;
/** @i18n-keys */
const LENS_HELP = {
  inside: "What your own tools see in your environment",
  outside: "What an attacker sees of you from the internet",
  world: "What happens in the threat landscape that may concern you",
} as const;

/** The added sources one read holds: the API pages at 200 and the organization's list is bounded by its integrations. */
const SOURCES_READ = 200;

function IntegrationsCell({ routed }: { routed: readonly PathFeed[] }) {
  const { t_i18n } = useFormatter();
  if (routed.length === 0) {
    return (
      <span className="whitespace-nowrap text-default-secondary" data-testid="ctem-signal-path-integrations-none">
        {t_i18n("None")}
      </span>
    );
  }
  const names = routed.map((s) => addedSourceName(s)).join(", ");
  return (
    <Tip content={names}>
      <span tabIndex={0} className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-sm" data-testid="ctem-signal-path-integrations">
        <span className="flex items-center gap-0.5" aria-hidden>
          {[...new Set(routed.map((s) => s.provider))].slice(0, 3).map((p) => (
            <ProviderLogo key={p} provider={p} className="size-4 shrink-0" decorative />
          ))}
        </span>
        <span className="tabular-nums">{t_i18n("{count, plural, =0 {No integration} one {# integration} other {# integrations}}", { count: routed.length })}</span>
      </span>
    </Tip>
  );
}

export function SignalPathsTab() {
  const { t_i18n, intl } = useFormatter();
  const navigate = useNavigate();
  const { isAdmin } = useAuth();
  const { count, exactCount } = useNumberFormat();
  const { data, isLoading, isError, refetch } = useCtemSignalPaths();
  const paths = data?.paths ?? [];
  const { data: added } = useCtemAddedSources({ offset: 0, limit: SOURCES_READ }, isAdmin);
  const sources = added?.sources ?? [];
  // The former links (`?path=<id>` on this tab, and `/ctem/signals/sources?path=` redirected here) open the path page.
  const [params] = useSearchParams();
  const legacyPath = params.get(OPEN_PATH_PARAM);
  useEffect(() => {
    if (legacyPath) navigate(signalPathHref(legacyPath), { replace: true });
  }, [legacyPath, navigate]);

  // The integrations feeding a path, from the data its status reads (B2 of UX round 1 on #4753); the built-in pass is not one.
  const integrationsOf = (path: CtemSignalPath) => integrationFeeds(feedsOfPath(path, sources));
  const lastSignal = (path: CtemSignalPath) => (path.last_signal_at ? formatShortDateTimeIntl(intl, path.last_signal_at) : t_i18n("None"));
  const columns: DataTableColumn<CtemSignalPath>[] = [
    {
      key: "path",
      header: "Trigger path",
      // The primary name column takes the free width: the table spans its box (Sam, 10 Dec 2026, #4686 "Column widths").
      fill: true,
      sortValue: (path) => t_i18n(path.label),
      csv: (path) => t_i18n(path.label),
      cell: (path) => (
        <span className="flex min-w-0 items-center gap-2.5">
          <span className="flex size-7 shrink-0 items-center justify-center rounded-sm bg-elevation-hover text-accent" aria-hidden>
            <Icon name={(PATH_ICON[path.id] ?? "activity") as IconName} size={16} />
          </span>
          <span className="block min-w-0 flex-1">
            <span className="block truncate font-medium" data-testid="ctem-signal-path-name">{t_i18n(path.label)}</span>
            {path.description && <span className="block truncate content-caption text-default-secondary">{t_i18n(path.description)}</span>}
          </span>
        </span>
      ),
    },
    ...(isAdmin
      ? [
          {
            key: "integrations",
            header: "Integrations",
            sortValue: (path: CtemSignalPath) => integrationsOf(path).length,
            csv: (path: CtemSignalPath) => integrationsOf(path).map((s) => addedSourceName(s)).join(", "),
            firstSort: "desc" as const,
            interactive: true,
            cell: (path: CtemSignalPath) => <IntegrationsCell routed={integrationsOf(path)} />,
          },
        ]
      : []),
    {
      key: "count_30d",
      header: "Signals (30 days)",
      align: "right",
      hideable: true,
      firstSort: "desc",
      sortValue: (path) => path.count_30d ?? 0,
      csv: (path) => path.count_30d ?? 0,
      cell: (path) => (
        <span className="whitespace-nowrap tabular-nums" title={exactCount(path.count_30d ?? 0)}>
          {count(path.count_30d ?? 0)}
        </span>
      ),
    },
    {
      key: "last_signal",
      header: "Last signal",
      hideable: true,
      hideBelow: "4xl",
      firstSort: "desc",
      sortValue: (path) => path.last_signal_at ?? "",
      csv: (path) => path.last_signal_at ?? "",
      cell: (path) => <span className={path.last_signal_at ? "whitespace-nowrap" : "whitespace-nowrap text-default-secondary"}>{lastSignal(path)}</span>,
    },
    {
      key: "status",
      header: "Status",
      sortValue: (path) => PATH_STATUS_ORDER.indexOf(pathStatus(path)),
      csv: (path) => pathStatusLabel(path, t_i18n),
      cell: (path) => <Chip label={pathStatusLabel(path, t_i18n)} severity={PATH_STATUS_TONE[pathStatus(path)]} data-testid="ctem-signal-path-status" />,
    },
  ];

  return (
    <div className="@container" data-testid="ctem-signal-paths">
      <DataTable
        rows={paths}
        columns={columns}
        rowKey={(path) => path.id}
        rowLines={2}
        defaultPageSize={25}
        searchFields={(path) => [t_i18n(path.label), path.description ? t_i18n(path.description) : null]}
        filters={[
          {
            key: "status",
            label: "Status",
            values: (path) => [pathStatus(path)],
            options: PATH_STATUS_ORDER.map((s) => ({ value: s, label: t_i18n(PATH_STATUS_LABEL[s]) })),
            // Ordinal scale: connected first, agents-only last.
            ordered: true,
          },
          {
            key: "lens",
            label: "Lens",
            values: (path) => [path.default_lens],
            options: LENSES.map((lens) => ({ value: lens, label: t_i18n(LENS_HEADING[lens]) })),
            // Ordinal scale: the loop's lenses, inside, outside, world.
            ordered: true,
          },
        ]}
        storageKey="ctem-signal-paths"
        noResultsLabel={t_i18n("No trigger path matches these filters")}
        groupBy={{
          value: (path) => path.default_lens,
          rank: (lens) => {
            const at = (LENSES as readonly string[]).indexOf(lens);
            return at < 0 ? LENSES.length : at;
          },
          label: (lens) => (
            <span className="flex min-w-0 items-center gap-2" data-testid={`ctem-signal-paths-lens-${lens}`}>
              <Icon name={(LENS_ICON[lens as keyof typeof LENS_ICON] ?? "activity") as IconName} size={16} className="shrink-0 text-default-secondary" aria-hidden />
              <span className="shrink-0">{t_i18n(LENS_HEADING[lens as keyof typeof LENS_HEADING] ?? lens)}</span>
              {lens in LENS_HELP && <span className="truncate font-normal text-default-secondary">{t_i18n(LENS_HELP[lens as keyof typeof LENS_HELP])}</span>}
            </span>
          ),
        }}
        rowDataAttributes={(path) => ({ "data-path": path.id, "data-status": pathStatus(path) })}
        onRowClick={(path) => navigate(signalPathHref(path.id))}
        isLoading={isLoading}
        isError={isError}
        onRetry={() => void refetch()}
        emptyLabel={t_i18n("No trigger path is known yet.")}
        rowTestId="ctem-signal-paths-row"
      />
    </div>
  );
}
