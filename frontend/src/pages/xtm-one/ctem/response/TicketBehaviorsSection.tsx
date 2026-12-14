// SPDX-License-Identifier: Apache-2.0

/**
 * CTEM > Cases > Configuration > Response: "Tickets behaviors" (#5258, dev-docs/ctem-ticketing.md section 1bis).
 * One behaviour per team, the Default first: where a case's ticket is opened and how it behaves. A case takes its
 * owning team's behaviour, else the Default; the Default is seeded empty (cases stay in XTM One) and is never
 * deleted. A true data table: Edit on every row, Delete on every row but the Default, "Add a behavior" above it;
 * Edit and Add open the same dialog (TicketBehaviorDialog). Every CTEM reader reads it; administrators write.
 * A Delete asks first (ConfirmDialog, UX r1 B1); the Default keeps a disabled Delete that says why, so the Edit
 * column stays aligned (B4). A `?card=ticketing_targets` (or the former `ticketing`) link lands on the card (B6).
 */
import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Icon } from "@filigran/design-system";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { useTriggerTabIndex } from "@/components/ui/row-target-context";
import { SECTION_BAR_ANCHOR_CLASS } from "@/components/ui/section-index";
import { SettingsCard } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useIntegrations } from "@/hooks/api/useIntegrationApi";
import { type TicketBehavior, useDeleteTicketBehavior, useTicketBehaviors } from "@/hooks/api/useTicketBehaviorsApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { landOnCard } from "@/lib/land-on-card";
import { ticketingDefaults, ticketingSyncOf } from "@/lib/organization-profile";

import { assigneeOf, assigneeText } from "./ticket-behavior-assignee";
import { REPOSITORY_MODE_LABELS, TicketBehaviorDialog } from "./TicketBehaviorDialog";

/** The id of the card on the Response tab. */
const TICKET_BEHAVIORS_ANCHOR = "ctem-cases-configuration-ticket-behaviors";

/** The `?card=` values that land on this card: the fleet's Ticketing row and the case screens' settings link. */
const LANDING_CARDS: readonly string[] = ["ticketing_targets", "ticketing"];

const TicketGlyph = ({ className }: { className?: string }) => <Icon name="refresh-cw" size={16} className={className} aria-hidden />;

/**
 * An assignee id no integration resolves (#5394): "Unknown user" in secondary text, the id in the
 * tooltip, reachable from the keyboard with the focus ring like every tooltip trigger (UX r1 B1).
 */
export function UnknownAssignee({ id, label, testId }: { id: string; label: string; testId?: string }) {
  const tabIndex = useTriggerTabIndex();
  return (
    <Tip content={id}>
      <span className={`text-default-secondary ${TIP_WRAP_FOCUS_RING}`} tabIndex={tabIndex} data-testid={testId}>
        {label}
      </span>
    </Tip>
  );
}

/** The dialog state: closed, a new team behaviour, or the behaviour edited. */
type Editing = { kind: "closed" } | { kind: "new" } | { kind: "edit"; behavior: TicketBehavior };

