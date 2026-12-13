// SPDX-License-Identifier: Apache-2.0

/**
 * CTEM > Cases > Configuration > Response: "Tickets behaviors" (#5258, dev-docs/ctem-ticketing.md section 1bis).
 * One behaviour per team, the Default first: where a case's ticket is opened and how it behaves. A case takes its
 * owning team's behaviour, else the Default; the Default is seeded empty (cases stay in XTM One) and is never
 * deleted. A true data table: Edit on every row, Delete on every row but the Default, "Add a behavior" above it;
 * Edit and Add open the same dialog (TicketBehaviorDialog). Every CTEM reader reads it; administrators write.
 */
import { useState } from "react";
import { Icon } from "@filigran/design-system";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { SECTION_BAR_ANCHOR_CLASS } from "@/components/ui/section-index";
import { SettingsCard } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { Tip } from "@/components/ui/tooltip";
import { useIntegrations } from "@/hooks/api/useIntegrationApi";
import { type TicketBehavior, useDeleteTicketBehavior, useTicketBehaviors } from "@/hooks/api/useTicketBehaviorsApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { ticketingDefaults, ticketingSyncOf } from "@/lib/organization-profile";

import { REPOSITORY_MODE_LABELS, TicketBehaviorDialog } from "./TicketBehaviorDialog";

/** The anchor the fleet's Ticketing row and the Response tab link to. */
export const TICKET_BEHAVIORS_ANCHOR = "ticket-behaviors";

const TicketGlyph = ({ className }: { className?: string }) => <Icon name="refresh-cw" size={16} className={className} aria-hidden />;

/** The dialog state: closed, a new team behaviour, or the behaviour edited. */
type Editing = { kind: "closed" } | { kind: "new" } | { kind: "edit"; behavior: TicketBehavior };

