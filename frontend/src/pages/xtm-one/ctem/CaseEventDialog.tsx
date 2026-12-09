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
import { useFormatter } from "@/i18n";
import { toolDisplayName } from "@/lib/constants";
import { AUDIT_PHASE_LABEL, type AuditRow } from "@/lib/ctem-case-audit";
import { GATE_LABEL } from "./case-gates";
import { CASE_FACT_ICON, CaseAutonomyChip, CaseFactChip, CaseIcon, actorIcon, caseEventIcon } from "./case-icons";
import { GateDecisionRecord, gateAnswererName, gateRecordOf } from "./GateDecisionRecord";
import { eventIssueLabel } from "./case-issue-label";
import { evidenceRequestStep } from "./case-events";

interface CaseEventDialogProps {
  /** The row shown; null closes the dialog. */
  row: AuditRow | null;
  onClose: () => void;
  renderEvent: (event: CtemCaseEvent) => React.ReactNode;
  renderRun: (run: CtemCaseRun) => React.ReactNode;
  actorName: (row: AuditRow) => string;
  actionText: (row: AuditRow) => string;
  changeText: (event: CtemCaseEvent) => { from: string; to: string } | null;
  personName: (id: string | null | undefined) => string | null;
  /** The case's resolved gate records: a gate row shows the record of its key. */
  gates?: readonly CtemCaseGateRecord[];
  history?: readonly CtemCaseEvent[];
  /** Where the run page goes back to. */
  backTo: string;
}

