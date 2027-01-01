// SPDX-License-Identifier: Apache-2.0

/**
 * One row of the case History opened in a dialog (#1679, slice 3): the row's
 * action as the title, its date under it, a strip of chips (who acted, the
 * phase, the autonomy class), the facts (what happened, the change, the issue,
 * the evidence) and the full body: a note's whole text, a gate's decision
 * record, a fleet run's link. The Table and the Timeline of the History open
 * the same dialog, so a row reads the same from both. The words come from the
 * page (`renderEvent`, `actionText`, `changeText`), never a raw key.
 */
import type * as React from "react";
import { Link as RouterLink } from "react-router-dom";
import type { IconName } from "@filigran/design-system";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import MarkdownText from "@/components/custom-dashboard/charts/MarkdownText";
import type { CtemCaseEvent, CtemCaseGateRecord, CtemCaseRun } from "@/hooks/api/useCtemCasesApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { toolDisplayName } from "@/lib/constants";
import { AUDIT_PHASE_LABEL, type AuditRow } from "@/lib/ctem-case-audit";
import { GATE_LABEL } from "./case-gates";
import { CASE_FACT_ICON, CaseAutonomyChip, CaseFactChip, CaseIcon, actorIcon, caseEventIcon } from "./case-icons";
import { GateDecisionRecord, gateAnswererName, gateRecordOf } from "./GateDecisionRecord";
import { eventIssueLabel } from "./case-issue-label";
import { evidenceRequestStep, isRecordEvidence, personReference, setApartNoteText } from "./case-events";
import { SHORT_ID, UUID, splitNoteReferences, type NoteReference } from "./note-references";
import { caseRunHref } from "./case-run-href";

interface CaseEventDialogProps {
  /** The row shown; null closes the dialog. */
  row: AuditRow | null;
  onClose: () => void;
  renderEvent: (event: CtemCaseEvent) => React.ReactNode;
  renderRun: (run: CtemCaseRun) => React.ReactNode;
  actorName: (row: AuditRow) => string;
  actionText: (row: AuditRow, exact?: boolean) => string;
  changeText: (event: CtemCaseEvent) => { from: string; to: string } | null;
  personName: (id: string | null | undefined) => string | null;
  /** The case's resolved gate records: a gate row shows the record of its key. */
  gates?: readonly CtemCaseGateRecord[];
  history?: readonly CtemCaseEvent[];
  /** Where the run page goes back to. */
  backTo: string;
}

