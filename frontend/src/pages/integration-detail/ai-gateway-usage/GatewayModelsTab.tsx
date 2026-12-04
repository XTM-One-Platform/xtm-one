import { AiDisabledNotice } from "@/components/ui/ai-disabled";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { PageSkeleton } from "@/components/ui/skeleton";
import { useGatewayModels } from "@/hooks/api/useAiGatewayUsageApi";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useFormatter } from "@/i18n";
import type { GatewayModel, Integration } from "@/types";
import { Count, GatewayErrorNote } from "./gateway-usage-shared";

function Lifecycle({ model }: { model: GatewayModel }) {
  const { t_i18n } = useFormatter();
  if (!model.deprecated && !model.retires_at) return <span className="text-default-secondary">—</span>;
  return (
    <div className="space-y-1">
      {model.deprecated && <Badge variant="warning">{t_i18n("Deprecated")}</Badge>}
      {model.retires_at && <p className="content-caption text-default-secondary">{t_i18n("Retires {date}", { date: model.retires_at })}</p>}
      {model.replacement && <p className="content-caption text-default-secondary">{t_i18n("Replaced by {model}", { model: model.replacement })}</p>}
    </div>
  );
}

const COLUMNS: DataTableColumn<GatewayModel>[] = [
  {
    key: "model",
    header: "Model",
    cell: (m) => <span className="whitespace-nowrap font-mono-plex">{m.id}</span>,
    sortValue: (m) => m.id.toLowerCase(),
    firstSort: "asc",
    csv: (m) => m.id,
  },
  {
    key: "provider",
    header: "Provider",
    hideable: true,
    cell: (m) => <span className="text-default-secondary">{m.provider ?? "—"}</span>,
    sortValue: (m) => (m.provider ?? "").toLowerCase(),
    csv: (m) => m.provider,
  },
  {
    key: "types",
    header: "Types",
    hideable: true,
    cell: (m) => <span className="text-default-secondary">{m.types.join(", ") || "—"}</span>,
    sortValue: (m) => m.types.join(", "),
    csv: (m) => m.types.join(", "),
  },
  {
    key: "context",
    header: "Context window",
    align: "right",
    hideable: true,
    cell: (m) => <Count value={m.context_window} />,
    sortValue: (m) => m.context_window,
    csv: (m) => m.context_window,
  },
  {
    key: "default_for",
    header: "Default for",
    hideable: true,
    cell: (m) =>
      m.default_for.length === 0 ? (
        <span className="text-default-secondary">—</span>
      ) : (
        <div className="flex flex-wrap gap-1">
          {m.default_for.map((use) => <Badge key={use} variant="cyan">{use}</Badge>)}
        </div>
      ),
    sortValue: (m) => m.default_for.join(", "),
    csv: (m) => m.default_for.join(", "),
  },
  {
    key: "lifecycle",
    header: "Lifecycle",
    hideable: true,
    cell: (m) => <Lifecycle model={m} />,
    sortValue: (m) => m.retires_at,
    csv: (m) => m.retires_at,
  },
];

const FILTERS: DataTableFilter<GatewayModel>[] = [
  { key: "provider", label: "Provider", values: (m) => (m.provider ? [m.provider] : []) },
  { key: "types", label: "Types", values: (m) => m.types },
];

/** The models the gateway offers this platform - sub-page under /integrations/:id/models. */
export function GatewayModelsTab({ integration }: { integration: Integration }) {
  const { t_i18n } = useFormatter();
  const aiOff = useAiActionDisabled();
  const models = useGatewayModels(integration.id, !aiOff);

  if (aiOff) return <AiDisabledNotice />;
  if (models.isLoading) return <PageSkeleton cards={2} />;
  if (models.error || !models.data) {
    return <GatewayErrorNote message={(models.error as Error | null)?.message ?? t_i18n("The AI Gateway models could not be read.")} />;
  }
  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="text-base">{t_i18n("Available models")}</CardTitle>
        <CardDescription>{t_i18n("The models the gateway offers your calls from this platform, under its policies.")}</CardDescription>
      </CardHeader>
      <CardContent>
        <DataTable
          rows={models.data.models}
          columns={COLUMNS}
          rowKey={(m) => `${m.provider ?? ""}/${m.id}`}
          defaultSort={{ key: "model", direction: "asc" }}
          searchFields={(m) => [m.id, m.provider ?? ""]}
          searchPlaceholder={t_i18n("Search models...")}
          filters={FILTERS}
          exportName="gateway-models"
          urlKey="gwm_"
          storageKey="gateway-models"
          emptyLabel={t_i18n("The gateway offers no model to this platform.")}
          rowTestId="gateway-model-row"
        />
      </CardContent>
    </Card>
  );
}
