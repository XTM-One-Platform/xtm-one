import { useMemo } from "react";
import { Icon } from "@filigran/design-system";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { Tip } from "@/components/ui/tooltip";
import { AiDisabledNotice } from "@/components/ui/ai-disabled";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useMeraGPTModels, useMeraGPTOverview } from "@/hooks/api/useMeraGPTApi";
import { useFormatter } from "@/i18n";
import type { Integration, MeraGPTConsoleError, MeraGPTModel, MeraGPTModelKind } from "@/types";
import { formatPerMillion, formatTokens } from "../openrouter/openrouter-console";
import { FeedProviderCard } from "../platform-provider/FeedProviderCard";
import { FeedSaveBar, OFFERED_COLUMN_WIDTH, OfferedModelCell } from "../platform-provider/OfferedModelCell";
import { PlatformProviderOverviewCard } from "../platform-provider/PlatformProviderOverviewCard";
import { useProviderFeed } from "../platform-provider/useProviderFeed";
import { KIND_HINTS, KIND_LABELS, MERAGPT_FEED_COPY } from "./meragpt-console";

/** A part of the console MeraGPT refused, in the fixed sentence the API answers with. */
export function ConsoleErrorNote({ error }: { error: MeraGPTConsoleError | { message: string } }) {
  return (
    <p className="rounded-sm bg-feedback-error-primary/10 px-3 py-2 content-compact text-feedback-error-primary">{error.message}</p>
  );
}

const KIND_FILTERS: DataTableFilter<MeraGPTModel>[] = [
  { key: "kind", label: "Kind", values: (m) => [m.kind] },
];

