// SPDX-License-Identifier: Apache-2.0

/**
 * The applications the signed-in person allowed to act for them over MCP, on
 * Profile > MCP Endpoint: what each one reaches, since when, and the end of one
 * application's access.
 */
import { useEffect, useRef, useState } from "react";
import { Icon } from "@filigran/design-system";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { InfoTip } from "@/components/ui/info-tip";
import { useToast } from "@/components/ui/toast";
import { Tip } from "@/components/ui/tooltip";
import { useAuth } from "@/hooks/useAuth";
import { useEndMcpClientAccess, useMcpClientAccess } from "@/hooks/api/useMcpClientAccessApi";
import { useFormatter } from "@/i18n";
import { isNotFoundError } from "@/lib/api";
import { INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { formatTimeAgo } from "@/lib/relative-time";
import type { AuthorizedMcpClient } from "@/types";

/** The MCP endpoints named by what they offer; the products keep their own names. @i18n-keys */
const ENDPOINT_LABELS = {
  user: "Your agents",
  global: "Shared agents",
  xtm: "Platform tools",
  unknown: "An unknown address",
} as const;

const isNamedEndpoint = (endpoint: string): endpoint is keyof typeof ENDPOINT_LABELS => endpoint in ENDPOINT_LABELS;

/** The End access buttons of the rows on screen, in the order they show. */
const endButtonsIn = (card: HTMLElement | null) => [...(card?.querySelectorAll<HTMLButtonElement>("button[data-end-access]") ?? [])];

export function AuthorizedApplicationsCard() {
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const { isImpersonating } = useAuth();
  const { data: clients, isLoading, isError, refetch } = useMcpClientAccess();
  const endAccess = useEndMcpClientAccess();
  const [confirmElement, confirm] = useConfirm();
  const cardRef = useRef<HTMLDivElement>(null);
  const titleRef = useRef<HTMLHeadingElement>(null);
  /** The clients whose End access button may take focus once the list is read again, in order. */
  const [focusAfterEnd, setFocusAfterEnd] = useState<string[] | null>(null);

  // The row acted on leaves the list with the button that held focus: focus goes to the row that
  // took its place, else the previous one, else the search field, else the card's title.
  useEffect(() => {
    if (!focusAfterEnd || endAccess.isPending) return;
    const buttons = endButtonsIn(cardRef.current);
    const target =
      focusAfterEnd.map((id) => buttons.find((button) => button.dataset.endAccess === id)).find(Boolean) ??
      cardRef.current?.querySelector<HTMLInputElement>("input") ??
      titleRef.current;
    target?.focus();
    setFocusAfterEnd(null);
  }, [focusAfterEnd, endAccess.isPending]);

  const nameOf = (client: AuthorizedMcpClient) => client.client_name || client.client_host || t_i18n("Unnamed application");
  const originOf = (client: AuthorizedMcpClient) =>
    client.client_host
      ? t_i18n("Published by {host}", { host: client.client_host })
      : t_i18n("Registered itself, not verified");
  const endpointLabel = (endpoint: string) =>
    isNamedEndpoint(endpoint) ? t_i18n(ENDPOINT_LABELS[endpoint]) : (INTEGRATION_PROVIDER_NAMES[endpoint] ?? endpoint);
  const accessOf = (client: AuthorizedMcpClient) =>
    client.endpoints ? client.endpoints.map(endpointLabel).join(", ") : t_i18n("Everything offered over MCP");
  const destinationOf = (client: AuthorizedMcpClient) => client.redirect_hosts.join(", ") || t_i18n("Not recorded");

  const end = async (client: AuthorizedMcpClient) => {
    const name = nameOf(client);
    const ok = await confirm({
      title: t_i18n("End this access"),
      description: t_i18n(
        '"{name}" is signed out at once and must ask for your authorization to connect again. Your other applications, sessions and API keys keep working.',
        { name },
      ),
      confirmLabel: t_i18n("End access"),
      variant: "danger",
    });
    if (!ok) return;
    const shown = endButtonsIn(cardRef.current).map((button) => button.dataset.endAccess ?? "");
    const at = shown.indexOf(client.client_id);
    // The row itself first: it is still there when the access could not be ended.
    const candidates = [client.client_id, shown[at + 1], shown[at - 1]].filter(Boolean);
    endAccess.mutate(client.client_id, {
      onSuccess: () => toast({ title: t_i18n("Access ended"), variant: "success" }),
      onError: (error) =>
        isNotFoundError(error)
          ? toast({ title: t_i18n("This access had already ended"), variant: "info" })
          : toast({ title: t_i18n("The access could not be ended. Try again."), variant: "error" }),
      onSettled: () => setFocusAfterEnd(candidates),
    });
  };

  const timeCell = (iso: string) => (
    <Tip content={intl.formatDate(iso, { dateStyle: "medium", timeStyle: "short" })}>
      <span className="whitespace-nowrap">{formatTimeAgo(intl, iso)}</span>
    </Tip>
  );

  const columns: DataTableColumn<AuthorizedMcpClient>[] = [
    {
      key: "name",
      header: "Application",
      width: 230,
      fill: true,
      cell: (client) => (
        <div className="min-w-0">
          <Tip content={nameOf(client)}>
            <p className="truncate font-medium">{nameOf(client)}</p>
          </Tip>
          <Tip content={originOf(client)}>
            <p className="truncate content-caption text-default-secondary">{originOf(client)}</p>
          </Tip>
        </div>
      ),
      sortValue: nameOf,
      csv: nameOf,
    },
    {
      key: "access",
      header: "Can reach",
      hint: "The MCP servers this application's access is accepted on.",
      width: 220,
      hideable: true,
      cell: accessOf,
      sortValue: accessOf,
      csv: accessOf,
    },
    {
      key: "destination",
      header: "Authorization sent to",
      hint: "The address that received your authorization. localhost is an application on the computer you signed in from.",
      width: 200,
      hideable: true,
      // End access stays in view in a narrow card: these two step aside, Columns brings them back.
      hideBelow: "6xl",
      cell: destinationOf,
      sortValue: destinationOf,
      csv: destinationOf,
    },
    {
      key: "authorized",
      header: "Authorized",
      width: 130,
      hideable: true,
      hideBelow: "6xl",
      cell: (client) => timeCell(client.authorized_at),
      sortValue: (client) => client.authorized_at,
      csv: (client) => client.authorized_at,
    },
    {
      key: "used",
      header: "Last used",
      width: 160,
      hideable: true,
      cell: (client) => timeCell(client.last_used_at),
      sortValue: (client) => client.last_used_at,
      csv: (client) => client.last_used_at,
    },
  ];

  return (
    <Card ref={cardRef} data-testid="profile.authorized-applications">
      {confirmElement}
      <CardHeader>
        <CardTitle ref={titleRef} tabIndex={-1} className="flex items-center gap-2 text-base">
          <Icon name="shield-check" size={16} className="text-accent" aria-hidden />
          {t_i18n("Authorized applications")}
          <InfoTip
            label={t_i18n("What this list holds")}
            content={t_i18n(
              "The applications you authorized by signing in. One that does not renew its access for 30 days leaves the list. One authorized before this list existed appears the next time it renews its access. Applications using an API key are not listed: delete the key instead.",
            )}
          />
        </CardTitle>
        <CardDescription className="content-compact">
          {t_i18n("Applications you allowed to act for you over MCP. End the access of one you no longer use or do not recognize.")}
        </CardDescription>
      </CardHeader>
      <CardContent>
        <DataTable
          rows={clients ?? []}
          columns={columns}
          layout="fixed"
          rowLines={2}
          rowKey={(client) => client.client_id}
          defaultSort={{ key: "used", direction: "desc" }}
          searchFields={(client) => [nameOf(client), client.client_host, accessOf(client), ...client.redirect_hosts]}
          searchPlaceholder={t_i18n("Search applications")}
          filters={[
            {
              key: "access",
              label: "Can reach",
              values: (client) => (client.endpoints ? client.endpoints.map(endpointLabel) : [t_i18n("Everything offered over MCP")]),
            },
          ]}
          exportName="authorized-applications"
          urlKey="aa_"
          storageKey="authorized-applications"
          isLoading={isLoading}
          isError={isError}
          errorLabel={t_i18n("Your authorized applications could not be loaded.")}
          onRetry={() => void refetch()}
          emptyLabel={t_i18n("No application has an access you gave by signing in.")}
          rowTestId="authorized-application-row"
          rowActionsWidth={168}
          rowActions={(client) => (
            <Tip content={isImpersonating ? t_i18n("You cannot end an access while impersonating") : undefined}>
              <span>
                <Button
                  variant="ghost"
                  size="sm"
                  className="whitespace-nowrap text-feedback-error-primary hover:bg-feedback-error-primary/10 hover:text-feedback-error-primary"
                  data-end-access={client.client_id}
                  aria-label={t_i18n("End the access of {name}", { name: nameOf(client) })}
                  disabled={isImpersonating || endAccess.isPending}
                  onClick={() => void end(client)}
                >
                  {t_i18n("End access")}
                </Button>
              </span>
            </Tip>
          )}
        />
      </CardContent>
    </Card>
  );
}
