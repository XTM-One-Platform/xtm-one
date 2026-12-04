import { useMemo } from "react";
import { Icon } from "@filigran/design-system";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { Tip } from "@/components/ui/tooltip";
import { AiDisabledNotice } from "@/components/ui/ai-disabled";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import {
  OVHCLOUD_AI_ENDPOINTS_CONSOLE,
  useOVHcloudAIEndpointsModels,
  useOVHcloudAIEndpointsOverview,
} from "@/hooks/api/useOVHcloudAIEndpointsApi";
import { useFormatter } from "@/i18n";
import type {
  Integration,
  OVHcloudAIEndpointsConsoleError,
  OVHcloudAIEndpointsModel,
  OVHcloudAIEndpointsModelKind,
} from "@/types";
import { formatPerMillion, formatTokens } from "../openrouter/openrouter-console";
import { FeedProviderCard } from "../platform-provider/FeedProviderCard";
import { FeedSaveBar, OFFERED_COLUMN_WIDTH, OfferedModelCell } from "../platform-provider/OfferedModelCell";
import { PlatformProviderOverviewCard } from "../platform-provider/PlatformProviderOverviewCard";
import { useProviderFeed } from "../platform-provider/useProviderFeed";
import { isOfferable, KIND_HINTS, KIND_LABELS, OVHCLOUD_AI_ENDPOINTS_FEED_COPY } from "./ovhcloud-ai-endpoints-console";

/** A part of the console OVHcloud refused, in the fixed sentence the API answers with. */
function ConsoleErrorNote({ error }: { error: OVHcloudAIEndpointsConsoleError | { message: string } }) {
  return (
    <p className="rounded-sm bg-feedback-error-primary/10 px-3 py-2 content-compact text-feedback-error-primary">{error.message}</p>
  );
}

const KIND_FILTERS: DataTableFilter<OVHcloudAIEndpointsModel>[] = [
  { key: "kind", label: "Kind", values: (m) => [m.kind] },
  { key: "vendor", label: "Vendor", values: (m) => (m.owned_by ? [m.owned_by] : []) },
];

const KIND_BADGES: Record<OVHcloudAIEndpointsModelKind, "outline" | "cyan" | "secondary"> = {
  chat: "outline",
  embedding: "cyan",
  other: "secondary",
};