function NoteReferences({ references, backTo }: { references: NoteReference[]; backTo: string }) {
  const { t_i18n } = useFormatter();
  const label = (ref: NoteReference): string => {
    if (ref.kind === "run") return t_i18n("Run");
    if (ref.kind === "work_item") return t_i18n("Work item");
    if (ref.kind === "gate") return GATE_LABEL[ref.id] ? t_i18n(GATE_LABEL[ref.id]) : t_i18n("Gate");
    if (ref.kind === "tool") return toolDisplayName(ref.id, t_i18n);
    if (ref.kind === "decision") return t_i18n("Decision");
    if (ref.kind === "case") return t_i18n("Case");
    // An entry the reader cannot classify is shown as written, never as a bare word (#4437).
    return ref.id;
  };
  const href = (ref: NoteReference): string | null => {
    if (!UUID.test(ref.id)) return null;
    if (ref.kind === "run") return caseRunHref(ref.id);
    if (ref.kind === "work_item" || ref.kind === "decision") return `/tasks/work-items/${ref.id}`;
    if (ref.kind === "case") return `/ctem/cases/${ref.id}`;
    return null;
  };
  // An 8-character prefix is the only handle the entry carries: shown beside the label, never dropped (#4437).
  const shortId = (ref: NoteReference): string | null => (ref.kind !== "other" && SHORT_ID.test(ref.id) ? ref.id : null);
  return (
    <section className="flex flex-col gap-1" aria-label={t_i18n("References")} data-testid="ctem-case-event-references">
      <h4 className="content-compact text-default-secondary">{t_i18n("References")}</h4>
      <ul className="flex flex-col gap-0.5 content-compact">
        {references.map((ref, i) => {
          const to = href(ref);
          return (
            <li key={`${ref.id}-${i}`} className="flex min-w-0 items-baseline gap-1.5" title={ref.id}>
              {ref.marker && <span className="text-default-secondary">{ref.marker}</span>}
              {to ? (
                <RouterLink to={to} state={{ backTo, backLabel: "Back to Case" }} className="font-medium text-accent hover:underline">
                  {label(ref)}
                </RouterLink>
              ) : (
                <span className="min-w-0 break-words">{label(ref)}</span>
              )}
              {shortId(ref) && <span className="font-mono text-default-secondary">{shortId(ref)}</span>}
              {ref.by && <span className="min-w-0 truncate text-default-secondary">{ref.by}</span>}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

/**
 * Where an actor's name links to (#5355): an agent the viewer may see (the server named it) to its page,
 * a person to their user page for an administrator, the system nowhere.
 */
export function actorHref(row: AuditRow, isAdmin: boolean): string | null {
  if (row.kind === "run") return row.run.agent_name && row.run.agent_id ? `/agents/${row.run.agent_id}` : null;
  const e = row.event;
  if (!UUID.test(e.actor)) return null;
  if (row.actorType === "agent") return e.actor_name ? `/agents/${e.actor}` : null;
  if (row.actorType === "person") return isAdmin ? `/users-and-groups/users/${e.actor}` : null;
  return null;
}

/** Where an owner value links to (#5355): a team to its group, a person to their user page, for an administrator. */
export function ownerHref(value: string | null | undefined, isAdmin: boolean): string | null {
  if (!isAdmin || !value) return null;
  const team = value.startsWith("group:") ? value.slice("group:".length) : null;
  if (team) return UUID.test(team) ? `/users-and-groups/groups/${team}` : null;
  return UUID.test(value) ? `/users-and-groups/users/${value}` : null;
}

/** The OpenCTI page a threat package event names (#5355): its Grouping or its draft, never a raw id. */
function packageHref(event: CtemCaseEvent): string | null {
  const url = (event.evidence ?? "").trim();
  return /^https?:\/\//.test(url) ? url : null;
}

function NamedLink({ to, external = false, testId, children }: { to: string | null; external?: boolean; testId: string; children: React.ReactNode }) {
  if (!to) return <span data-testid={testId}>{children}</span>;
  if (external) {
    return (
      <a href={to} target="_blank" rel="noopener noreferrer" className="font-medium text-accent hover:underline" data-testid={testId}>
        {children}
      </a>
    );
  }
  return (
    <RouterLink to={to} className="font-medium text-accent hover:underline" data-testid={testId}>
      {children}
    </RouterLink>
  );
}

/** One fact of the dialog: its icon and label, then its value. */
function Fact({ icon, label, testId, children }: { icon: IconName; label: string; testId: string; children: React.ReactNode }) {
  return (
    <div className="flex min-w-0 flex-col gap-1" data-testid={testId}>
      <dt className="flex items-center gap-1.5 content-compact text-default-secondary">
        <CaseIcon name={icon} />
        {label}
      </dt>
      <dd className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1 break-words">{children}</dd>
    </div>
  );
}

export function CaseEventDialog({
  row,
  onClose,
  renderEvent,
  renderRun,
  actorName,
  actionText,
  changeText,
  personName,
  gates,
  history,
  backTo,
}: CaseEventDialogProps) {
  const { t_i18n, intl } = useFormatter();
  const { isAdmin } = useAuth();
  const when = (at: string | null) => (at ? intl.formatDate(at, { dateStyle: "medium", timeStyle: "short" }) : null);
  const event = row?.kind === "event" ? row.event : null;
  const run = row?.kind === "run" ? row.run : null;
  const change = event && event.kind !== "gate" ? changeText(event) : null;
  const record = event?.kind === "gate" && event.from ? gateRecordOf(gates, event.from) : null;
  const fullNote = event?.kind === "note" ? (event.reason ?? "").trim() || (event.headline ?? "").trim() : "";
  // A set-apart note is drawn from its content (#7056), as plain text: a device name is never markdown.
  const apart = event ? setApartNoteText(event, t_i18n) : null;
  const { prose: note, references } = splitNoteReferences(apart ? "" : fullNote);
  // The member in words, never its id (#1936): a signal by its name, an issue by its CVE.
  const issue = event ? eventIssueLabel(event, t_i18n) : null;
  // An applied change's evidence is its `{ids, rollback}` JSON, drawn in words on the
  // Mobilization card: never printed raw here (UX round 1 on #2076, B2).
  const evidence =
    event && event.kind !== "gate" && event.kind !== "ticket" && event.kind !== "retest_requested" && event.kind !== "applied_change" &&
    // A threat package's page is its named link (#5355), never a raw URL.
    event.kind !== "threat_package" &&
    // A note a source wrote keeps its ids as a JSON record; its text already says it in words (UX round 2 on #6881, B2).
    !(event.kind === "note" && isRecordEvidence(event.evidence)) &&
    // An edited accepted reason says its previous words once, under What happened (UX round 1 on #6132, B1).
    event.kind !== "accepted_reason" &&
    // What a check read is a JSON record (#7377): its words are the reason and the page's result line.
    event.kind !== "case_check" &&
    // The product a fixed version is of is no evidence: What happened names it (UX round 2 on #7374, B9).
    event.kind !== "fixed_version" &&
    // The reference a person gave is said once, under What happened (UX round 1 on #7374, B1).
    !personReference(event) &&
    // A request the platform closed says so in the title, never its stored marker (#4352).
    evidenceRequestStep(event) !== "closed"
      ? event.evidence
      : null;
  // Each thing said once (UX round 1 on #1708, B1): a gate row's record says what happened
  // and a note row's text sits under Note alone, so neither repeats it as a fact.
  const isNote = event?.kind === "note";
  // The title says all there is of the signals a close set aside: what, and how many (#7548).
  const showWhat = !record && !isNote && event?.kind !== "signals_set_aside";
  // #5355: a threat package (its Grouping, or its draft while unvalidated) by its name, linked to OpenCTI.
  const pkg = event?.kind === "threat_package" ? packageHref(event) : null;
  const facts = [showWhat, !!change, !!issue, !!evidence, !!pkg].filter(Boolean).length;

  // Mounted only while a row is open: the content always holds its title (an accessible name).
  if (!row) return null;
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent size="md" data-testid="ctem-case-event-dialog">
        {
          <>
            <DialogHeader>
              <DialogTitle className="flex items-center gap-2">
                <CaseIcon name={row.kind === "run" ? caseEventIcon("run") : caseEventIcon(row.event.kind, row.event.to)} className="text-default-secondary" />
                <span className="min-w-0">{isNote ? t_i18n("Added a note") : actionText(row, true)}</span>
              </DialogTitle>
              <DialogDescription>{when(row.at) ?? t_i18n("Not dated")}</DialogDescription>
            </DialogHeader>
            <DialogBody className="space-y-4 content-base">
              <div className="flex flex-wrap items-center gap-1.5" data-testid="ctem-case-event-chips">
                <CaseFactChip
                  icon={actorIcon(row.actorType)}
                  tone={row.actorType === "agent" ? "blue" : "neutral"}
                  to={actorHref(row, isAdmin) ?? undefined}
                  testId="ctem-case-event-actor"
                >
                  {actorName(row)}
                </CaseFactChip>
                <CaseFactChip icon="waypoints" testId="ctem-case-event-phase">
                  {t_i18n(AUDIT_PHASE_LABEL[row.phase])}
                </CaseFactChip>
                <CaseAutonomyChip autonomy={row.autonomy} testId="ctem-case-event-autonomy" />
              </div>

              {/* Two columns only for two facts or more: one fact alone spans the body (B2). */}
              {facts > 0 && (
                <dl className={facts > 1 ? "grid grid-cols-1 gap-x-6 gap-y-3 sm:grid-cols-2" : "grid grid-cols-1 gap-y-3"}>
                  {showWhat && (
                    <Fact icon={CASE_FACT_ICON.meaning} label={t_i18n("What happened")} testId="ctem-case-event-what">
                      {run ? renderRun(run) : event ? renderEvent(event) : null}
                    </Fact>
                  )}
                  {change && (
                    <Fact icon={CASE_FACT_ICON.state} label={t_i18n("Change (from → to)")} testId="ctem-case-event-change">
                      {event?.kind === "owner" ? (
                        <span>
                          <NamedLink to={ownerHref(event.from, isAdmin)} testId="ctem-case-event-owner-from">
                            {change.from}
                          </NamedLink>
                          {" → "}
                          <NamedLink to={ownerHref(event.to, isAdmin)} testId="ctem-case-event-owner-to">
                            {change.to}
                          </NamedLink>
                        </span>
                      ) : (
                        <span>{`${change.from} → ${change.to}`}</span>
                      )}
                    </Fact>
                  )}
                  {issue && (
                    <Fact icon="list-checks" label={t_i18n("Case issue")} testId="ctem-case-event-issue">
                      <span>{issue}</span>
                    </Fact>
                  )}
                  {pkg && event && (
                    <Fact icon="paperclip" label={t_i18n("Threat package")} testId="ctem-case-event-package">
                      <NamedLink to={pkg} external testId="ctem-case-event-package-link">
                        {(event.reason ?? "").trim() || t_i18n("Open in OpenCTI")}
                      </NamedLink>
                    </Fact>
                  )}
                  {evidence && (
                    <Fact icon="paperclip" label={t_i18n("Evidence")} testId="ctem-case-event-evidence">
                      <span className="break-all">{evidence}</span>
                    </Fact>
                  )}
                </dl>
              )}

              {(apart || note) && (
                <section className="flex flex-col gap-1" aria-label={t_i18n("Note")}>
                  <h4 className="flex items-center gap-1.5 content-compact text-default-secondary">
                    <CaseIcon name={caseEventIcon("note")} />
                    {t_i18n("Note")}
                  </h4>
                  {/* Markdown, HTML shown as typed and never run (#4361, #4375 B3): older plain notes keep their line breaks. */}
                  {apart ? (
                    <p className="content-base break-words" data-testid="ctem-case-event-note">{apart}</p>
                  ) : (
                    <MarkdownText text={note} breaks htmlAsText className="content-base" testId="ctem-case-event-note" />
                  )}
                </section>
              )}

              {references.length > 0 && <NoteReferences references={references} backTo={backTo} />}

              {record && (
                <GateDecisionRecord
                  record={record}
                  byLabel={record.answered_by?.name ? null : gateAnswererName(record, history, (id) => personName(id))}
                  testId="ctem-case-event-gate-record"
                />
              )}
            </DialogBody>
          </>
        }
      </DialogContent>
    </Dialog>
  );
}