// ---------------------------------------------------------------------------
// MeraGPT models - sub-page under /integrations/:id/models: MeraGPT's catalog
// (its small task models, their prices and windows) and the models the
// platform MeraGPT LLM provider this integration feeds offers.
// ---------------------------------------------------------------------------
export function MeraGPTModelsTab({ integration }: { integration: Integration }) {
  const { t_i18n, intl } = useFormatter();
  const aiOff = useAiActionDisabled();
  const overview = useMeraGPTOverview(integration.id, !aiOff);
  const models = useMeraGPTModels(integration.id, !aiOff);
  const rows = useMemo(() => models.data?.models ?? [], [models.data]);
  const catalogOrder = useMemo(() => rows.map((m) => m.id), [rows]);
  const feed = useProviderFeed("meragpt", integration.id, overview.data, catalogOrder, MERAGPT_FEED_COPY);
  const kindFilters = useMemo(
    () =>
      KIND_FILTERS.map((filter) => ({
        ...filter,
        options: (Object.keys(KIND_LABELS) as MeraGPTModelKind[]).map((kind) => ({ value: kind, label: t_i18n(KIND_LABELS[kind]) })),
      })),
    [t_i18n],
  );
  if (aiOff) return <AiDisabledNotice />;

  const columns: DataTableColumn<MeraGPTModel>[] = [
    {
      key: "name",
      header: "Model",
      width: 260,
      cell: (m) => (
        <Tip content={m.description || m.name || m.id}>
          <div className="min-w-0">
            <span className="block truncate font-medium">{m.name ?? m.id}</span>
            <span className="block truncate font-mono-plex content-caption text-default-secondary">{m.id}</span>
          </div>
        </Tip>
      ),
      sortValue: (m) => (m.name ?? m.id).toLowerCase(),
      firstSort: "asc",
      csv: (m) => m.id,
    },
    {
      key: "kind",
      header: "Kind",
      width: 160,
      cell: (m) => (
        <Tip content={t_i18n(KIND_HINTS[m.kind])}>
          <Badge variant={m.kind === "decision" ? "cyan" : "outline"} className="whitespace-nowrap">{t_i18n(KIND_LABELS[m.kind])}</Badge>
        </Tip>
      ),
      sortValue: (m) => m.kind,
      csv: (m) => m.kind,
    },
    {
      key: "status",
      header: "Status",
      width: 120,
      cell: (m) => <Badge variant={m.available ? "success" : "outline"}>{t_i18n(m.available ? "Available" : "Unavailable")}</Badge>,
      sortValue: (m) => (m.available ? 1 : 0),
      csv: (m) => m.status ?? "",
    },
    { key: "context", header: "Context", width: 110, align: "right", cell: (m) => formatTokens(m.context_window, intl.locale), sortValue: (m) => m.context_window ?? 0, csv: (m) => m.context_window ?? "" },
    { key: "max_output", header: "Max output", width: 110, align: "right", hideable: true, cell: (m) => formatTokens(m.max_output_tokens, intl.locale), sortValue: (m) => m.max_output_tokens ?? 0, csv: (m) => m.max_output_tokens ?? "" },
    { key: "input", header: "Input / 1M", width: 110, align: "right", cell: (m) => formatPerMillion(m.input_per_million), sortValue: (m) => m.input_per_million ?? -1, csv: (m) => m.input_per_million ?? "" },
    { key: "output", header: "Output / 1M", width: 110, align: "right", cell: (m) => formatPerMillion(m.output_per_million), sortValue: (m) => m.output_per_million ?? -1, csv: (m) => m.output_per_million ?? "" },
    {
      key: "released",
      header: "Released",
      width: 120,
      hideable: true,
      cell: (m) => {
        const at = m.release_date ? Date.parse(m.release_date) : Number.NaN;
        return Number.isNaN(at) ? (
          <span className="text-default-secondary">—</span>
        ) : (
          <span className="whitespace-nowrap text-default-secondary">{intl.formatDate(at, { dateStyle: "medium" })}</span>
        );
      },
      sortValue: (m) => m.release_date ?? "",
      firstSort: "desc",
      csv: (m) => m.release_date ?? "",
    },
    {
      key: "offered",
      header: "Offered",
      width: OFFERED_COLUMN_WIDTH,
      interactive: feed.editable,
      // A decision model has no chat form: offered, it could become the chat
      // default. The provider serves it on System One all the same.
      cell: (m) =>
        m.kind === "decision" ? (
          <Tip content={t_i18n(KIND_HINTS.decision)}>
            <span className="content-caption text-default-secondary">{t_i18n("Classify only")}</span>
          </Tip>
        ) : (
          <OfferedModelCell feed={feed} modelId={m.id} />
        ),
      sortValue: (m) => feed.selected.has(m.id),
      csv: (m) => feed.selected.has(m.id),
    },
  ];

  return (
    <div className="space-y-6">
      {overview.data && <FeedProviderCard integration={integration} status={overview.data} feed={feed} copy={MERAGPT_FEED_COPY} />}
      {overview.data?.key_error && <ConsoleErrorNote error={overview.data.key_error} />}
      {overview.error && <ConsoleErrorNote error={overview.error as Error} />}
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="flex items-center gap-2 text-base">
            <Icon name="boxes" size={16} className="text-accent" />
            {t_i18n("Models")}
          </CardTitle>
          <CardDescription>
            {t_i18n("MeraGPT's small models, one job each, priced per million tokens. Chat models answer on the chat completions route; the decision model serves the flows' Classify nodes.")}
          </CardDescription>
        </CardHeader>
        <CardContent>
          {models.error ? (
            <ConsoleErrorNote error={models.error as Error} />
          ) : (
            <DataTable
              rows={rows}
              columns={columns}
              layout="fixed"
              isLoading={models.isLoading}
              rowKey={(m) => m.id}
              defaultSort={{ key: "name", direction: "asc" }}
              searchFields={(m) => [m.id, m.name ?? "", m.description ?? ""]}
              searchPlaceholder={t_i18n("Search models...")}
              filters={kindFilters}
              exportName="meragpt-models"
              urlKey="mgm_"
              storageKey="meragpt-models"
              emptyLabel={t_i18n("No models available yet")}
              rowTestId="meragpt-model-row"
              rowClassName={(m) => (feed.selected.has(m.id) ? "bg-accent/[0.04]" : undefined)}
            />
          )}
        </CardContent>
      </Card>
      <FeedSaveBar feed={feed} />
      {feed.dialogs}
    </div>
  );
}

/**
 * On the integration's Overview: whether the platform MeraGPT LLM provider
 * runs on this integration, and the way to the Models tab. Reads the console
 * overview the tabs read (same query); nothing while it loads, when it fails or
 * with AI off - the console tabs say why.
 */
export function MeraGPTPlatformProviderCard({ integration }: { integration: Integration }) {
  const aiOff = useAiActionDisabled();
  const overview = useMeraGPTOverview(integration.id, !aiOff);
  if (aiOff || !overview.data) return null;
  return <PlatformProviderOverviewCard integration={integration} status={overview.data} copy={MERAGPT_FEED_COPY} />;
}