// ---------------------------------------------------------------------------
// OVHcloud AI Endpoints models - sub-page under /integrations/:id/models: the
// AI Endpoints catalog (open models, their vendors, prices and windows) and
// the chat models the platform OVHcloud AI Endpoints LLM provider this
// integration feeds offers.
// ---------------------------------------------------------------------------
export function OVHcloudAIEndpointsModelsTab({ integration }: { integration: Integration }) {
  const { t_i18n, intl } = useFormatter();
  const aiOff = useAiActionDisabled();
  const overview = useOVHcloudAIEndpointsOverview(integration.id, !aiOff);
  const models = useOVHcloudAIEndpointsModels(integration.id, !aiOff);
  const rows = useMemo(() => models.data?.models ?? [], [models.data]);
  const catalogOrder = useMemo(() => rows.filter((m) => isOfferable(m.kind)).map((m) => m.id), [rows]);
  const feed = useProviderFeed(OVHCLOUD_AI_ENDPOINTS_CONSOLE, integration.id, overview.data, catalogOrder, OVHCLOUD_AI_ENDPOINTS_FEED_COPY);
  // The vendors' options come from the rows; the kinds' are translated.
  const filters = useMemo(
    () =>
      KIND_FILTERS.map((filter) =>
        filter.key === "kind"
          ? {
              ...filter,
              options: (Object.keys(KIND_LABELS) as OVHcloudAIEndpointsModelKind[]).map((kind) => ({ value: kind, label: t_i18n(KIND_LABELS[kind]) })),
            }
          : filter,
      ),
    [t_i18n],
  );
  if (aiOff) return <AiDisabledNotice />;

  const columns: DataTableColumn<OVHcloudAIEndpointsModel>[] = [
    {
      key: "name",
      header: "Model",
      width: 280,
      cell: (m) => <span className="block truncate font-mono-plex font-medium">{m.id}</span>,
      sortValue: (m) => m.id.toLowerCase(),
      firstSort: "asc",
      csv: (m) => m.id,
    },
    {
      key: "vendor",
      header: "Vendor",
      width: 150,
      cell: (m) => <span className="block truncate text-default-secondary">{m.owned_by ?? "—"}</span>,
      sortValue: (m) => (m.owned_by ?? "").toLowerCase(),
      csv: (m) => m.owned_by ?? "",
    },
    {
      key: "kind",
      header: "Kind",
      width: 180,
      cell: (m) => (
        <Tip content={t_i18n(KIND_HINTS[m.kind])}>
          <Badge variant={KIND_BADGES[m.kind]} className="whitespace-nowrap">{t_i18n(KIND_LABELS[m.kind])}</Badge>
        </Tip>
      ),
      sortValue: (m) => m.kind,
      csv: (m) => m.kind,
    },
    { key: "context", header: "Context", width: 110, align: "right", cell: (m) => formatTokens(m.context_window, intl.locale), sortValue: (m) => m.context_window ?? 0, csv: (m) => m.context_window ?? "" },
    { key: "max_output", header: "Max output", width: 110, align: "right", hideable: true, cell: (m) => formatTokens(m.max_output_tokens, intl.locale), sortValue: (m) => m.max_output_tokens ?? 0, csv: (m) => m.max_output_tokens ?? "" },
    { key: "input", header: "Input / 1M", width: 110, align: "right", cell: (m) => formatPerMillion(m.input_per_million), sortValue: (m) => m.input_per_million ?? -1, csv: (m) => m.input_per_million ?? "" },
    { key: "output", header: "Output / 1M", width: 110, align: "right", cell: (m) => formatPerMillion(m.output_per_million), sortValue: (m) => m.output_per_million ?? -1, csv: (m) => m.output_per_million ?? "" },
    {
      key: "added",
      header: "Date added",
      width: 120,
      hideable: true,
      cell: (m) => {
        const at = m.created ? Date.parse(m.created) : Number.NaN;
        return Number.isNaN(at) ? (
          <span className="text-default-secondary">—</span>
        ) : (
          <span className="whitespace-nowrap text-default-secondary">{intl.formatDate(at, { dateStyle: "medium" })}</span>
        );
      },
      sortValue: (m) => m.created ?? "",
      firstSort: "desc",
      csv: (m) => m.created ?? "",
    },
    {
      key: "offered",
      header: "Offered",
      width: OFFERED_COLUMN_WIDTH,
      interactive: feed.editable,
      // An embedding model writes no text: offered, it could become the chat
      // default. Settings > AI and models picks it as the embedding model instead.
      cell: (m) =>
        isOfferable(m.kind) ? (
          <OfferedModelCell feed={feed} modelId={m.id} />
        ) : (
          <Tip content={t_i18n(KIND_HINTS[m.kind])}>
            <span className="content-caption text-default-secondary">{t_i18n(m.kind === "embedding" ? "Embeddings only" : "Not for chat")}</span>
          </Tip>
        ),
      sortValue: (m) => feed.selected.has(m.id),
      csv: (m) => feed.selected.has(m.id),
    },
  ];

  return (
    <div className="space-y-6">
      {overview.data && <FeedProviderCard integration={integration} status={overview.data} feed={feed} copy={OVHCLOUD_AI_ENDPOINTS_FEED_COPY} />}
      {overview.data?.key_error && <ConsoleErrorNote error={overview.data.key_error} />}
      {overview.error && <ConsoleErrorNote error={overview.error as Error} />}
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="flex items-center gap-2 text-base">
            <Icon name="boxes" size={16} className="text-accent" />
            {t_i18n("Models")}
          </CardTitle>
          <CardDescription>
            {t_i18n("The open models OVHcloud AI Endpoints serves from Europe, priced per million tokens. Chat models answer on the OpenAI-compatible chat completions route; embedding models are picked in Settings > AI and models.")}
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
              searchFields={(m) => [m.id, m.owned_by ?? ""]}
              searchPlaceholder={t_i18n("Search models...")}
              filters={filters}
              exportName="ovhcloud-ai-endpoints-models"
              urlKey="ovm_"
              storageKey="ovhcloud-ai-endpoints-models"
              emptyLabel={t_i18n("No models available yet")}
              rowTestId="ovhcloud-ai-endpoints-model-row"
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
 * On the integration's Overview: whether the platform OVHcloud AI Endpoints
 * LLM provider runs on this integration, and the way to the Models tab. Reads
 * the console overview the tab reads (same query); nothing while it loads,
 * when it fails or with AI off - the Models tab says why.
 */
export function OVHcloudAIEndpointsPlatformProviderCard({ integration }: { integration: Integration }) {
  const aiOff = useAiActionDisabled();
  const overview = useOVHcloudAIEndpointsOverview(integration.id, !aiOff);
  if (aiOff || !overview.data) return null;
  return <PlatformProviderOverviewCard integration={integration} status={overview.data} copy={OVHCLOUD_AI_ENDPOINTS_FEED_COPY} />;
}
