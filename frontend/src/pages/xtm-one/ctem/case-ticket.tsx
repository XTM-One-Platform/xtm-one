// SPDX-License-Identifier: Apache-2.0

/**
 * The ticket of a case and where its sync stands (CTEM-19-UI, #1032;
 * dev-docs/ctem-ticketing.md, dev-docs/ctem-loop-visibility.md): the system,
 * the key linking to the ticket, its status, and the sync state (linked, in
 * sync with its last read, read overdue, read failed or error with its fix,
 * #6227, or a description that no longer matches the case, #6865). A case with no ticket
 * says nothing unless no ticketing is declared at all: then "No ticketing
 * connected" links to the settings. Shared by the Cases board (Mobilization) and
 * the case page, so both say the same thing in the same words; the
 * `ctem_case_update` frame a sync step raises re-reads the case, so the chip
 * moves live.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import { Chip, Icon, Spinner } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { DashboardNotice } from "@/components/ui/dashboard-notice";
import { Input } from "@/components/ui/input";
import { SettingsField, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { useTriggerTabIndex } from "@/components/ui/row-target-context";
import { useToast } from "@/components/ui/toast";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import {
  useOpenCtemCaseTicket,
  useRelinkCtemCaseTicket,
  type CtemCaseTicket,
  type CtemTicketSyncState,
  type CtemTicketingTarget,
} from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { isForbiddenError } from "@/lib/api";
import { formatTimeAgo } from "@/lib/relative-time";
import { cn } from "@/lib/utils";

type Translate = (id: string, values?: Record<string, string | number>) => string;

/** Product names of the ticketing providers the sync knows (backend ctem_ticketing.ADAPTERS). */
const SYSTEM_NAMES: Readonly<Record<string, string>> = { jira: "Jira", servicenow: "ServiceNow" };

/** The ticket status words, as the case stores them. @i18n-keys */
const TICKET_STATUS_LABELS = {
  open: "Ticket open",
  in_progress: "Ticket in progress",
  done: "Ticket done",
  cancelled: "Ticket cancelled",
} as const;

/**
 * What the chip shows of a ticket's sync (#6227): the stored state, with `out_of_date` split into a read the
 * pass has not made in a full lap (`read_overdue`), a read that failed (`read_failed`) and a ticket read well whose
 * description no longer says what the case says (`description_outdated`, #6865), never one word for them all.
 */
type TicketSyncView = "linked" | "in_sync" | "description_outdated" | "read_overdue" | "read_failed" | "error";

/** The sync state words. @i18n-keys */
const SYNC_LABELS = {
  linked: "Linked",
  in_sync: "In sync",
  description_outdated: "Description outdated",
  read_overdue: "Read overdue",
  read_failed: "Read failed",
  error: "Sync error",
} as const satisfies Record<TicketSyncView, string>;

/**
 * Why the ticket's description no longer matches the case, by the stable code the backend records
 * (ctem_ticket_ownership.OUTDATED_*, `sync.description_outdated`). @i18n-keys
 */
const OUTDATED_LABELS = {
  kept: "The ticket's description no longer matches the case. It holds text XTM One does not replace: check it and correct it in the ticketing system.",
  waiting: "The case changed. The ticket's description will be updated at an upcoming sync.",
  refused: "The case changed, but the ticketing system refused the new description. The next sync tries again.",
  no_assets: "The case lists no affected asset now. The assets on the ticket were left as they are: check them in the ticketing system.",
} as const;

/**
 * The fix of a sync failure, by the stable code the backend records
 * (ctem_ticketing.FIX_CODES, `sync.fix_code`): the reader's language, never the
 * backend's English `fix` sentence or its raw provider error. @i18n-keys
 */
const FIX_LABELS = {
  check_integration: "Check the ticketing integration in the settings.",
  reconnect_jira: "Reconnect the Jira integration.",
  map_jira_status: "Map a Jira status to this case status in the ticketing sync settings.",
  choose_servicenow_table: "Choose a supported ServiceNow table in the ticketing settings.",
  check_servicenow_credentials: "Check the ServiceNow credentials.",
  relink_case: "The ticket no longer exists in the ticketing system: relink the case to an existing ticket or create a new one.",
  fix_ticketing_project: "Fix the ticketing project in the settings: it does not exist or cannot be read.",
  grant_jira_create_permission: "Grant the Jira integration's account the permission to create issues in the ticketing project.",
} as const;