export function TicketBehaviorsSection() {
  const { t_i18n } = useFormatter();
  const [params] = useSearchParams();
  const landing = LANDING_CARDS.includes(params.get("card") ?? "");
  const [deleting, setDeleting] = useState<TicketBehavior | null>(null);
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
  // One label for the cell, the sort, the search and the CSV export (#5394).
  const assigneeLabel = (b: TicketBehavior) => assigneeText(b, t_i18n);
  const assigneeCell = (b: TicketBehavior) => {
    const assignee = assigneeOf(b);
    if (assignee.kind === "named") return <TruncatedText text={assignee.name} />;
    if (assignee.kind === "none") return <TruncatedText text={assigneeLabel(b)} className="text-default-secondary" />;
    return <UnknownAssignee id={assignee.id} label={assigneeLabel(b)} testId={`ctem-ticket-behaviors.assignee-unknown-${b.key}`} />;
  };
  const recordTypeOf = (b: TicketBehavior) => {
    if (!b.integration) return "";
    const sync = ticketingSyncOf(b.sync);
    return sync.record_type || ticketingDefaults(integrationOf(b.integration)?.provider ?? "").record_type;
  };

  // A ticketing link lands on the card and moves the focus there (UX r1 B6), as the profile cards did.
  useEffect(() => {
    const element = landing ? document.getElementById(TICKET_BEHAVIORS_ANCHOR) : null;
    if (!element) return undefined;
    element.focus({ preventScroll: true });
    return landOnCard(element);
  }, [landing]);

  const onDelete = (b: TicketBehavior) =>
    remove.mutate(b.id, {
      onSuccess: () => {
        setDeleting(null);
        toast({ title: t_i18n("Ticket behaviour deleted. The team's cases now take the Default."), variant: "success" });
      },
      onError: (err) => {
        setDeleting(null);
        toast({ title: t_i18n("The ticket behaviour was not deleted"), description: err.message, variant: "error" });
      },
    });

  const columns: DataTableColumn<TicketBehavior>[] = [
    {
      key: "name",
      header: "Name",
      hint: t_i18n("The Default, then one behaviour per team: a case takes its owning team's behaviour, else the Default."),
      cell: (b) => (
        <span className="flex min-w-0 items-center gap-2 whitespace-nowrap" data-testid={`ctem-ticket-behaviors.name-${b.key}`}>
          <TruncatedText text={nameOf(b)} className="min-w-0 font-medium" />
          {!b.configured && (
            <Badge variant="warning" className="shrink-0">
              {t_i18n("Not configured")}
            </Badge>
          )}
        </span>
      ),
      csv: (b) => nameOf(b),
      // Room for the name and its "Not configured" chip in the widest language (es): the other columns share the rest.
      width: 248,
      // The Default first, then the teams by name.
      sortValue: (b) => (b.is_default ? "" : `~${nameOf(b).toLowerCase()}`),
    },
    { key: "integration", header: "Integration", hideable: true, sortValue: integrationName, cell: (b) => (integrationName(b) ? <TruncatedText text={integrationName(b)} /> : <TruncatedText text={t_i18n("None: cases stay in XTM One")} className="text-default-secondary" />), csv: integrationName },
    { key: "project", header: "Project", hideable: true, sortValue: whereOf, cell: (b) => <TruncatedText text={whereOf(b)} />, csv: whereOf },
    { key: "assignee", header: "Default assignee", hideable: true, hideBelow: "4xl", sortValue: assigneeLabel, cell: assigneeCell, csv: assigneeLabel },
    { key: "record_type", header: "Record type", hideable: true, hideBelow: "3xl", sortValue: recordTypeOf, cell: recordTypeOf, csv: recordTypeOf },
  ];

  return (
    <SettingsCard
      id={TICKET_BEHAVIORS_ANCHOR}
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
        // Fixed: a long cell ("None: cases stay in XTM One", a long project key) ends with an ellipsis and its tooltip
        // instead of widening the table past its card at 1080 in fr, es and ja.
        layout="fixed"
        rowKey={(b) => b.id}
        isLoading={isLoading}
        isError={isError}
        onRetry={() => void refetch()}
        exportName="ticket-behaviors"
        searchFields={(b) => [nameOf(b), integrationName(b), whereOf(b), assigneeLabel(b)]}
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
                  {/* The Default keeps its Delete slot, disabled with the reason, so Edit stays in one column (UX r1 B4). */}
                  <Tip content={b.is_default ? t_i18n("The Default is never deleted") : t_i18n("Delete")} wrap={b.is_default}>
                    <Button
                      variant="ghost"
                      size="icon"
                      aria-label={t_i18n("Delete {name}", { name: nameOf(b) })}
                      className="text-default-secondary hover:text-feedback-error-primary"
                      disabled={b.is_default || remove.isPending}
                      onClick={() => setDeleting(b)}
                      data-testid={`ctem-ticket-behaviors.delete-${b.key}`}
                    >
                      <Icon name="trash-2" size={16} aria-hidden />
                    </Button>
                  </Tip>
                </span>
              )
            : undefined
        }
      />
      {isAdmin && (
        <ConfirmDialog
          open={deleting !== null}
          onOpenChange={(next) => !next && setDeleting(null)}
          title={t_i18n("Delete the behaviour of {team}?", { team: deleting ? nameOf(deleting) : "" })}
          description={t_i18n("The cases of {team} will take the Default. This cannot be undone.", { team: deleting ? nameOf(deleting) : "" })}
          confirmLabel={t_i18n("Delete")}
          variant="danger"
          confirmDisabled={remove.isPending}
          onConfirm={() => deleting && onDelete(deleting)}
        />
      )}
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
