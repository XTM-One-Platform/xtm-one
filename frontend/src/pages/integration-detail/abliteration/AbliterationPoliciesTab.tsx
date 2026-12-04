import { useMemo } from "react";
import { Link } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { Tip } from "@/components/ui/tooltip";
import { AiDisabledNotice } from "@/components/ui/ai-disabled";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useAbliterationModels, useAbliterationOverview, useAbliterationPolicies } from "@/hooks/api/useAbliterationApi";
import { useFormatter } from "@/i18n";
import type { AbliterationModel, AbliterationPolicy, Integration } from "@/types";
import { formatPerMillion, formatTokens } from "../openrouter/openrouter-console";
import { FeedProviderCard } from "../platform-provider/FeedProviderCard";
import { FeedSaveBar, OFFERED_COLUMN_WIDTH, OfferedModelCell } from "../platform-provider/OfferedModelCell";
import { PlatformProviderOverviewCard } from "../platform-provider/PlatformProviderOverviewCard";
import { useProviderFeed } from "../platform-provider/useProviderFeed";
import { ABLITERATION_FEED_COPY } from "./abliteration-console";
import { ConsoleErrorNote } from "./AbliterationUsageTab";

/** A policy's lifecycle state, as a label and a tone; every label is a catalog key. @i18n-keys */
const POLICY_STATE_LABELS = {
  draft: "Draft",
  monitoring: "Monitoring",
  enforcing: "Enforcing",
  paused: "Paused",
} as const satisfies Record<NonNullable<AbliterationPolicy["state"]>, string>;

const POLICY_STATE_TONES: Record<NonNullable<AbliterationPolicy["state"]>, "success" | "warning" | "outline" | "cyan"> = {
  draft: "outline",
  monitoring: "cyan",
  enforcing: "success",
  paused: "warning",
};

const POLICY_FILTERS: DataTableFilter<AbliterationPolicy>[] = [
  { key: "state", label: "State", values: (p) => (p.state ? [p.state] : []) },
];