type FixCode = keyof typeof FIX_LABELS;

/** The localized fix of a failed sync: its code, else the generic fix when the record names one without a code (an older record). */
function fixSentence(sync: CtemCaseTicket["sync"], t_i18n: Translate): string | null {
  const code = sync?.fix_code;
  if (code && code in FIX_LABELS) return t_i18n(FIX_LABELS[code as FixCode]);
  return sync?.fix || sync?.error ? t_i18n(FIX_LABELS.check_integration) : null;
}

/** The tone of each sync view: a failure reads high, a late read or an outdated description medium, healthy low. */
const SYNC_TONE: Record<TicketSyncView, "high" | "medium" | "low" | "info"> = {
  linked: "info",
  in_sync: "low",
  description_outdated: "medium",
  read_overdue: "medium",
  read_failed: "high",
  error: "high",
};

/**
 * The ticket the sync manages on a case (the newest one with a sync record), else its newest reference.
 * A ticket a relink or a recreate retired (#3174) is history: never the case's ticket.
 */
export function caseTicket(tickets: readonly CtemCaseTicket[] | null | undefined): CtemCaseTicket | null {
  const live = (tickets ?? []).filter((t) => !t.sync?.retired_at);
  if (!live.length) return null;
  for (let i = live.length - 1; i >= 0; i -= 1) {
    if (live[i].sync) return live[i];
  }
  return live[live.length - 1];
}

/** Whether the case's ticket is gone from its system and can be relinked or recreated (#3174). */
function needsRelink(ticket: CtemCaseTicket | null): boolean {
  return Boolean(ticket?.sync && !ticket.sync.pending_create && ticket.sync.fix_code === "relink_case");
}

/**
 * Why a relink or a recreate changed nothing, by the stable code the endpoint answers
 * (backend ctem_ticketing.RELINK_REFUSALS): the reader's language, never the backend's
 * English note (UX round 1 on #3180, B1). @i18n-keys
 */
const RELINK_REFUSAL_LABELS = {
  key_unreadable: "This key could not be read in the ticketing system. Check the key and try again.",
  already_linked: "The case is already linked to this ticket.",
  no_ticket_to_replace: "The case has no ticket to replace: open its ticket with Open a ticket.",
  case_not_open: "Only an open case gets a new ticket: link an existing one.",
  not_connected: "No ticketing is connected: connect one in the settings.",
} as const;

/** The localized reason of a refused relink: its code, else a generic sentence (never the raw message). */
export function relinkRefusal(error: unknown, t_i18n: Translate): string {
  const detail = (error as { detail?: unknown } | null)?.detail;
  const code = detail && typeof detail === "object" ? (detail as { code?: unknown }).code : undefined;
  if (typeof code === "string" && code in RELINK_REFUSAL_LABELS) {
    return t_i18n(RELINK_REFUSAL_LABELS[code as keyof typeof RELINK_REFUSAL_LABELS]);
  }
  return t_i18n("The ticket could not be relinked. Try again.");
}

const RELINK_KEY_FIELD = "ctem-case-ticket-relink-key";

/**
 * Relink or recreate a case's ticket that no longer exists (#3174), as its own notice in
 * the page body (never inside the header metadata row, UX round 1 on #3180, B4): why, in
 * one visible sentence, a labelled key field with "Relink", and "Create a new ticket"
 * (an open case only). The backend keeps the old ticket in the case history and answers
 * a reason code when nothing changed, drawn as the field's error.
 */
