import { useMemo, useState } from "react";
import { Icon } from "@filigran/design-system";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { CompactFigure } from "@/components/ui/compact-figure";
import { CopyIconButton } from "@/components/ui/copy-icon-button";
import { DataTable, type DataTableColumn, type DataTableFilter } from "@/components/ui/data-table";
import { DateFilterInput } from "@/components/ui/date-filter-input";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Tip } from "@/components/ui/tooltip";
import { AiDisabledNotice } from "@/components/ui/ai-disabled";
import { PageSkeleton } from "@/components/ui/skeleton";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { useToast } from "@/components/ui/toast";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import {
  useAbliterationOverview,
  useAbliterationProjectKeys,
  useAbliterationProjects,
  useCreateAbliterationKey,
  useRevokeAbliterationKey,
  useSetAbliterationSpendLimit,
} from "@/hooks/api/useAbliterationApi";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import type { AbliterationApiKey, AbliterationProject, Integration } from "@/types";
import { expiryFromDateInput } from "../openrouter/openrouter-console";
import { ConsoleErrorNote, SpendLimitDialog } from "./AbliterationUsageTab";

/** A key's or a project's status, as a badge tone. */
const STATUS_TONES: Record<string, "success" | "warning" | "destructive" | "outline"> = {
  active: "success",
  archived: "outline",
  suspended: "warning",
  revoked: "destructive",
  expired: "outline",
};

/** The status filter both tables of this tab offer. */
const STATUS_FILTERS: DataTableFilter<{ status: string | null }>[] = [
  { key: "status", label: "Status", values: (row) => (row.status ? [row.status] : []) },
];

function DateCell({ iso }: { iso: string | null }) {
  const { intl } = useFormatter();
  if (!iso) return <span className="text-default-secondary">—</span>;
  const at = Date.parse(iso);
  if (Number.isNaN(at)) return <span className="text-default-secondary">{iso}</span>;
  return <span className="whitespace-nowrap text-default-secondary">{intl.formatDate(at, { dateStyle: "medium" })}</span>;
}