/** One entry of a note's References line, read for a person (UX round 1 on #4375, B2). */
interface NoteReference {
  /** The marker the prose carries (`[1]`), null on a line written before the markers. */
  marker: string | null;
  kind: "run" | "work_item" | "gate" | "tool" | "other";
  /** The raw id or key: a tooltip or a link target, never visible text. */
  id: string;
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const REFERENCES_LINE = /\n*^References:[ \t]*(.+?)\s*$/im;

function referenceOf(entry: string): NoteReference | null {
  const marked = /^\[(\d+)\]\s*(.*)$/.exec(entry.trim());
  const marker = marked ? `[${marked[1]}]` : null;
  const rest = (marked ? marked[2] : entry).trim().replace(/\.$/, "");
  if (!rest) return null;
  // A legacy entry may still read "via <tool>" or "the run <id>": "via" names a tool.
  const named = /^(?:the\s+)?(decision item|work item|item|task|run|gate|key|tool|via)\s+(\S+)$/i.exec(rest);
  const word = named?.[1].toLowerCase() === "via" ? "tool" : (named?.[1].toLowerCase() ?? "");
  const id = named ? named[2] : rest;
  if (word === "run" || word === "task") return { marker, kind: "run", id };
  if (word.endsWith("item")) return { marker, kind: "work_item", id };
  if (word === "gate" || /^ctem(\.[a-z0-9_]+)+$/i.test(id)) return { marker, kind: "gate", id };
  if (word === "tool" || /^[a-z][a-z0-9]*(_[a-z0-9]+)+$/.test(id)) return { marker, kind: "tool", id };
  if (/^[a-z][a-z0-9_-]*:\S+$/i.test(id)) return { marker, kind: "work_item", id };
  return { marker, kind: "other", id };
}

/**
 * A note split into its prose and its trailing `References:` line (`ctem_case_audit.readable_note`):
 * the dialog draws the references as a section, by name, the raw ids kept for a tooltip (B2).
 */
function splitNoteReferences(note: string): { prose: string; references: NoteReference[] } {
  const match = REFERENCES_LINE.exec(note);
  if (!match) return { prose: note, references: [] };
  const references = match[1]
    .split(/;\s*/)
    .map(referenceOf)
    .filter((r): r is NoteReference => r !== null);
  if (references.length === 0) return { prose: note, references: [] };
  return { prose: (note.slice(0, match.index) + note.slice(match.index + match[0].length)).trim(), references };
}

function NoteReferences({ references, backTo }: { references: NoteReference[]; backTo: string }) {
  const { t_i18n } = useFormatter();
  const label = (ref: NoteReference): string => {
    if (ref.kind === "run") return t_i18n("Run");
    if (ref.kind === "work_item") return t_i18n("Work item");
    if (ref.kind === "gate") return GATE_LABEL[ref.id] ? t_i18n(GATE_LABEL[ref.id]) : t_i18n("Gate");
    if (ref.kind === "tool") return toolDisplayName(ref.id, t_i18n);
    return t_i18n("Reference");
  };
  const href = (ref: NoteReference): string | null => {
    if (!UUID.test(ref.id)) return null;
    if (ref.kind === "run") return `/operations/executions/${ref.id}`;
    if (ref.kind === "work_item") return `/tasks/work-items/${ref.id}`;
    return null;
  };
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
                <span>{label(ref)}</span>
              )}
            </li>
          );
        })}
      </ul>
    </section>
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
  const when = (at: string | null) => (at ? intl.formatDate(at, { dateStyle: "medium", timeStyle: "short" }) : null);
  const event = row?.kind === "event" ? row.event : null;
  const run = row?.kind === "run" ? row.run : null;
  const change = event && event.kind !== "gate" ? changeText(event) : null;
  const record = event?.kind === "gate" && event.from ? gateRecordOf(gates, event.from) : null;
  const fullNote = event?.kind === "note" ? (event.reason ?? "").trim() || (event.headline ?? "").trim() : "";
  const { prose: note, references } = splitNoteReferences(fullNote);
  // The member in words, never its id (#1936): a signal by its name, an issue by its CVE.
  const issue = event ? eventIssueLabel(event, t_i18n) : null;
  // An applied change's evidence is its `{ids, rollback}` JSON, drawn in words on the
  // Mobilization card: never printed raw here (UX round 1 on #2076, B2).
  const evidence =
    event && event.kind !== "gate" && event.kind !== "ticket" && event.kind !== "retest_requested" && event.kind !== "applied_change" &&
    // A request the platform closed says so in the title, never its stored marker (#4352).
    evidenceRequestStep(event) !== "closed"
      ? event.evidence
      : null;
  // Each thing said once (UX round 1 on #1708, B1): a gate row's record says what happened
  // and a note row's text sits under Note alone, so neither repeats it as a fact.
  const isNote = event?.kind === "note";
  const showWhat = !record && !isNote;
  const facts = [showWhat, !!change, !!issue, !!evidence].filter(Boolean).length;

  // Mounted only while a row is open: the content always holds its title (an accessible name).
  if (!row) return null;
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent size="md" data-testid="ctem-case-event-dialog">
        {
          <>
            <DialogHeader>
              <DialogTitle className="flex items-center gap-2">
                <CaseIcon name={caseEventIcon(row.kind === "run" ? "run" : row.event.kind)} className="text-default-secondary" />
                <span className="min-w-0">{isNote ? t_i18n("Added a note") : actionText(row)}</span>
              </DialogTitle>
              <DialogDescription>{when(row.at) ?? t_i18n("Not dated")}</DialogDescription>
            </DialogHeader>
            <DialogBody className="space-y-4 content-base">
              <div className="flex flex-wrap items-center gap-1.5" data-testid="ctem-case-event-chips">
                <CaseFactChip icon={actorIcon(row.actorType)} tone={row.actorType === "agent" ? "blue" : "neutral"} testId="ctem-case-event-actor">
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
                      <span>{`${change.from} → ${change.to}`}</span>
                    </Fact>
                  )}
                  {issue && (
                    <Fact icon="list-checks" label={t_i18n("Case issue")} testId="ctem-case-event-issue">
                      <span>{issue}</span>
                    </Fact>
                  )}
                  {evidence && (
                    <Fact icon="paperclip" label={t_i18n("Evidence")} testId="ctem-case-event-evidence">
                      <span className="break-all">{evidence}</span>
                    </Fact>
                  )}
                </dl>
              )}

              {note && (
                <section className="flex flex-col gap-1" aria-label={t_i18n("Note")}>
                  <h4 className="flex items-center gap-1.5 content-compact text-default-secondary">
                    <CaseIcon name={caseEventIcon("note")} />
                    {t_i18n("Note")}
                  </h4>
                  {/* Markdown, HTML shown as typed and never run (#4361, #4375 B3): older plain notes keep their line breaks. */}
                  <MarkdownText text={note} breaks htmlAsText className="content-base" testId="ctem-case-event-note" />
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

              {run && (
                <RouterLink
                  to={`/operations/executions/${run.id}`}
                  state={{ backTo, backLabel: "Back to Case" }}
                  className="inline-flex items-center gap-1.5 font-medium text-accent hover:underline"
                  data-testid="ctem-case-event-run-link"
                >
                  <CaseIcon name="external-link" />
                  {t_i18n("Open the run")}
                </RouterLink>
              )}
            </DialogBody>
          </>
        }
      </DialogContent>
    </Dialog>
  );
}