export function CaseTicketRelinkNotice({
  tickets,
  caseId,
  caseOpen,
}: {
  tickets: readonly CtemCaseTicket[] | null | undefined;
  caseId: string;
  /** Only an open case gets a new ticket; a closed one can still link an existing ticket. */
  caseOpen: boolean;
}) {
  const { t_i18n } = useFormatter();
  const relink = useRelinkCtemCaseTicket(caseId);
  const [key, setKey] = useState("");
  const [asked, setAsked] = useState<"relink" | "recreate" | null>(null);
  const ticket = caseTicket(tickets);
  if (!needsRelink(ticket)) return null;
  const busy = relink.isPending;
  const error = relink.error ? relinkRefusal(relink.error, t_i18n) : undefined;
  const run = (mode: "relink" | "recreate") => {
    setAsked(mode);
    relink.mutate(mode === "relink" ? { key: key.trim() } : {});
  };
  // The busy button keeps its width: the spinner is drawn over the label, which stays
  // in the accessible name (UX round 2 on #3180, A1).
  const label = (text: string, spinning: boolean) => (
    <span className="grid place-items-center">
      <span className={cn("col-start-1 row-start-1", spinning && "opacity-0")}>{text}</span>
      {spinning && (
        <span className="col-start-1 row-start-1 inline-flex">
          <Spinner size="sm" tone="inherit" label={t_i18n("Loading...")} />
        </span>
      )}
    </span>
  );
  const recreate = (
    <Button
      variant="secondary"
      disabled={busy || !caseOpen}
      aria-busy={busy && asked === "recreate" ? true : undefined}
      onClick={() => run("recreate")}
      data-testid="ctem-case-ticket-recreate"
    >
      {label(t_i18n("Create a new ticket"), busy && asked === "recreate")}
    </Button>
  );
  return (
    <div data-testid="ctem-case-ticket-relink">
      <DashboardNotice
        variant="warning"
        title={t_i18n("The case's ticket no longer exists")}
        footer={
          <SettingsField id={RELINK_KEY_FIELD} label={t_i18n("Existing ticket key")} error={error}>
            {/* One row: the field and its buttons share the input box's centre line (UX round 2 on #3180, B2). */}
            <div className="flex flex-wrap items-center gap-2" data-testid="ctem-case-ticket-relink-row">
              <Input
                id={RELINK_KEY_FIELD}
                className="w-64"
                aria-labelledby={settingsFieldLabelId(RELINK_KEY_FIELD)}
                aria-describedby={error ? settingsFieldHintId(RELINK_KEY_FIELD) : undefined}
                aria-invalid={error ? true : undefined}
                value={key}
                onChange={(e) => setKey(e.target.value)}
                disabled={busy}
                data-testid="ctem-case-ticket-relink-key"
              />
              <Button
                variant="secondary"
                disabled={busy || !key.trim()}
                aria-busy={busy && asked === "relink" ? true : undefined}
                onClick={() => run("relink")}
                data-testid="ctem-case-ticket-relink-submit"
              >
                {label(t_i18n("Relink"), busy && asked === "relink")}
              </Button>
              {caseOpen ? (
                recreate
              ) : (
                <Tip content={t_i18n(RELINK_REFUSAL_LABELS.case_not_open)}>
                  <span tabIndex={0} className={cn("inline-flex", TIP_WRAP_FOCUS_RING)} data-testid="ctem-case-ticket-recreate-why">
                    {recreate}
                  </span>
                </Tip>
              )}
            </div>
          </SettingsField>
        }
      >
        {t_i18n(FIX_LABELS.relink_case)}
      </DashboardNotice>
    </div>
  );
}

/**
 * Why opening the case's ticket changed nothing, by the code the endpoint answers (#5149, POST
 * /ctem-cases/{id}/ticket/open): the reader's language, never the backend's English note. @i18n-keys
 */
const OPEN_REFUSAL_LABELS = {
  not_connected: "No ticketing is connected: connect one in the settings.",
  not_opened: "The ticket was not opened. The case sync tries again on its next run.",
} as const;

/** The localized reason of a refused open: its code, the view-only sentence on a 403, else a generic sentence (never the raw message). */
function openTicketRefusal(error: unknown, t_i18n: Translate): string {
  if (isForbiddenError(error)) return t_i18n("You can view this case but not act on it: ask a CTEM decider or an administrator.");
  const detail = (error as { detail?: unknown } | null)?.detail;
  const code = detail && typeof detail === "object" ? (detail as { code?: unknown }).code : undefined;
  if (typeof code === "string" && code in OPEN_REFUSAL_LABELS) return t_i18n(OPEN_REFUSAL_LABELS[code as keyof typeof OPEN_REFUSAL_LABELS]);
  return t_i18n("The ticket could not be opened. Try again.");
}

/**
 * "Open a ticket" on the case page (#5149): a person opens the case's ticket at any open stage, with no
 * Mobilize decision (the Community Edition path; in the Enterprise Edition an agent proposes it through the
 * Mobilize gate). Shown only to a reader who may act on the case (a CTEM viewer never sees an action they
 * cannot take, #5130; UX r1 B1 of #5199), on an open case with ticketing connected and no live ticket; the
 * case chip shows the ticket once opened.
 */