function CreateKeyDialog({
  open, busy, onClose, onCreate,
}: {
  open: boolean;
  busy: boolean;
  onClose: () => void;
  onCreate: (name: string, expiresAt: string | null) => void;
}) {
  const { t_i18n } = useFormatter();
  const [name, setName] = useState("");
  const [expires, setExpires] = useState("");
  return (
    <Dialog open={open} onOpenChange={(next) => !next && onClose()}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{t_i18n("Create a Project API key")}</DialogTitle>
          <DialogDescription>
            {t_i18n("The key is created in the project on Abliteration and shown once: copy it before you close the dialog that follows.")}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          <div className="space-y-1.5">
            <Label htmlFor="abliteration-key-name">{t_i18n("Name")}</Label>
            <Input id="abliteration-key-name" aria-label={t_i18n("Name")} value={name} maxLength={120} onChange={(e) => setName(e.target.value)} />
          </div>
          <div className="space-y-1.5">
            <Label id="abliteration-key-expires-label" htmlFor="abliteration-key-expires">{t_i18n("Expires on (optional)")}</Label>
            <DateFilterInput
              id="abliteration-key-expires"
              aria-labelledby="abliteration-key-expires-label"
              aria-describedby="abliteration-key-expires-help"
              className="w-full"
              value={expires}
              onChange={setExpires}
            />
            <p id="abliteration-key-expires-help" className="content-caption text-default-secondary">
              {t_i18n("The key stops working at the end of this day; empty keeps it until it is revoked.")}
            </p>
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="ghost" onClick={onClose} disabled={busy}>{t_i18n("Cancel")}</Button>
            <Button disabled={busy || !name.trim()} onClick={() => onCreate(name.trim(), expiryFromDateInput(expires))}>
              {t_i18n("Create key")}
            </Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function SecretDialog({ secret, onClose }: { secret: string | null; onClose: () => void }) {
  const { t_i18n } = useFormatter();
  return (
    <Dialog open={!!secret} onOpenChange={(next) => !next && onClose()}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>{t_i18n("Copy the new key now")}</DialogTitle>
          <DialogDescription>
            {t_i18n("Abliteration shows it once and this platform does not keep it: once this dialog is closed it cannot be read again.")}
          </DialogDescription>
        </DialogHeader>
        <div className="flex items-center gap-2 rounded-sm bg-elevation-hover px-3 py-2">
          <code className="min-w-0 flex-1 break-all font-mono-plex content-compact">{secret}</code>
          {secret && <CopyIconButton value={secret} label={t_i18n("Copy the key")} />}
        </div>
        <div className="flex justify-end">
          <Button onClick={onClose}>{t_i18n("I have copied it")}</Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function ProjectKeysCard({ integration, project, canManage }: { integration: Integration; project: AbliterationProject; canManage: boolean }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const [ConfirmEl, confirm] = useConfirm();
  const keys = useAbliterationProjectKeys(integration.id, project.id);
  const create = useCreateAbliterationKey(integration.id, project.id);
  const revoke = useRevokeAbliterationKey(integration.id, project.id);
  const [creating, setCreating] = useState(false);
  const [secret, setSecret] = useState<string | null>(null);
  const failed = (title: string) => (error: Error) => toast({ title: t_i18n(title), description: error.message, variant: "error" });

  const doRevoke = async (key: AbliterationApiKey) => {
    const confirmed = await confirm({
      title: "Revoke this API key?",
      description: "Everything that calls Abliteration with it fails from now on, this integration included if it runs on it. This cannot be undone.",
      confirmLabel: "Revoke",
    });
    if (!confirmed) return;
    revoke.mutate(key.id, {
      onSuccess: () => toast({ title: t_i18n("API key revoked"), variant: "success" }),
      onError: failed("The key could not be revoked"),
    });
  };

  const columns: DataTableColumn<AbliterationApiKey>[] = [
    { key: "name", header: "Name", width: 200, cell: (k) => <span className="block truncate">{k.name ?? "—"}</span>, sortValue: (k) => (k.name ?? "").toLowerCase(), csv: (k) => k.name ?? "" },
    { key: "value", header: "Key", width: 160, cell: (k) => <span className="font-mono-plex content-compact">{k.redacted_value ?? "—"}</span> },
    { key: "status", header: "Status", width: 110, cell: (k) => (k.status ? <Badge variant={STATUS_TONES[k.status] ?? "outline"}>{k.status}</Badge> : "—"), sortValue: (k) => k.status ?? "", csv: (k) => k.status ?? "" },
    { key: "last_used", header: "Last used", width: 130, cell: (k) => <DateCell iso={k.last_used_at} />, sortValue: (k) => k.last_used_at ?? "", csv: (k) => k.last_used_at ?? "" },
    { key: "expires", header: "Expires", width: 130, hideable: true, cell: (k) => <DateCell iso={k.expires_at} />, sortValue: (k) => k.expires_at ?? "", csv: (k) => k.expires_at ?? "" },
    ...(canManage
      ? [{
          key: "actions",
          header: "",
          width: 56,
          align: "right" as const,
          cell: (k: AbliterationApiKey) =>
            k.status === "active" ? (
              <Tip content={t_i18n("Revoke")}>
                <Button variant="ghost" size="icon" aria-label={t_i18n("Revoke {name}", { name: k.name ?? k.id })} onClick={() => doRevoke(k)} disabled={revoke.isPending}>
                  <Icon name="trash-2" size={16} />
                </Button>
              </Tip>
            ) : null,
        }]
      : []),
  ];

  return (
    <Card>
      {ConfirmEl}
      <CardHeader className="pb-3">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1.5">
            <CardTitle className="flex items-center gap-2 text-base">
              <Icon name="key-round" size={16} className="text-accent" />
              {t_i18n("API keys of {project}", { project: project.name ?? project.id })}
            </CardTitle>
            <CardDescription>{t_i18n("The ak_ keys that run models for this project. Their secrets are never shown again after creation.")}</CardDescription>
          </div>
          {canManage && (
            <Button size="sm" onClick={() => setCreating(true)}>
              <Icon name="plus" size={16} />
              {t_i18n("Create key")}
            </Button>
          )}
        </div>
      </CardHeader>
      <CardContent>
        {keys.error ? (
          <ConsoleErrorNote error={keys.error as Error} />
        ) : (
          <DataTable
            rows={keys.data?.keys ?? []}
            columns={columns}
            layout="fixed"
            isLoading={keys.isLoading}
            rowKey={(k) => k.id}
            searchFields={(k) => [k.name ?? "", k.redacted_value ?? ""]}
            searchPlaceholder={t_i18n("Search keys...")}
            filters={STATUS_FILTERS as DataTableFilter<AbliterationApiKey>[]}
            defaultSort={{ key: "name", direction: "asc" }}
            exportName="abliteration-project-keys"
            urlKey="abk_"
            storageKey="abliteration-project-keys"
            emptyLabel={t_i18n("No API key in this project")}
          />
        )}
      </CardContent>
      {creating && (
        <CreateKeyDialog
          open
          busy={create.isPending}
          onClose={() => setCreating(false)}
          onCreate={(name, expiresAt) =>
            create.mutate(
              { name, expires_at: expiresAt },
              {
                onSuccess: (created) => {
                  setCreating(false);
                  setSecret(created.secret);
                },
                onError: failed("The key could not be created"),
              },
            )
          }
        />
      )}
      <SecretDialog secret={secret} onClose={() => setSecret(null)} />
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Abliteration projects - sub-page under /integrations/:id/projects: each
// project with its cost and monthly spend limit, and the API keys of the one
// picked. Creating, revoking and limits are for the account holder.
// ---------------------------------------------------------------------------
export function AbliterationProjectsTab({ integration }: { integration: Integration }) {
  const { t_i18n } = useFormatter();
  const nf = useNumberFormat();
  const { toast } = useToast();
  const aiOff = useAiActionDisabled();
  const [includeArchived, setIncludeArchived] = useState(false);
  const overview = useAbliterationOverview(integration.id, !aiOff);
  const projects = useAbliterationProjects(integration.id, includeArchived, !aiOff);
  const setLimit = useSetAbliterationSpendLimit(integration.id);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [limitFor, setLimitFor] = useState<AbliterationProject | null>(null);
  const canManage = !!overview.data?.can_manage_account;

  const columns = useMemo<DataTableColumn<AbliterationProject>[]>(() => [
    {
      key: "name",
      header: "Project",
      width: 240,
      cell: (p) => <span className="block truncate">{p.name ?? p.id}</span>,
      sortValue: (p) => (p.name ?? p.id).toLowerCase(),
      firstSort: "asc",
      csv: (p) => p.name ?? p.id,
    },
    { key: "status", header: "Status", width: 110, cell: (p) => (p.status ? <Badge variant={STATUS_TONES[p.status] ?? "outline"}>{p.status}</Badge> : "—"), sortValue: (p) => p.status ?? "", csv: (p) => p.status ?? "" },
    {
      key: "cost",
      header: "Cost, last 30 days",
      align: "right",
      width: 150,
      cell: (p) => <CompactFigure exact={nf.exactMoney(p.cost_usd)}>{nf.money(p.cost_usd)}</CompactFigure>,
      sortValue: (p) => p.cost_usd,
      csv: (p) => p.cost_usd,
    },
    {
      key: "limit",
      header: "Monthly limit",
      align: "right",
      width: 170,
      cell: (p) => (
        <span className="inline-flex items-center gap-2">
          <span>{p.spend_limit?.amount_usd != null ? nf.money(p.spend_limit.amount_usd) : "—"}</span>
          {canManage && (
            <Button variant="ghost" size="sm" onClick={() => setLimitFor(p)}>{p.spend_limit ? t_i18n("Change") : t_i18n("Set")}</Button>
          )}
        </span>
      ),
      sortValue: (p) => p.spend_limit?.amount_usd ?? -1,
      csv: (p) => p.spend_limit?.amount_usd ?? "",
    },
    { key: "created", header: "Created", width: 130, hideable: true, cell: (p) => <DateCell iso={p.created_at} />, sortValue: (p) => p.created_at ?? "", csv: (p) => p.created_at ?? "" },
  ], [nf, canManage, t_i18n]);

  if (aiOff) return <AiDisabledNotice />;
  if (projects.isLoading) return <PageSkeleton cards={2} />;
  if (projects.error || !projects.data) {
    return <ConsoleErrorNote error={(projects.error as Error) ?? { message: t_i18n("The Abliteration projects could not be read.") }} />;
  }
  const selected = projects.data.projects.find((p) => p.id === selectedId) ?? null;
  const failed = (title: string) => (error: Error) => toast({ title: t_i18n(title), description: error.message, variant: "error" });
  const changeLimit = (project: AbliterationProject, amountUsd: number | null, alertThresholdPercent?: number | null) =>
    setLimit.mutate(
      { projectId: project.id, amountUsd, alertThresholdPercent },
      {
        onSuccess: () => {
          setLimitFor(null);
          toast({ title: t_i18n(amountUsd === null ? "Spend limit removed" : "Spend limit saved"), variant: "success" });
        },
        onError: failed("The spend limit could not be saved"),
      },
    );

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="space-y-1.5">
              <CardTitle className="flex items-center gap-2 text-base">
                <Icon name="folder" size={16} className="text-accent" />
                {t_i18n("Projects")}
              </CardTitle>
              <CardDescription>{t_i18n("Pick a project to see and manage its API keys.")}</CardDescription>
            </div>
            <label className="flex items-center gap-2 content-compact">
              <span>{t_i18n("Show archived projects")}</span>
              <Switch checked={includeArchived} onCheckedChange={setIncludeArchived} />
            </label>
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          {projects.data.limits_error && <ConsoleErrorNote error={projects.data.limits_error} />}
          {projects.data.costs_error && <ConsoleErrorNote error={projects.data.costs_error} />}
          <DataTable
            rows={projects.data.projects}
            columns={columns}
            layout="fixed"
            rowKey={(p) => p.id}
            onRowClick={(p) => setSelectedId(p.id)}
            filters={STATUS_FILTERS as DataTableFilter<AbliterationProject>[]}
            defaultSort={{ key: "cost", direction: "desc" }}
            searchFields={(p) => [p.name ?? "", p.id]}
            searchPlaceholder={t_i18n("Search projects...")}
            exportName="abliteration-projects"
            urlKey="abp_"
            storageKey="abliteration-projects"
            emptyLabel={t_i18n("No project in this organization")}
          />
          {projects.data.truncated && (
            <p className="content-caption text-default-secondary">{t_i18n("The organization has more projects than this page lists.")}</p>
          )}
        </CardContent>
      </Card>
      {selected && <ProjectKeysCard key={selected.id} integration={integration} project={selected} canManage={canManage} />}
      {limitFor && (
        <SpendLimitDialog
          open
          title={t_i18n("Spend limit of {project}", { project: limitFor.name ?? limitFor.id })}
          current={limitFor.spend_limit}
          busy={setLimit.isPending}
          onClose={() => setLimitFor(null)}
          onSave={(amount, alert) => changeLimit(limitFor, amount, alert)}
          onRemove={() => changeLimit(limitFor, null)}
        />
      )}
    </div>
  );
}