export function TicketBehaviorsSection({ id = TICKET_BEHAVIORS_ANCHOR }: { id?: string }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const { isAdmin } = useAuth();
  const { data, isLoading, isError, refetch } = useTicketBehaviors();
  const remove = useDeleteTicketBehavior();
  const { data: integrations = [] } = useIntegrations();
  const [editing, setEditing] = useState<Editing>({ kind: "closed" });
  const behaviors = data?.behaviors ?? [];
  const takenTeams = behaviors.map((b) => b.owner_group_id).filter((g): g is string => Boolean(g));
  const integrationOf = (value: string) => integrations.find((i) => i.id === value || i.provider === value);

  const nameOf = (b: TicketBehavior) => (b.is_default ? t_i18n("Default") : b.owner_group_name || b.name || t_i18n("Deleted team"));
  const integrationName = (b: TicketBehavior) => (b.integration ? (integrationOf(b.integration)?.name ?? t_i18n("Integration no longer available")) : "");
  const whereOf = (b: TicketBehavior) => {
    if (!b.integration) return "";
    if (integrationOf(b.integration)?.provider === "github") return b.repository_mode === "finding" ? t_i18n(REPOSITORY_MODE_LABELS.finding) : b.repository;
    return b.project;
  };
  const recordTypeOf = (b: TicketBehavior) => {
    if (!b.integration) return "";
    const sync = ticketingSyncOf(b.sync);
    return sync.record_type || ticketingDefaults(integrationOf(b.integration)?.provider ?? "").record_type;
  };

  const onDelete = (b: TicketBehavior) =>
    remove.mutate(b.id, {
      onSuccess: () => toast({ title: t_i18n("Ticket behaviour deleted. The team's cases now take the Default."), variant: "success" }),
      onError: (err) => toast({ title: t_i18n("The ticket behaviour was not deleted"), description: err.message, variant: "error" }),
    });

  const columns: DataTableColumn<TicketBehavior>[] = [
    {
      key: "name",
      header: "Name",
      hint: t_i18n("The Default, then one behaviour per team: a case takes its owning team's behaviour, else the Default."),
      cell: (b) => (
        <span className="flex flex-wrap items-center gap-2" data-testid={`ctem-ticket-behaviors.name-${b.key}`}>
          <span className="font-medium">{nameOf(b)}</span>
          {!b.configured && <Badge variant="warning">{t_i18n("Not configured")}</Badge>}
        </span>
      ),
      csv: (b) => nameOf(b),
      // The Default first, then the teams by name.
      sortValue: (b) => (b.is_default ? "" : `~${nameOf(b).toLowerCase()}`),
    },
    { key: "integration", header: "Integration", hideable: true, sortValue: integrationName, cell: (b) => integrationName(b) || <span className="text-default-secondary">{t_i18n("None: cases stay in XTM One")}</span>, csv: integrationName },
    { key: "project", header: "Project", hideable: true, sortValue: whereOf, cell: (b) => whereOf(b), csv: whereOf },
    { key: "assignee", header: "Default assignee", hideable: true, hideBelow: "4xl", sortValue: (b) => ticketingSyncOf(b.sync).assignee, cell: (b) => ticketingSyncOf(b.sync).assignee, csv: (b) => ticketingSyncOf(b.sync).assignee },
    { key: "record_type", header: "Record type", hideable: true, hideBelow: "3xl", sortValue: recordTypeOf, cell: recordTypeOf, csv: recordTypeOf },
  ];

  return (
    <SettingsCard
      id={id}
      className={SECTION_BAR_ANCHOR_CLASS}
      data-anchor="card"
      tabIndex={-1}
      data-testid="ctem-ticket-behaviors"
      icon={TicketGlyph}
      title={t_i18n("Tickets behaviors")}
      description={t_i18n("Where a case's ticket is opened and how it behaves. A case takes its owning team's behaviour, else the Default.")}
      action={
        isAdmin ? (
          <Button variant="secondary" className="gap-1.5" onClick={() => setEditing({ kind: "new" })} data-testid="ctem-ticket-behaviors.add">
            <Icon name="plus" size={16} aria-hidden /> <span>{t_i18n("Add a behavior")}</span>
          </Button>
        ) : undefined
      }
    >
      <DataTable<TicketBehavior>
        rows={behaviors}
        columns={columns}
        rowKey={(b) => b.id}
        isLoading={isLoading}
        isError={isError}
        onRetry={() => void refetch()}
        exportName="ticket-behaviors"
        searchFields={(b) => [nameOf(b), integrationName(b), whereOf(b), ticketingSyncOf(b.sync).assignee]}
        noFilters="One Default plus at most one row per team: the search is the only narrowing it needs."
        emptyLabel={t_i18n("No ticket behaviour yet.")}
        noResultsLabel={t_i18n("No ticket behaviour matches your search.")}
        rowTestId="ctem-ticket-behaviors-row"
        rowActions={
          isAdmin
            ? (b) => (
                <span className="flex items-center gap-1">
                  <Tip content={t_i18n("Edit")}>
                    <Button variant="ghost" size="icon" aria-label={t_i18n("Edit {name}", { name: nameOf(b) })} onClick={() => setEditing({ kind: "edit", behavior: b })} data-testid={`ctem-ticket-behaviors.edit-${b.key}`}>
                      <Icon name="pencil" size={16} aria-hidden />
                    </Button>
                  </Tip>
                  {!b.is_default && (
                    <Tip content={t_i18n("Delete")}>
                      <Button
                        variant="ghost"
                        size="icon"
                        aria-label={t_i18n("Delete {name}", { name: nameOf(b) })}
                        className="text-default-secondary hover:text-feedback-error-primary"
                        disabled={remove.isPending}
                        onClick={() => onDelete(b)}
                        data-testid={`ctem-ticket-behaviors.delete-${b.key}`}
                      >
                        <Icon name="trash-2" size={16} aria-hidden />
                      </Button>
                    </Tip>
                  )}
                </span>
              )
            : undefined
        }
      />
      {editing.kind !== "closed" && (
        <TicketBehaviorDialog
          key={editing.kind === "edit" ? `${editing.behavior.id}-${editing.behavior.revision}` : "new"}
          open
          behavior={editing.kind === "edit" ? editing.behavior : null}
          takenTeams={takenTeams}
          onClose={() => setEditing({ kind: "closed" })}
          onSaved={(message) => {
            setEditing({ kind: "closed" });
            toast({ title: message, variant: "success" });
          }}
        />
      )}
    </SettingsCard>
  );
}