export function CaseTicketOpenButton({
  tickets,
  ticketing,
  caseId,
  caseOpen,
  canAct,
}: {
  tickets: readonly CtemCaseTicket[] | null | undefined;
  ticketing?: CtemTicketingTarget;
  caseId: string;
  caseOpen: boolean;
  /** The reader holds the CTEM decide right (or is an administrator): the endpoint answers 403 otherwise. */
  canAct: boolean;
}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const open = useOpenCtemCaseTicket(caseId);
  if (!canAct || !caseOpen || !ticketing?.connected || caseTicket(tickets)) return null;
  const busy = open.isPending;
  return (
    <Button
      variant="outline"
      disabled={busy}
      aria-busy={busy || undefined}
      onClick={() =>
        open.mutate(undefined, {
          onSuccess: () => toast({ title: t_i18n("Ticket opened"), variant: "success" }),
          onError: (err) => toast({ title: t_i18n("No ticket was opened"), description: openTicketRefusal(err, t_i18n), variant: "error" }),
        })
      }
      data-testid="ctem-case-ticket-open"
    >
      <span className="grid place-items-center">
        <span className={cn("col-start-1 row-start-1", busy && "opacity-0")}>{t_i18n("Open a ticket")}</span>
        {busy && (
          <span className="col-start-1 row-start-1 inline-flex">
            <Spinner size="sm" tone="inherit" label={t_i18n("Loading...")} />
          </span>
        )}
      </span>
    </Button>
  );
}

/** The state a ticket shows: its sync record, "linked" for a reference the sync does not manage. */
export function ticketSyncState(ticket: CtemCaseTicket): CtemTicketSyncState {
  return ticket.sync?.state ?? "linked";
}

/**
 * What the chip shows: `out_of_date` reads overdue when the pass has not read it in a full lap, failed when the read
 * did (#6227), else its description is what is out of date (#6865).
 */
export function ticketSyncView(ticket: CtemCaseTicket): TicketSyncView {
  const state = ticketSyncState(ticket);
  if (state !== "out_of_date") return state;
  if (ticket.sync?.read_overdue) return "read_overdue";
  return ticket.sync?.description_outdated && !ticket.sync.error ? "description_outdated" : "read_failed";
}

/** The system name of a ticket: the provider the sync recorded, else unknown (never the integration id). */
function systemName(ticket: CtemCaseTicket): string | null {
  const provider = ticket.sync?.provider;
  return provider ? (SYSTEM_NAMES[provider] ?? provider) : null;
}

/**
 * The sentence behind the sync state: since when, that it failed and how to fix
 * it, all in the reader's language. The backend's raw `error` and `fix` text
 * (English, with code values) is never drawn: it stays for agents and logs.
 */
export function ticketSyncSentence(
  ticket: CtemCaseTicket,
  t_i18n: Translate,
  formatDate: (iso: string) => string,
  formatAgo: (iso: string) => string = formatDate,
): string {
  const view = ticketSyncView(ticket);
  const since = ticket.sync?.since ? formatDate(ticket.sync.since) : null;
  const ago = ticket.sync?.since ? formatAgo(ticket.sync.since) : null;
  const external = ticket.sync?.external_status;
  if (view === "read_overdue") {
    // #6227: late, not broken: a full lap of the sync passed without reading it.
    return ago
      ? t_i18n("Not read in a full sync cycle. Last read {when}.", { when: ago })
      : t_i18n("Not read in a full sync cycle.");
  }
  if (view === "read_failed" || view === "error") {
    let head: string;
    const retry = ticket.sync?.pending_create && ticket.sync.next_retry_at ? formatDate(ticket.sync.next_retry_at) : null;
    if (ticket.sync?.pending_create) {
      head = retry
        ? t_i18n("The ticket could not be created. Next attempt on {date}.", { date: retry })
        : t_i18n("The ticket could not be created.");
    } else if (view === "error") head = t_i18n("The last sync failed.");
    else head = since ? t_i18n("The last read of the ticket failed on {date}.", { date: since }) : t_i18n("The ticket could not be read.");
    const fix = fixSentence(ticket.sync, t_i18n);
    return fix ? `${head} ${fix}` : head;
  }
  if (view === "description_outdated") {
    const why = ticket.sync?.description_outdated;
    return t_i18n(OUTDATED_LABELS[why && why in OUTDATED_LABELS ? (why as keyof typeof OUTDATED_LABELS) : "kept"]);
  }
  if (view === "in_sync") {
    // #6227: how long ago the sync read it, in plain words.
    if (ago && external) return t_i18n("Last read {when}, status in the ticketing system: {status}.", { when: ago, status: external });
    if (ago) return t_i18n("Last read {when}.", { when: ago });
    return t_i18n("In sync.");
  }
  return t_i18n("Linked by hand: the sync does not manage this ticket.");
}

