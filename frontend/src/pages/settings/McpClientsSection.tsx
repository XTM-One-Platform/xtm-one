// SPDX-License-Identifier: Apache-2.0

/**
 * Settings > Access and security > MCP clients: the applications registered to
 * sign people in over MCP, the registration of one by hand (whatever
 * self-registration allows) and its removal.
 */
import { useState } from "react";
import { Icon } from "@filigran/design-system";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { CopyIconButton } from "@/components/ui/copy-icon-button";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { InfoTip } from "@/components/ui/info-tip";
import { useToast } from "@/components/ui/toast";
import { Tip } from "@/components/ui/tooltip";
import { useRegisteredMcpClients, useRemoveMcpClient } from "@/hooks/api/useRegisteredMcpClientsApi";
import { useAuth } from "@/hooks/useAuth";
import { useRowRemovalFocus } from "@/hooks/useRowRemovalFocus";
import { useFormatter } from "@/i18n";
import { isNotFoundError } from "@/lib/api";
import { formatTimeAgo } from "@/lib/relative-time";
import type { RegisteredMcpClient } from "@/types";

import { RegisterMcpClientDialog } from "./RegisterMcpClientDialog";

/** @i18n-keys */
const KIND_LABELS = {
  admin_registered: "An administrator",
  self_registered: "Itself, not verified",
} as const satisfies Record<RegisteredMcpClient["kind"], string>;