// ---------------------------------------------------------------------------
// Abliteration policies - sub-page under /integrations/:id/policies: the
// organization's policies and their state. Editing them stays in the
// Abliteration Console, where they are written, tested and published.
// ---------------------------------------------------------------------------
export function AbliterationPoliciesTab({ integration }: { integration: Integration }) {
  const { t_i18n, intl } = useFormatter();
  const aiOff = useAiActionDisabled();
  const policies = useAbliterationPolicies(integration.id, !aiOff);
  if (aiOff) return <AiDisabledNotice />;
  const columns: DataTableColumn<AbliterationPolicy>[] = [
    {
      key: "name",
      header: "Policy",
      width: 260,
      cell: (p) => (
        <Tip content={p.description || p.name || p.id}>
          <span className="block truncate">{p.name ?? p.id}</span>
        </Tip>
      ),
      sortValue: (p) => (p.name ?? "").toLowerCase(),
      firstSort: "asc",
      csv: (p) => p.name ?? "",
    },
    {
      key: "state",
      header: "State",
      width: 140,
      cell: (p) => (p.state ? <Badge variant={POLICY_STATE_TONES[p.state]}>{t_i18n(POLICY_STATE_LABELS[p.state])}</Badge> : "—"),
      sortValue: (p) => p.state ?? "",
      csv: (p) => p.state ?? "",
    },
    {
      key: "version",
      header: "Published version",
      width: 150,
      align: "right",
      cell: (p) => (
        <span className="inline-flex items-center gap-2">
          {p.has_unpublished_changes && <Badge variant="outline">{t_i18n("Unpublished changes")}</Badge>}
          <span>{p.current_version ?? "—"}</span>
        </span>
      ),
      sortValue: (p) => p.current_version ?? -1,
      csv: (p) => p.current_version ?? "",
    },
    {
      key: "updated",
      header: "Updated",
      width: 140,
      hideable: true,
      cell: (p) => <span className="whitespace-nowrap text-default-secondary">{p.updated_at ? intl.formatDate(Date.parse(p.updated_at), { dateStyle: "medium" }) : "—"}</span>,
      sortValue: (p) => p.updated_at ?? "",
      csv: (p) => p.updated_at ?? "",
    },
  ];
  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 text-base">
          <Icon name="shield-check" size={16} className="text-accent" />
          {t_i18n("Policies")}
        </CardTitle>
        <CardDescription>
          {t_i18n("What Abliteration monitors or blocks in requests and responses. Policies are written, tested and published in the Abliteration Console.")}
        </CardDescription>
      </CardHeader>
      <CardContent>
        {policies.error ? (
          <ConsoleErrorNote error={policies.error as Error} />
        ) : (
          <DataTable
            rows={policies.data?.policies ?? []}
            columns={columns}
            layout="fixed"
            isLoading={policies.isLoading}
            rowKey={(p) => p.id}
            defaultSort={{ key: "name", direction: "asc" }}
            searchFields={(p) => [p.name ?? "", p.description ?? ""]}
            searchPlaceholder={t_i18n("Search policies...")}
            filters={POLICY_FILTERS}
            exportName="abliteration-policies"
            urlKey="abpol_"
            storageKey="abliteration-policies"
            emptyLabel={t_i18n("No policy in this organization")}
          />
        )}
      </CardContent>
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Abliteration models - sub-page under /integrations/:id/models: the models the
// Project API key's project may use, with their prices and context windows, and
// the ones the platform Abliteration LLM provider this integration feeds offers.
// ---------------------------------------------------------------------------
export function AbliterationModelsTab({ integration }: { integration: Integration }) {
  const { t_i18n, intl } = useFormatter();
  const aiOff = useAiActionDisabled();
  const overview = useAbliterationOverview(integration.id, !aiOff);
  const hasProjectKey = !!overview.data?.has_project_key;
  const models = useAbliterationModels(integration.id, !aiOff && hasProjectKey);
  const rows = useMemo(() => models.data?.models ?? [], [models.data]);
  const catalogOrder = useMemo(() => rows.map((m) => m.id), [rows]);
  const feed = useProviderFeed("abliteration", integration.id, overview.data, catalogOrder, ABLITERATION_FEED_COPY);
  if (aiOff) return <AiDisabledNotice />;
  const columns: DataTableColumn<AbliterationModel>[] = [
    {
      key: "name",
      header: "Model",
      width: 260,
      cell: (m) => (
        <div className="min-w-0">
          <span className="block truncate">{m.name ?? m.id}</span>
          <span className="block truncate font-mono-plex content-caption text-default-secondary">{m.id}</span>
        </div>
      ),
      sortValue: (m) => (m.name ?? m.id).toLowerCase(),
      firstSort: "asc",
      csv: (m) => m.id,
    },
    {
      key: "access",
      header: "Access",
      width: 120,
      cell: (m) => <Badge variant={m.available && m.is_ready ? "success" : "outline"}>{t_i18n(m.available ? (m.is_ready ? "Available" : "Starting") : "Locked")}</Badge>,
      sortValue: (m) => (m.available ? 1 : 0),
    },
    { key: "context", header: "Context", width: 110, align: "right", cell: (m) => formatTokens(m.context_length, intl.locale), sortValue: (m) => m.context_length ?? 0, csv: (m) => m.context_length ?? "" },
    { key: "input", header: "Input / 1M", width: 110, align: "right", cell: (m) => formatPerMillion(m.prompt_per_million), sortValue: (m) => m.prompt_per_million ?? -1, csv: (m) => m.prompt_per_million ?? "" },
    { key: "cached", header: "Cached input / 1M", width: 140, align: "right", hideable: true, cell: (m) => formatPerMillion(m.cached_input_per_million), sortValue: (m) => m.cached_input_per_million ?? -1, csv: (m) => m.cached_input_per_million ?? "" },
    { key: "output", header: "Output / 1M", width: 110, align: "right", cell: (m) => formatPerMillion(m.completion_per_million), sortValue: (m) => m.completion_per_million ?? -1, csv: (m) => m.completion_per_million ?? "" },
    {
      key: "offered",
      header: "Offered",
      width: OFFERED_COLUMN_WIDTH,
      interactive: feed.editable,
      cell: (m) => <OfferedModelCell feed={feed} modelId={m.id} />,
      sortValue: (m) => feed.selected.has(m.id),
      csv: (m) => feed.selected.has(m.id),
    },
  ];
  return (
    <div className="space-y-6">
      {overview.data && <FeedProviderCard integration={integration} status={overview.data} feed={feed} copy={ABLITERATION_FEED_COPY} />}
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="flex items-center gap-2 text-base">
            <Icon name="boxes" size={16} className="text-accent" />
            {t_i18n("Models")}
          </CardTitle>
          <CardDescription>{t_i18n("The models the Project API key's project may use, priced per million tokens.")}</CardDescription>
        </CardHeader>
        <CardContent>
          {overview.data && !hasProjectKey ? (
            <div className="space-y-3 rounded-sm border border-dashed border-elevation-subtle-soft p-4 content-base text-default-secondary">
              <p>{t_i18n("The model list needs a Project API key (ak_...), which the Administration API does not take.")}</p>
              <Button asChild variant="secondary" size="sm">
                <Link to={`/integrations/${integration.id}/config`}>{t_i18n("Open Configuration")}</Link>
              </Button>
            </div>
          ) : models.error ? (
            <ConsoleErrorNote error={models.error as Error} />
          ) : (
            <DataTable
              rows={rows}
              columns={columns}
              layout="fixed"
              isLoading={models.isLoading || overview.isLoading}
              rowKey={(m) => m.id}
              defaultSort={{ key: "name", direction: "asc" }}
              searchFields={(m) => [m.id, m.name ?? ""]}
              searchPlaceholder={t_i18n("Search models...")}
              noFilters="A short catalog of models: the search and the sortable prices find one."
              exportName="abliteration-models"
              urlKey="abm_"
              storageKey="abliteration-models"
              emptyLabel={t_i18n("No model available to this key")}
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
 * On the integration's Overview: whether the platform Abliteration LLM provider
 * runs on this integration's Project API key, and the way to the Models tab.
 * Reads the console overview the tabs read (same query); nothing while it
 * loads, when it fails or with AI off - the console tabs say why.
 */
export function AbliterationPlatformProviderCard({ integration }: { integration: Integration }) {
  const aiOff = useAiActionDisabled();
  const overview = useAbliterationOverview(integration.id, !aiOff);
  if (aiOff || !overview.data) return null;
  return <PlatformProviderOverviewCard integration={integration} status={overview.data} copy={ABLITERATION_FEED_COPY} />;
}