/**
 * The ticket chip of a case: system and key (a link when the ticket has one),
 * its status, and the sync state with its sentence on hover and focus. Nothing
 * when the case has no ticket, or "No ticketing connected" with the settings
 * link when no target is declared (`showNotConnected`, the case page).
 */
export function CaseTicketChip({
  tickets,
  ticketing,
  showNotConnected = false,
  compact = false,
}: {
  tickets: readonly CtemCaseTicket[] | null | undefined;
  ticketing?: CtemTicketingTarget;
  showNotConnected?: boolean;
  compact?: boolean;
}) {
  const { t_i18n, intl } = useFormatter();
  const tabIndex = useTriggerTabIndex();
  const ticket = caseTicket(tickets);
  if (!ticket) {
    if (!showNotConnected || !ticketing || ticketing.connected) return null;
    return (
      <span className="flex items-center gap-1 content-caption text-default-secondary" data-testid="ctem-case-ticket-none">
        <Icon name="clipboard-list" size={16} aria-hidden />
        {t_i18n("No ticketing connected")}
        <Link to={ticketing.settings} className="text-default-primary underline-offset-2 hover:underline">
          {t_i18n("Connect in settings")}
        </Link>
      </span>
    );
  }
  const state = ticketSyncView(ticket);
  const system = systemName(ticket);
  // A creation that failed after the Mobilize decision has no key yet (#2888): say so, never an empty key.
  const pending = Boolean(ticket.sync?.pending_create);
  // One catalog sentence with the system as a value, never a join of a translated phrase (UX round 1, B1).
  const pendingLabel = system ? t_i18n("{system} ticket not created yet", { system }) : t_i18n("Ticket not created yet");
  const label = pending ? pendingLabel : system ? `${system} ${ticket.key}` : ticket.key;
  const sentence = ticketSyncSentence(
    ticket,
    t_i18n,
    (iso) => intl.formatDate(iso, { dateStyle: "medium", timeStyle: "short" }),
    (iso) => formatTimeAgo(intl, iso),
  );
  return (
    <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5 content-caption" data-testid="ctem-case-ticket" data-sync-state={state}>
      <span className="flex min-w-0 items-center gap-1 text-default-primary">
        <Icon name="clipboard-list" size={16} aria-hidden />
        {/* Compact sits inside a card link (the board): no nested anchor, the key is text. */}
        {ticket.url && !compact && !pending ? (
          <a
            href={ticket.url}
            target="_blank"
            rel="noreferrer"
            className="truncate underline-offset-2 hover:underline"
            onClick={(e) => e.stopPropagation()}
            data-testid="ctem-case-ticket-link"
          >
            {label}
          </a>
        ) : (
          <span className="truncate">{label}</span>
        )}
      </span>
      {!compact && !pending && <span className="whitespace-nowrap text-default-secondary">{t_i18n(TICKET_STATUS_LABELS[ticket.status])}</span>}
      {/* #3079: the priority the ticketing system holds, as it names it. */}
      {!compact && !pending && ticket.sync?.priority && (
        <span className="whitespace-nowrap text-default-secondary" data-testid="ctem-case-ticket-priority">
          {t_i18n("Priority: {priority}", { priority: ticket.sync.priority })}
        </span>
      )}
      <Tip content={sentence}>
        <span tabIndex={tabIndex} className={cn("inline-flex", TIP_WRAP_FOCUS_RING)} data-testid="ctem-case-ticket-sync">
          <Chip label={t_i18n(SYNC_LABELS[state])} severity={SYNC_TONE[state]} className="shrink-0" />
        </span>
      </Tip>
      {state === "error" && ticketing && !compact && (
        <Link to={ticketing.settings} className="whitespace-nowrap text-default-primary underline-offset-2 hover:underline" data-testid="ctem-case-ticket-fix">
          {t_i18n("Open the ticketing settings")}
        </Link>
      )}
    </span>
  );
}