export function McpClientsSection() {
  const { t_i18n, intl } = useFormatter();
  const { isAdmin } = useAuth();
  const { toast } = useToast();
  const { data: clients, isLoading, isError, refetch } = useRegisteredMcpClients(isAdmin);
  const removal = useRemoveMcpClient();
  const [confirmElement, confirm] = useConfirm();
  const { cardRef, titleRef, neighboursOf, focusFirstOf } = useRowRemovalFocus(removal.isPending);
  const [registering, setRegistering] = useState(false);

  if (!isAdmin) return null;

  const nameOf = (client: RegisteredMcpClient) => client.client_name || t_i18n("Unnamed application");
  const kindOf = (client: RegisteredMcpClient) => t_i18n(KIND_LABELS[client.kind]);
  const urisOf = (client: RegisteredMcpClient) => client.redirect_uris.join(", ");

  const remove = async (client: RegisteredMcpClient) => {
    const ok = await confirm({
      title: t_i18n("Remove this MCP client"),
      description: t_i18n('"{name}" can no longer sign anyone in, and the access people gave it ends within an hour. To connect it again, register it again: it gets a new client ID.', {
        name: nameOf(client),
      }),
      confirmLabel: t_i18n("Remove"),
      variant: "danger",
    });
    if (!ok) return;
    const candidates = neighboursOf(client.client_id);
    removal.mutate(client.client_id, {
      onSuccess: () => toast({ title: t_i18n("MCP client removed"), variant: "success" }),
      onError: (error) =>
        isNotFoundError(error)
          ? toast({ title: t_i18n("This MCP client was already removed"), variant: "info" })
          : toast({ title: t_i18n("The MCP client could not be removed. Try again."), variant: "error" }),
      onSettled: () => focusFirstOf(candidates),
    });
  };

  const timeCell = (iso: string, by?: string | null) => {
    const at = intl.formatDate(iso, { dateStyle: "medium", timeStyle: "short" });
    return (
      <Tip content={by ? t_i18n("{date} by {person}", { date: at, person: by }) : at}>
        <span className="whitespace-nowrap">{formatTimeAgo(intl, iso)}</span>
      </Tip>
    );
  };

  const columns: DataTableColumn<RegisteredMcpClient>[] = [
    {
      key: "name",
      header: "Name",
      width: 300,
      fill: true,
      cell: (client) => (
        <div className="min-w-0">
          <Tip content={nameOf(client)}>
            <p className="truncate font-medium">{nameOf(client)}</p>
          </Tip>
          <div className="flex min-w-0 items-center gap-1">
            <Tip content={client.client_id}>
              <code className="truncate font-mono-plex content-compact text-default-secondary">{client.client_id}</code>
            </Tip>
            <CopyIconButton value={client.client_id} label={t_i18n("Copy the client ID of {name}", { name: nameOf(client) })} className="shrink-0 p-0" />
          </div>
        </div>
      ),
      sortValue: nameOf,
      csv: nameOf,
    },
    {
      key: "kind",
      header: "Registered by",
      hint: "A client that registered itself chose its own name: nothing vouches for it.",
      width: 156,
      hideable: true,
      cell: kindOf,
      sortValue: kindOf,
      csv: kindOf,
    },
    {
      key: "redirect_uris",
      header: "Redirect URIs",
      width: 280,
      hideable: true,
      // Remove stays in view in a narrow card: these two step aside, Columns brings them back.
      hideBelow: "6xl",
      cell: (client) => (
        <Tip content={urisOf(client)}>
          <span className="block truncate">{urisOf(client)}</span>
        </Tip>
      ),
      sortValue: urisOf,
      csv: urisOf,
    },
    {
      key: "created",
      header: "Created",
      width: 140,
      hideable: true,
      hideBelow: "6xl",
      cell: (client) => timeCell(client.created_at),
      sortValue: (client) => client.created_at,
      csv: (client) => client.created_at,
    },
    {
      key: "authorized",
      header: "Last authorization",
      hint: "The last time a person authorized it, as far as the audit log goes back.",
      // The French header, the longest, stays whole.
      width: 210,
      hideable: true,
      cell: (client) =>
        client.last_authorization ? timeCell(client.last_authorization.at, client.last_authorization.user_email) : t_i18n("None recorded"),
      sortValue: (client) => client.last_authorization?.at ?? "",
      csv: (client) => client.last_authorization?.at ?? "",
    },
  ];

  return (
    <Card ref={cardRef} data-testid="settings.mcp-clients">
      {confirmElement}
      {registering && <RegisterMcpClientDialog onClose={() => setRegistering(false)} />}
      <CardHeader className="flex-row items-start justify-between gap-4 space-y-0">
        <div className="min-w-0 space-y-1.5">
          <CardTitle ref={titleRef} tabIndex={-1} className="flex items-center gap-2 text-base">
            <Icon name="shield-check" size={16} className="text-accent" aria-hidden />
            {t_i18n("MCP clients")}
            <InfoTip
              label={t_i18n("What this list holds")}
              content={t_i18n(
                "The applications registered here by an administrator, and those that registered themselves while self-registration was on. An application that publishes its own metadata document, such as Claude or VS Code, needs no registration and is not listed. Neither is one using an API key.",
              )}
            />
          </CardTitle>
          <CardDescription className="content-compact">
            {t_i18n("Applications that sign people in over MCP. Register one by hand when it asks for a client ID, even while self-registration is off.")}
          </CardDescription>
        </div>
        <Button size="sm" className="shrink-0 gap-1.5" onClick={() => setRegistering(true)}>
          <Icon name="plus" size={16} aria-hidden />
          {t_i18n("Register a client")}
        </Button>
      </CardHeader>
      <CardContent>
        <DataTable
          rows={clients ?? []}
          columns={columns}
          layout="fixed"
          rowLines={2}
          rowKey={(client) => client.client_id}
          defaultSort={{ key: "created", direction: "desc" }}
          searchFields={(client) => [nameOf(client), client.client_id, ...client.redirect_uris]}
          searchPlaceholder={t_i18n("Search by name, client ID or redirect URI")}
          filters={[
            {
              key: "kind",
              label: "Registered by",
              values: (client) => [client.kind],
              options: Object.entries(KIND_LABELS).map(([value, label]) => ({ value, label: t_i18n(label) })),
            },
          ]}
          exportName="mcp-clients"
          urlKey="mc_"
          storageKey="settings-mcp-clients"
          isLoading={isLoading}
          isError={isError}
          errorLabel={t_i18n("The MCP clients could not be loaded.")}
          onRetry={() => void refetch()}
          emptyLabel={t_i18n("No MCP client is registered.")}
          rowTestId="mcp-client-row"
          rowActionsWidth={132}
          rowActions={(client) => (
            <Button
              variant="ghost"
              className="whitespace-nowrap text-feedback-error-primary hover:bg-feedback-error-primary/10 hover:text-feedback-error-primary"
              data-row-removal={client.client_id}
              aria-label={t_i18n("Remove {name}", { name: nameOf(client) })}
              disabled={removal.isPending}
              onClick={() => void remove(client)}
            >
              {t_i18n("Remove")}
            </Button>
          )}
        />
      </CardContent>
    </Card>
  );
}
