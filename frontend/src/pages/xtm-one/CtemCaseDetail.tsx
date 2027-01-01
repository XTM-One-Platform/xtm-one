// SPDX-License-Identifier: Apache-2.0

/**
 * One CTEM case `/ctem/cases/:id` (dev-docs/ctem-cases.md section 7.3): the
 * fix as title, its state actions, the summary, the issues it closes and its
 * history, as the caller sees them (#11613). A member issue the caller cannot
 * see in its source product is a "Restricted" row in the same layout and at
 * the same height as a visible row (OpenCTI's pattern), with nothing about it
 * but that word; a case the caller sees nothing of answers 404.
 */
import { useMemo, useState, type ComponentProps } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { Icon, Textarea } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./ctem/case-icons";
import { DataTable, TOOLBAR_CONTROL_HEIGHT, rowLinesOf, type DataTableColumn } from "@/components/ui/data-table";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { DateFilterInput } from "@/components/ui/date-filter-input";
import { ModulePivotLink } from "@/components/ui/module-pivot-link";
import { SourceBadge } from "@/components/ui/source-badge";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { NotFoundState } from "@/components/ui/not-found-state";
import { SettingsField, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { ListSkeleton, PageSkeleton } from "@/components/ui/skeleton";
import { StatCard } from "@/components/ui/stat-card";
import { useToast } from "@/components/ui/toast";
import { Input } from "@/components/ui/input";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useMe, useUserDirectoryByIds } from "@/hooks/api/useAuthApi";
import { useGroups } from "@/hooks/api/useGroupApi";
import { useCtemRights } from "@/hooks/useCtemRights";
import {
  CTEM_CASE_LIST_KEY,
  cachedCaseSummary,
  isOpenCaseState,
  isRestrictedIssue,
  useCtemCase,
  useCtemCases,
  useCtemCaseRuns,
  useSplitCtemCase,
  useUpdateCtemCase,
  type CtemCaseEvent,
  type CtemCaseIssue,
  type CtemCaseList,
  type CtemCaseRun,
  type CtemCaseUpdate,
  type CtemCaseVisibleIssue,
} from "@/hooks/api/useCtemCasesApi";
import { useAgenticAIEnabled } from "@/hooks/usePlatformConfig";
import { useFormatter } from "@/i18n";
import { formatEndDay } from "@/lib/accepted-risk-end-day";
import { useOpenAcceptedRisk } from "@/hooks/useOpenAcceptedRisk";
import { CASE_RUN_LINE, caseRunLine } from "@/lib/ctem-case-activity";
import { auditChange, auditRows, personReason, reasonLabel, type AuditRow } from "@/lib/ctem-case-audit";
import { CaseAuditTrail } from "./ctem/CaseAuditTrail";
import { timelineOutcome, type TimelineOutcome } from "@/lib/ctem-fleet-timeline";
import { isNotFoundError } from "@/lib/api";
import { CTEM_PRODUCT_INFO } from "@/lib/constants";
import { formatList } from "@/lib/format-list";
import { exactCount, formatCount } from "@/lib/number-format";
import { useNow } from "@/hooks/useTick";
import { CaseLoopLine, CaseUrgencyChip, RetestChip, hasRetestData, retestRank } from "./ctem/case-loop";
import { CaseNextCheckLine } from "./ctem/case-next-check";
import { CaseCheckNowButton, CaseCheckResult } from "./ctem/case-check-now";
import { CaseEvidenceReadLine } from "./ctem/case-evidence-read";
import { headerFullText } from "./ctem/case-header-text";
import { CaseWaitsOnLine } from "./ctem/case-waits-on";
import { CaseTicketChip, CaseTicketOpenButton, CaseTicketRelinkNotice } from "./ctem/case-ticket";
import { acceptanceMaxDay } from "./ctem/case-acceptance";
import { CaseAcceptedRiskCard } from "./ctem/CaseAcceptedRiskCard";
import { keyVersion } from "./ctem/case-version";
import { CaseAttackPath } from "./ctem/CaseAttackPath";
import { CaseExploitation } from "./ctem/CaseExploitation";
import { acceptedReasonFacts, caseEventLabel, caseEventSubject, evidenceRequestStep, fixedVersionSource, isRetestFinished, personReference, retestPlatform, setApartNote, setApartNoteText, validationReasonText } from "./ctem/case-events";
import {
  PQC_DEADLINE_RISK_LABELS,
  PQC_REQUIREMENT_LABELS,
  pqcDeadlineRiskFacts,
  pqcDeadlineRiskOf,
  pqcDeadlineRiskText,
} from "./ctem/pqc-compliance";
import { GATE_LABEL, GATE_OUTCOME_LABEL, GATE_REASON_LABEL, gateReason, gateRowDetail, isGateOutcome, isUserId } from "./ctem/case-gates";
import { cvssCellText } from "./ctem/case-cvss-line";
import { CaseAnalystReview } from "./ctem/CaseAnalystReview";
import { CaseValidation } from "./ctem/CaseValidation";
import { CaseCryptoComponents } from "./ctem/CaseCryptoComponents";
import { CaseDataContext } from "./ctem/CaseDataContext";
import { CaseRisk } from "./ctem/CaseRisk";
import { CaseMobilization } from "./ctem/CaseMobilization";
import { CaseDecisions } from "./ctem/CasePhaseSections";
import { APPLIED_CHANGE_KIND_LABEL, appliedChangeKindLabel, isAppliedChangeKind } from "./ctem/case-mobilization";
import { CaseRunningVersions } from "./ctem/CaseRunningVersions";
import { CaseAffectedAssets } from "./ctem/CaseAffectedAssets";
import { CaseAssetsNotInInventory } from "./ctem/CaseAssetsNotInInventory";
import { CaseFindings } from "./ctem/CaseFindings";
import { CaseVersionsAssetsRow, pairVersionsAndAssets, versionsOrAssetsRender } from "./ctem/CaseVersionsAssetsRow";
import { CaseOpenedBy } from "./ctem/CaseOpenedBy";
import { CaseAssetsCard } from "./ctem/CaseAssetsCard";
import { CaseAssetsPendingCard } from "./ctem/CaseDeviceListStatus";
import { MultiSelect } from "@/components/ui/multi-select";
import { isSignalIssue, issueLabel, memberAssetCount, memberKev, signalCaption, signalLensLabel, signalPathLabel, signalPivot } from "./ctem/case-issue-label";
import { signalSourcePhrase } from "./ctem/loop/SignalLoopTrace";
import { ToneBadge } from "@/components/ui/tone-badge";
import { CaseOwnedBy } from "./ctem/CaseOwnedBy";
import { CaseChatButton } from "./ctem/CaseChatButton";
import { CaseLoopProvider } from "./ctem/CaseSectionReason";
import { loopFleetOf } from "./ctem/case-loop-reason";
import { useHeldGates } from "./ctem/gate-applying";
import { byCaseActivity, caseAutomations, caseLoopWait, caseSources, caseWork } from "./ctem/case-workers";
import { caseCatchUp } from "./ctem/case-catch-up";
import { CaseWorkCard } from "./ctem/CaseWorkCard";
import { CaseDecisionDialogProvider } from "./ctem/CaseDecisionDialog";
import { useFleets } from "@/hooks/api/useFleetApi";
import { useAssignments } from "@/hooks/api/useAssignmentApi";
import { useAgents } from "@/hooks/api/useAgentApi";
import { usePlatformRegistrations } from "@/hooks/api/usePlatformApi";
import { useModuleBaseUrls } from "@/hooks/useModuleBaseUrls";
import { pivotModuleOf } from "@/lib/module-pivot";
import { CaseAttentionNow } from "./ctem/CaseAttentionNow";
import { CaseOwnerWhy } from "./ctem/CaseOwnerWhy";
import { owningTeam } from "./ctem/case-owner-why";
import { CASE_STATE_LABEL, CaseOwner, CaseStateChip, CaseVersionChip } from "./ctem/cases-shared";
import { EntityHeaderMoreActions, EntityPageHeader } from "@/components/ui/entity-page-header";
import type { OverflowMenuItem } from "@/components/ui/overflow-menu";
import { caseActionDef, caseHeaderActions, primaryCaseAction, type CaseActionId } from "./ctem/case-actions";
import { useCaseActionDialogs } from "./ctem/CasesBulkActions";
import { useCaseByHandDialogs } from "./ctem/CaseByHandDialogs";
import { CaseFixedVersionEntry } from "./ctem/CaseFixedVersionEntry";
import { useCaseDelete } from "./ctem/CasesDeleteAction";

/** A table row: the issue and its place, so restricted rows keep a stable key. */
interface IssueRow {
  key: string;
  issue: CtemCaseIssue;
}

const REASON_MAX = 500;

/** The day a date input holds, `yyyy-mm-dd`, as the end of that day in UTC. */
function endOfDayIso(day: string): string {
  return `${day}T23:59:59Z`;
}

function inDays(days: number): string {
  const d = new Date(Date.now() + days * 86_400_000);
  return d.toISOString().slice(0, 10);
}

/* Library glyphs (no direct lucide-react import, src/no-direct-lucide-import.test.ts) handed to
   the shared components that take a glyph component: they size them through className. */
type Glyph = ComponentProps<typeof StatCard>["icon"];
const CaseGlyph = (({ className }: { className?: string }) => <Icon name="briefcase" size={16} className={className} />) as unknown as Glyph;

/** The cell of a restricted row: the word, nothing about the issue (#11613). */
function RestrictedCell() {
  const { t_i18n } = useFormatter();
  return (
    <span className="flex items-center gap-1.5 text-default-secondary" data-testid="ctem-case-restricted">
      <Icon name="lock" size={16} className="shrink-0" />
      {t_i18n("Restricted")}
    </span>
  );
}

/** The status word of a `ticket` history row, translated where drawn (#1032). */
const TICKET_EVENT_STATUS: Record<string, string> = {
  open: "Open (status)",
  in_progress: "In progress",
  done: "Done",
  cancelled: "Cancelled",
};

/** The ticket a history row names (`integration:key`), its key alone: never the integration id. */
function ticketKeyOf(evidence: string | null): string | null {
  if (!evidence) return null;
  const at = evidence.indexOf(":");
  return at >= 0 ? evidence.slice(at + 1) || null : evidence;
}

/** The OpenAEV event of a `source_event` history row, translated where drawn (#956). */
const SOURCE_EVENT_LABEL: Record<string, string> = {
  simulation_finished: "Simulation finished",
  // A one-off validation of one inject runs as an atomic test (#4628).
  atomic_test_finished: "Atomic test finished",
  finding_updated: "Finding updated",
  finding_deleted: "Finding deleted",
  // The simulation's attack path reached a high or very high criticality asset (CTEM-13-UI, #1142).
  critical_asset_reached: "Critical asset reached",
};

/** The result word of a validation history row, translated where drawn. */
const VALIDATION_RESULT_LABEL: Record<string, string> = {
  passed: "Passed",
  not_exposed: "Not exposed",
  exposed: "Exposed",
  failed: "Failed",
  pending: "Pending",
  inconclusive: "Inconclusive",
};

/**
 * The word of one side of an event's from -> to, through the labels its action uses
 * (UX round 1 on #1520, B3): never a raw key such as `needs_attention`; null when the
 * value has no label (UX round 2, B1), so the row shows no change rather than a key.
 */
function changeWord(kind: string, value: string): string | null {
  if (kind === "ticket") return TICKET_EVENT_STATUS[value] ?? null;
  if (kind === "validation") return VALIDATION_RESULT_LABEL[value] ?? null;
  return CASE_STATE_LABEL[value as keyof typeof CASE_STATE_LABEL] ?? null;
}

/**
 * The badge of a fleet run on the case history, the keys the fleet timeline
 * uses (one run). @i18n-keys
 */
const RUN_OUTCOME_LABELS = {
  succeeded: "Run outcome: succeeded",
  incomplete: "Run outcome: incomplete",
  failed: "Run outcome: failed",
  running: "Run outcome: running",
  pending: "Run outcome: pending",
  interrupted: "Run outcome: interrupted",
  cancelled: "Run outcome: cancelled",
} as const satisfies Record<TimelineOutcome, string>;

const RUN_OUTCOME_VARIANTS: Partial<Record<TimelineOutcome, "success" | "warning" | "destructive" | "secondary">> = {
  succeeded: "success",
  incomplete: "warning",
  failed: "destructive",
  interrupted: "warning",
};

type DialogKind = "start" | "resolve" | "accept" | "reopen" | "split" | "reason" | null;

/**
 * The fixed version of one issue and where OpenCTI's knowledge came from (CTEM-11, #946; shown by #928):
 * the remediating Software, else the course of action, else "unknown"; a declared version OpenCTI
 * holds no Software of is named, never guessed.
 */
function issueVersionCaption(issue: CtemCaseVisibleIssue, t: (key: string, values?: Record<string, string | number>) => string): string | null {
  if (issue.not_affected || issue.source !== "opencti") return null;
  const unknownDeclared = issue.declared_version_known === false ? issue.installed_version : null;
  return issue.fixed_version && issue.fixed_by
    ? t("Matched on Software {software}", { software: issue.fixed_by })
    : issue.fixed_version && issue.course_of_action_name
      ? t("Named by {courseOfAction}", { courseOfAction: issue.course_of_action_name })
      : unknownDeclared
        ? t("Version {version} not known to OpenCTI", { version: unknownDeclared })
        : null;
}

function IssueVersion({ issue }: { issue: CtemCaseVisibleIssue }) {
  const { t_i18n } = useFormatter();
  if (issue.not_affected || issue.source !== "opencti") return null;
  const secondary = issueVersionCaption(issue, t_i18n);
  return (
    <span className="flex min-w-0 flex-col" data-testid="ctem-case-issue-version">
      <span>{issue.fixed_version ?? t_i18n("Unknown")}</span>
      {secondary && <IssueCaption text={secondary} />}
    </span>
  );
}

/**
 * The secondary line of an Issues cell (UX round 3 B1 and round 4 B1 on #931): one line, cut
 * with an ellipsis, the full sentence in the tooltip, so every row keeps the two-line height at
 * 1080 and 1728 (Design standards s.3). The shared TruncatedText draws the design-system
 * tooltip only when the line is cut. The cap gives the auto-layout cell a width (13.ak) and
 * follows the table's own container: 9 rem below 72 rem, so the Fixed version and State
 * columns hold about 168 px each and the table fits a 1080 screen without a sideways scroll;
 * 24 rem (384 px) from 72 rem, about the content width of each column at 1728, so a caption
 * that fits its cell reads whole (UX round 5 B1: 18 rem cut a 371 px caption in a 375 px cell).
 */
function IssueCaption({ text }: { text: string }) {
  return <TruncatedText text={text} className="max-w-[9rem] @6xl:max-w-[24rem] content-compact text-default-secondary" />;
}

export default function CtemCaseDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const navigate = useNavigate();
  // Opened from a work item's "Open the case" (#2370): Back returns to that item.
  const back = useLocation().state as { backTo?: string; backLabel?: string } | null;
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const { data: me } = useMe();
  const ctemRights = useCtemRights();
  const { data: kase, isLoading, error, isError, refetch } = useCtemCase(id);
  const agenticLicensed = useAgenticAIEnabled();
  const { data: caseRuns } = useCtemCaseRuns(id, agenticLicensed);
  // The History as an audit trail grouped by CTEM phase (#1490): events and fleet runs, each with its phase and autonomy class.
  const activity = useMemo(() => auditRows(kase?.history ?? [], caseRuns?.runs), [kase, caseRuns]);
  // Who works the case (#1266): every automation on the case events, whatever fleet or agent
  // owns it, and the runs those events started here; the products each section is written from.
  const fleets = useFleets({ optional: true, enabled: agenticLicensed });
  const loopFleet = loopFleetOf(fleets.data);
  const assignments = useAssignments();
  const agents = useAgents();
  const { data: registrations } = usePlatformRegistrations();
  const work = useMemo(
    () =>
      caseWork({
        licensed: agenticLicensed,
        // Only the automations that can start on THIS case: its events and its filter (UX round 1 on #1275, B1).
        automations:
          assignments.isError || assignments.data === undefined || !kase
            ? undefined
            : // #5355: the agents that worked the case most come first, as the server counted their writes.
              byCaseActivity(caseAutomations(assignments.data, agents.data, { id: kase.id, trigger_path: kase.trigger_path }), kase.workers),
        runs: caseRuns?.runs,
      }),
    [agenticLicensed, assignments.data, assignments.isError, agents.data, caseRuns, kase],
  );
  // What the loop waits on between runs: its open gate, else the stage the case reached.
  // A gate whose recorded answer is held waits for nobody (#6580).
  const heldGates = useHeldGates();
  const loopWait = useMemo(
    () =>
      caseLoopWait({
        state: kase?.state,
        gates: kase?.gates,
        otherDecisions: kase?.other_decisions,
        // A New case's place in the catch-up backlog, or its spent asks (#2811).
        catchUp: kase ? caseCatchUp(kase) : undefined,
        // The open cards keyed outside the gate catalog, named when no gate waits (#5740).
        caseDecisions: kase?.case_decisions,
        heldGates,
        // The list's reading (#7226): a card this viewer may not read is still said to be waited on.
        waitsOn: kase?.waits_on,
      }),
    [kase, heldGates],
  );
  const loopState = useMemo(() => ({ sources: caseSources(registrations) }), [registrations]);
  const moduleUrls = useModuleBaseUrls();
  const update = useUpdateCtemCase(id);
  const openAcceptedRisk = useOpenAcceptedRisk();
  const split = useSplitCtemCase();
  // The More actions menu shares the Cases bulk bar's dialogs (#1751): owner, due date and
  // Merge into another open case hit the same endpoints as the bulk bar. The 200-case list
  // is read only once Merge is asked for (#1986), never on open: it doubled the first read.
  const [mergeAsked, setMergeAsked] = useState(false);
  const allCases = useCtemCases({ throwOnError: false, enabled: mergeAsked });
  const mergeTargets = useMemo(
    () => (allCases.data?.cases ?? []).filter((c) => c.id !== id && isOpenCaseState(c.state)),
    [allCases.data, id],
  );
  // The list row of this case, when the Cases list is cached (#1986): the header is drawn
  // from it while the case is read, so a click from the list paints at once.
  const queryClient = useQueryClient();
  const listed = kase ? undefined : cachedCaseSummary(queryClient.getQueryData<CtemCaseList>(CTEM_CASE_LIST_KEY), id);
  const listedOwner = listed?.owner_user_id ?? null;
  const caseActions = useCaseActionDialogs({
    cases: kase ? [kase] : [],
    onDone: () => void refetch(),
    mergeTargets,
    mergeTargetsLoading: mergeAsked && allCases.isPending,
    onMerged: (targetId) => navigate(`/ctem/cases/${targetId}`),
  });
  // The steps a person writes on the case by hand (#7345), with or without a fleet.
  const byHand = useCaseByHandDialogs(kase, id);
  // Delete, administrators only, last row of More actions (#1950): the list's dry run and challenge, then back to the list.
  const caseDelete = useCaseDelete(kase ? [kase.id] : [], () => navigate("/ctem/cases"));
  const [picked, setPicked] = useState<string[]>([]);
  const [splitTitle, setSplitTitle] = useState("");
  const [dialog, setDialog] = useState<DialogKind>(null);
  const [reason, setReason] = useState("");
  const [evidence, setEvidence] = useState("");
  const [expiry, setExpiry] = useState(acceptanceMaxDay);
  const [formError, setFormError] = useState<string | null>(null);
  // The SLA countdown of the header moves without a reload (#892).
  const now = useNow(60_000);

  const actorIds = useMemo(() => {
    const ids = new Set<string>();
    if (kase?.owner_user_id) ids.add(kase.owner_user_id);
    // The other asset group owners the owner explanation names (#2571).
    for (const c of kase?.owner_contributors ?? []) if (c.user_id && isUserId(c.user_id)) ids.add(c.user_id);
    for (const e of kase?.history ?? []) {
      if (/^[0-9a-f-]{36}$/i.test(e.actor)) ids.add(e.actor);
      // A gate answered by a person names them by id in its reason.
      if (e.kind === "gate" && e.to === "answered" && isUserId(e.reason)) ids.add(e.reason);
      // An owner change names both owners by id (UX round 2 on #1520, B1).
      if (e.kind === "owner") for (const v of [e.from, e.to]) if (v && isUserId(v)) ids.add(v);
    }
    return [...ids];
  }, [kase]);
  // While the case is read, the owner of its list row is the one person the header names.
  const { data: people } = useUserDirectoryByIds(listedOwner ? [listedOwner] : actorIds);
  const personName = (personId: string | null | undefined) =>
    personId ? (people?.find((p) => p.id === personId)?.full_name ?? null) : null;
  // A team owns a case alone (#5271): the header names it instead of a person.
  const { data: groups } = useGroups();
  const teamName = (groupId: string | null | undefined) => (groupId ? (groups?.find((g) => g.id === groupId)?.name ?? null) : null);

  // The audit trail's words (#1490): who acted, and what each event or run did, the long body of a note left to its expand.
  const actorNameOf = (row: AuditRow): string => {
    if (row.kind === "run") return row.run.agent_name ?? t_i18n("Agent");
    const e = row.event;
    if (row.actorType === "system") return t_i18n("System");
    return personName(e.actor) ?? e.actor_name ?? t_i18n(row.actorType === "person" ? "A person" : "Agent");
  };
  const eventLabel = (e: CtemCaseEvent) => {
    if (e.kind === "ticket" && !e.from) return t_i18n("Ticket created");
    // A past compliance deadline is overdue, never "at risk" (UX round 5 on #3981, B1).
    const risk = pqcDeadlineRiskOf(e);
    if (risk) return t_i18n(PQC_DEADLINE_RISK_LABELS[risk.status]);
    // An evidence request reads by its step: asked, received, or closed by the platform (#4352).
    return t_i18n(caseEventLabel(e) ?? "Changed the case");
  };
  // The from -> to in words (UX round 2 on #1520, B1): the owner by name, the due date in
  // the user's locale on screen and as an ISO date in the CSV, a state by its label.
  const changeTextOf = (e: CtemCaseEvent, forCsv = false) =>
    auditChange(e, {
      word: (kind, value) => {
        const word = changeWord(kind, value);
        return word === null ? null : t_i18n(word);
      },
      person: (personId) => personName(personId) ?? t_i18n("a person"),
      // A team owner (#5271) reads by its name, never "a person".
      team: (groupId) => teamName(groupId) ?? t_i18n("a team"),
      date: (iso) => (forCsv ? iso.slice(0, 10) : intl.formatDate(iso, { dateStyle: "medium" })),
    });
  const riskDay = (iso: string) => intl.formatDate(iso, { dateStyle: "medium", timeZone: "UTC" });
  const deadlineRiskTextOf = (e: CtemCaseEvent): string | null => {
    const risk = pqcDeadlineRiskOf(e);
    return risk ? pqcDeadlineRiskText(risk, t_i18n, riskDay) : null;
  };
  // A deadline risk row of the History table reads on two lines (UX round 5 on #3981, B2): the
  // status label and the requirement, then the deadline and the endpoints, each cut on its own.
  const actionLinesOf = (row: AuditRow): [string, string] | null => {
    if (row.kind !== "event") return null;
    // A set-apart note keeps its device names on their own line, so they show without hovering (#7056).
    const apart = setApartNote(row.event, t_i18n);
    if (apart?.names) return [apart.sentence, apart.names];
    const risk = pqcDeadlineRiskOf(row.event);
    if (!risk) return null;
    return [
      t_i18n("{label}: {detail}", { label: eventLabel(row.event), detail: t_i18n(PQC_REQUIREMENT_LABELS[risk.requirement]) }),
      pqcDeadlineRiskFacts(risk, t_i18n, riskDay),
    ];
  };
  // A count reads compact where it is drawn, exact in the tooltip, the dialog title and the CSV (UX round 1 on #7554, B1).
  const actionTextOf = (row: AuditRow, exact = false): string => {
    if (row.kind === "run") return t_i18n(CASE_RUN_LINE[caseRunLine(timelineOutcome(row.run.outcome, row.run.status))]);
    const e = row.event;
    // "Changed the state to" carries its target, as the Timeline does, so the Action
    // reads whole when the Change column is hidden (UX round 2 on #1520, B3).
    if (e.kind === "state" && e.to) {
      const target = changeWord("state", e.to);
      const label = target ? `${eventLabel(e)} ${t_i18n(target)}` : eventLabel(e);
      // With the words the person gave for it, as the Timeline reads (#7345).
      const why = validationReasonText(e, t_i18n) ?? personReason(e);
      return why ? t_i18n("{label}: {detail}", { label, detail: why }) : label;
    }
    // A set-apart note reads from its content, never its stored reason (UX round 1 on #7086, B1).
    const apart = setApartNoteText(e, t_i18n);
    if (apart) return apart;
    // Every member event names its member (#1936, #4352: two "Closed an issue" rows of one pass
    // read as a double write), and an evidence request what it asked or why it closed, on
    // screen and in the CSV.
    const subject = caseEventSubject(e, t_i18n, (value) => (exact ? exactCount : formatCount)(intl.locale, value));
    if (subject) return t_i18n("{label}: {detail}", { label: eventLabel(e), detail: subject });
    // An applied change names its kind, on screen and in the CSV (UX round 1 on #2076, B1).
    const changeKind = appliedChangeKindLabel(e);
    if (changeKind) return `${eventLabel(e)}: ${t_i18n(changeKind)}`;
    // A compliance deadline at risk names its requirement, status, deadline and endpoints (UX round 4 on #3981, B1).
    const risk = deadlineRiskTextOf(e);
    if (risk) return t_i18n("{label}: {detail}", { label: eventLabel(e), detail: risk });
    const said = reasonLabel(e);
    const detail =
      e.kind === "gate" ? gateRowDetail(e, t_i18n) : said ? t_i18n(said) : e.kind === "note" ? (e.headline ?? "") : "";
    return detail ? `${eventLabel(e)}: ${detail}` : eventLabel(e);
  };
  const renderRun = (run: CtemCaseRun) => {
    const outcome = timelineOutcome(run.outcome, run.status);
    return (
      <>
        <span className="font-medium">{run.agent_name ?? t_i18n("Agent")}</span>
        <Link
          to={`/operations/executions/${run.id}`}
          state={{ backTo: `/ctem/cases/${id}`, backLabel: "Back to Case" }}
          aria-label={t_i18n("Open run of {agent}", { agent: run.agent_name ?? t_i18n("Agent") })}
          className="hover:underline"
        >
          {t_i18n(CASE_RUN_LINE[caseRunLine(outcome)])}
        </Link>
        {outcome && (
          <Badge variant={RUN_OUTCOME_VARIANTS[outcome] ?? "secondary"} className="shrink-0">
            {t_i18n(RUN_OUTCOME_LABELS[outcome])}
          </Badge>
        )}
      </>
    );
  };
  const renderEvent = (e: CtemCaseEvent) => {
    const why = e.kind === "gate" ? gateReason(e.reason, e.to) : null;
    const known = reasonLabel(e);
    const reasonText = validationReasonText(e, t_i18n) ?? fixedVersionSource(e, t_i18n) ?? (known ? t_i18n(known) : personReason(e));
    const reference = personReference(e);
    return (
      <>
        <span>{eventLabel(e)}</span>
        {(e.kind === "ticket" || e.kind === "retest_requested") && ticketKeyOf(e.evidence) && (
          <span className="font-medium" data-testid="ctem-case-ticket-event">{ticketKeyOf(e.evidence)}</span>
        )}
        {e.kind === "ticket" && e.from && e.to && (
          <span>
            {t_i18n("{from} to {to}", {
              from: t_i18n(TICKET_EVENT_STATUS[e.from] ?? e.from),
              to: t_i18n(TICKET_EVENT_STATUS[e.to] ?? e.to),
            })}
          </span>
        )}
        {e.issue === "Restricted" && <span className="text-default-secondary">{t_i18n("Restricted")}</span>}
        {deadlineRiskTextOf(e) && (
          <span className="text-default-secondary" data-testid="ctem-case-deadline-risk">{deadlineRiskTextOf(e)}</span>
        )}
        {e.to && e.kind === "state" && <span>{t_i18n(CASE_STATE_LABEL[e.to as keyof typeof CASE_STATE_LABEL] ?? e.to)}</span>}
        {e.kind === "retargeted" && keyVersion(e.to) && <span>{keyVersion(e.to)}</span>}
        {e.kind === "fixed_version" && <span className="min-w-0 break-words font-medium">{caseEventSubject(e, t_i18n, String)}</span>}
        {e.to && e.kind === "validation" && <span>{t_i18n(VALIDATION_RESULT_LABEL[e.to] ?? e.to)}</span>}
        {e.to && e.kind === "source_event" && (
          <span data-testid="ctem-case-source-event">{isRetestFinished(e) ? retestPlatform(e) : t_i18n(SOURCE_EVENT_LABEL[e.to] ?? e.to)}</span>
        )}
        {e.kind === "gate" && e.from && <span data-testid="ctem-case-gate">{t_i18n(GATE_LABEL[e.from] ?? e.from)}</span>}
        {e.kind === "gate" && isGateOutcome(e.to) && <span className="font-medium">{t_i18n(GATE_OUTCOME_LABEL[e.to])}</span>}
        {e.kind === "gate" && e.to === "answered" && (
          <span className="text-default-secondary">
            {t_i18n("by {name}", { name: (e.reason && personName(e.reason)) || t_i18n("a person") })}
          </span>
        )}
        {why && <span className="text-default-secondary">{t_i18n(GATE_REASON_LABEL[why.kind], { runbook: why.runbook ?? "" })}</span>}
        {/* A note reads its headline, its body behind "Show more" (#1490); any other reason is short. */}
        {e.kind === "note"
          ? (e.headline ?? e.reason) && <span className="text-default-secondary" data-testid="ctem-audit-headline">{setApartNoteText(e, t_i18n) ?? e.headline ?? e.reason}</span>
          : e.kind === "case_check"
            ? // What a check read is kept as a JSON record (#7377): the row's own sentence says it, through the header guard.
              headerFullText(e.reason) && <span className="text-default-secondary" data-testid="ctem-audit-check-reason">{headerFullText(e.reason)}</span>
            : e.kind !== "gate" &&
            reasonText && (
              <span className="min-w-0 break-words text-default-secondary" data-testid="ctem-audit-reason">
                {reasonText}
              </span>
            )}
        {/* An applied change names its kind; what was pushed and the rollback are on the Mobilization card (#2061). */}
        {e.kind === "applied_change" && isAppliedChangeKind(e.to) && (
          <span className="font-medium" data-testid="ctem-case-applied-change-event">{t_i18n(APPLIED_CHANGE_KIND_LABEL[e.to])}</span>
        )}
        {/* #6126: an edited accepted reason names the previous words and the relaying agent, translated, once. */}
        {acceptedReasonFacts(e, t_i18n)?.map((fact) => (
          <span key={fact} className="text-default-secondary" data-testid="ctem-case-accepted-reason-fact">{fact}</span>
        ))}
        {/* A request the platform closed says so in its label, never its stored evidence (#4352). */}
        {evidenceRequestStep(e) === "closed" && (
          <span className="text-default-secondary" data-testid="ctem-case-evidence-request-closed">{t_i18n("Case closed by the platform")}</span>
        )}
        {/* What a person's validation rests on, as they gave it (#7345). */}
        {reference && <span className="min-w-0 break-words text-default-secondary">{t_i18n("Reference: {ref}", { ref: reference })}</span>}
        {e.evidence && !reference && evidenceRequestStep(e) !== "closed" && e.kind !== "ticket" && e.kind !== "retest_requested" && e.kind !== "treatment_plan" && e.kind !== "risk" && e.kind !== "threat_package" && e.kind !== "applied_change" && e.kind !== "data_context" && e.kind !== "accepted_reason" && e.kind !== "fixed_version" && e.kind !== "case_check" && !isRetestFinished(e) && (
          <span className="text-default-secondary">{e.kind === "gate" ? t_i18n("Option {option}", { option: e.evidence }) : e.evidence}</span>
        )}
      </>
    );
  };

  const issueRows: IssueRow[] = useMemo(
    () => (kase?.issues ?? []).map((issue, i) => ({ key: isRestrictedIssue(issue) ? `restricted-${i}` : `${issue.source}:${issue.external_id}`, issue })),
    [kase],
  );
  // Members OpenCTI relates to none of the declared versions (CTEM-11, #946; shown by #928), from the viewer's own read.
  const notAffectedOf = (r: IssueRow) => (isRestrictedIssue(r.issue) || r.issue.open || !r.issue.not_affected ? undefined : r.issue.installed_version || undefined);

  if (isNotFoundError(error)) {
    return (
      <NotFoundState
        icon={CaseGlyph}
        title="Case not found"
        description="This case does not exist, or none of its issues is visible to you in OpenCTI or OpenAEV."
        actionLabel="Back to Cases"
        onAction={() => navigate("/ctem/cases")}
        backTo="/ctem/cases"
        backLabel="Back to Cases"
      />
    );
  }
  if (isLoading && !kase) {
    if (!listed) return <PageSkeleton cards={3} />;
    // The header from the list row (#1986), the sections as skeletons until the case is read.
    return (
      <div className="space-y-6" aria-busy="true" data-testid="ctem-case-listed-header">
        <EntityPageHeader
          backTo="/ctem/cases"
          backLabel="Back to Cases"
          badges={
            <>
              <CaseStateChip state={listed.state} />
              <CaseUrgencyChip severity={listed.severity} priority={listed.priority} />
              <CaseOwner name={personName(listed.owner_user_id)} team={teamName(listed.owner_group_id)} />
              <CaseLoopLine c={listed} now={now} />
            </>
          }
          title={listed.title}
          wrapTitle
          actionsBesideTitle
          hint={t_i18n("Open issues grouped by the fix that closes them. You see the cases holding at least one issue you can see in OpenCTI or OpenAEV.")}
          hintLabel={t_i18n("About cases")}
        />
        <ListSkeleton label={t_i18n("Loading…")} variant="card" rows={3} />
      </div>
    );
  }
  if (!kase) {
    return (
      <Card>
        <CardContent className="flex items-center justify-between gap-4 p-6">
          <span>{t_i18n("This case could not be read.")}</span>
          {isError && <Button variant="outline" onClick={() => void refetch()}>{t_i18n("Retry")}</Button>}
        </CardContent>
      </Card>
    );
  }

  const open = (kind: DialogKind) => {
    setReason("");
    setEvidence("");
    setExpiry(acceptanceMaxDay());
    setFormError(null);
    setSplitTitle("");
    setDialog(kind);
  };

  // Split (dev-docs/ctem-cases.md section 5): the open issues picked move to a new
  // manual case that pins them; recompute keeps them there.
  const splitOut = () =>
    split.mutate(
      { title: splitTitle.trim(), issue_ids: picked },
      {
        onSuccess: (created) => {
          setDialog(null);
          setPicked([]);
          toast({ title: t_i18n("Issues split into a new case"), variant: "success" });
          navigate(`/ctem/cases/${created.id}`);
        },
        onError: (err) => setFormError(err.message),
      },
    );

  const submit = (body: CtemCaseUpdate) =>
    update.mutate(body, {
      onSuccess: (updated) => {
        setDialog(null);
        // An acceptance says the end date stored and where the risk is found again (#6744).
        const until = body.state === "accepted_risk" ? updated.accepted_until : null;
        toast({
          title: t_i18n("Case updated"),
          description: until ? t_i18n("The risk is accepted until {date}.", { date: formatEndDay(intl, until) }) : undefined,
          action: until ? { label: t_i18n("Open the accepted risk"), onClick: () => openAcceptedRisk(kase.id) } : undefined,
          variant: "success",
        });
      },
      // The API answers 422 with the rule in plain words (owner, reason, evidence, expiry).
      onError: (err) => setFormError(err.message),
    });

  const ownerName = personName(kase.owner_user_id);
  // The Re-test column exists only when a member carries the OpenAEV lifecycle,
  // so an older case looks the same as before (UX round 1 on #962, B1).
  const showRetest = hasRetestData(kase.issues ?? []);
  // The table takes the two-line height only when a row draws a second line (Sam, 28 Nov 2026:
  // CVE rows with no caption sat at 56 px next to the 40 px rows of Affected assets). A signal's
  // path caption, a Fixed version caption, a Not affected caption or a re-test date is a second line.
  const issueRowLines = rowLinesOf(
    issueRows,
    (r) =>
      !isRestrictedIssue(r.issue) &&
      (isSignalIssue(r.issue)
        ? signalCaption(r.issue, t_i18n) !== null
        : issueVersionCaption(r.issue, t_i18n) !== null || notAffectedOf(r) !== undefined || (showRetest && Boolean(r.issue.last_tested_at))),
  );

  const columns: DataTableColumn<IssueRow>[] = [
    {
      key: "issue",
      header: "Issue",
      cell: (r) =>
        isRestrictedIssue(r.issue) ? (
          <RestrictedCell />
        ) : isSignalIssue(r.issue) ? (
          // A signal reads its name, its lens and source as chips and its trigger path as the
          // caption, as the "Opened by" card does (#1936): never its id.
          <span className="flex min-w-0 max-w-[26rem] flex-col" data-testid="ctem-case-issue-signal">
            <span className="flex min-w-0 items-center gap-1.5">
              <TruncatedText text={issueLabel(r.issue, t_i18n)} className="font-medium" />
              {r.issue.lens && <ToneBadge tone="neutral" className="shrink-0">{t_i18n(signalLensLabel(r.issue.lens))}</ToneBadge>}
              {r.issue.source_provider && (
                <ToneBadge tone="neutral" className="shrink-0" data-testid="ctem-case-issue-signal-source">
                  {signalSourcePhrase(r.issue.source_provider, t_i18n)}
                </ToneBadge>
              )}
              {/* A signal from OpenCTI, OpenAEV or OpenCRQ opens its object in the module (#1357),
                  the small icon a product issue row carries; nothing when there is no target. */}
              {(() => {
                const pivot = signalPivot(r.issue, moduleUrls);
                return pivot ? (
                  <ModulePivotLink module={pivot.module} baseUrl={null} id={null} href={pivot.href} iconOnly testId="ctem-case-issue-pivot" />
                ) : null;
              })()}
            </span>
            {/* The path caption takes its cell's own 26rem width, not the 9rem cap of the Fixed
                version caption (UX round 1 B3 on #1945). */}
            {signalCaption(r.issue, t_i18n) && (
              <TruncatedText text={signalCaption(r.issue, t_i18n) ?? ""} className="content-compact text-default-secondary" />
            )}
          </span>
        ) : (
          // The issue, then "Open in <Module>" on the entity it came from (#1357): an OpenCTI
          // vulnerability by its id, an OpenAEV finding by its id; a signal row pivots above.
          <span className="flex min-w-0 max-w-[26rem] items-center gap-1.5">
            <span className="truncate font-medium" title={issueLabel(r.issue, t_i18n)}>
              {issueLabel(r.issue, t_i18n)}
            </span>
            <ModulePivotLink
              module={pivotModuleOf(r.issue.source)}
              baseUrl={moduleUrls[pivotModuleOf(r.issue.source) ?? "opencti"]}
              id={r.issue.external_id}
              kind={pivotModuleOf(r.issue.source) === "openaev" ? "finding" : "entity"}
              iconOnly
              testId="ctem-case-issue-pivot"
            />
          </span>
        ),
      sortValue: (r) => (isRestrictedIssue(r.issue) ? "~" : issueLabel(r.issue, t_i18n)),
      csv: (r) => (isRestrictedIssue(r.issue) ? t_i18n("Restricted") : issueLabel(r.issue, t_i18n)),
    },
    {
      // The kind of a signal member in the CSV (#1936): its trigger path, empty for a product issue.
      key: "trigger_path",
      header: "Signal type",
      cell: () => null,
      csv: (r) => (isRestrictedIssue(r.issue) || !isSignalIssue(r.issue) ? "" : (signalPathLabel(r.issue, t_i18n) ?? "")),
      exportOnly: true,
    },
    {
      key: "source",
      header: "Source",
      // The module's emblem and name (#1357); a signal keeps its name alone.
      cell: (r) =>
        isRestrictedIssue(r.issue) ? null : (
          <SourceBadge source={r.issue.source === "signal" ? "signal" : (pivotModuleOf(r.issue.source) ?? "opencti")} label={t_i18n("Signal")} testId="ctem-case-issue-source" />
        ),
      sortValue: (r) => (isRestrictedIssue(r.issue) ? "~" : r.issue.source),
      csv: (r) => (isRestrictedIssue(r.issue) ? "" : r.issue.source),
    },
    {
      key: "cvss",
      header: "CVSS",
      align: "right",
      // The score with the version it was read in when the row names it (#4442), kept on one line.
      cell: (r) => (isRestrictedIssue(r.issue) || r.issue.cvss == null ? null : (
        <span className="whitespace-nowrap">{cvssCellText(r.issue.cvss, r.issue.cvss_version, intl.locale, t_i18n)}</span>
      )),
      sortValue: (r) => (isRestrictedIssue(r.issue) ? -1 : (r.issue.cvss ?? -1)),
      csv: (r) => (isRestrictedIssue(r.issue) ? "" : (r.issue.cvss ?? "")),
      firstSort: "desc",
    },
    {
      key: "epss",
      header: "EPSS",
      align: "right",
      cell: (r) => (isRestrictedIssue(r.issue) || r.issue.epss == null ? null : exactCount(intl.locale, r.issue.epss)),
      sortValue: (r) => (isRestrictedIssue(r.issue) ? -1 : (r.issue.epss ?? -1)),
      csv: (r) => (isRestrictedIssue(r.issue) ? "" : (r.issue.epss ?? "")),
      firstSort: "desc",
    },
    {
      key: "kev",
      header: "KEV",
      // A signal has no KEV: its cell stays empty, never "No" (#1936).
      cell: (r) => (isRestrictedIssue(r.issue) || memberKev(r.issue) === null ? null : memberKev(r.issue) ? t_i18n("Yes") : t_i18n("No")),
      sortValue: (r) => (isRestrictedIssue(r.issue) || memberKev(r.issue) === null ? -1 : memberKev(r.issue) ? 1 : 0),
      csv: (r) => (isRestrictedIssue(r.issue) || memberKev(r.issue) === null ? "" : memberKev(r.issue) ? "yes" : "no"),
      hideBelow: "3xl",
      hideable: true,
    },
    {
      key: "assets",
      header: "Assets",
      align: "right",
      // A signal counts its assets only when it names one (#1936), never "0".
      cell: (r) => {
        if (isRestrictedIssue(r.issue)) return null;
        const count = memberAssetCount(r.issue);
        return count === null ? null : formatCount(intl.locale, count);
      },
      sortValue: (r) => (isRestrictedIssue(r.issue) ? -1 : (memberAssetCount(r.issue) ?? -1)),
      csv: (r) => (isRestrictedIssue(r.issue) ? "" : (r.issue.assets ?? []).join("; ")),
      hideBelow: "4xl",
      hideable: true,
    },
    ...(showRetest
      ? [
          {
            key: "retest",
            header: "Re-test",
            cell: (r: IssueRow) =>
              isRestrictedIssue(r.issue) ? null : (
                <span className="flex flex-col items-start gap-0.5">
                  <RetestChip issue={r.issue} />
                  {r.issue.last_tested_at && (
                    <span className="content-caption text-default-secondary">
                      <DateTimeCell value={r.issue.last_tested_at} testId="ctem-case-issue-last-tested" />
                    </span>
                  )}
                </span>
              ),
            sortValue: (r: IssueRow) => (isRestrictedIssue(r.issue) ? 99 : retestRank(r.issue)),
            csv: (r: IssueRow) => (isRestrictedIssue(r.issue) ? "" : (r.issue.retest_status ?? (r.issue.retest_pending ? "queued" : ""))),
            hideable: true,
          } satisfies DataTableColumn<IssueRow>,
        ]
      : []),
    {
      key: "version",
      header: "Fixed version",
      cell: (r) => (isRestrictedIssue(r.issue) ? null : <IssueVersion issue={r.issue} />),
      sortValue: (r) => (isRestrictedIssue(r.issue) ? "~" : (r.issue.fixed_version ?? "~")),
      csv: (r) => (isRestrictedIssue(r.issue) ? "" : (r.issue.fixed_version ?? "")),
      hideBelow: "xl",
      hideable: true,
    },
    {
      key: "state",
      header: "State",
      cell: (r) => {
        if (isRestrictedIssue(r.issue)) return null;
        if (r.issue.open) return t_i18n("Open (status)");
        const version = notAffectedOf(r);
        return version ? (
          <span className="flex min-w-0 flex-col" data-testid="ctem-case-not-affected">
            <span>{t_i18n("Not affected")}</span>
            <IssueCaption text={t_i18n("OpenCTI relates no vulnerability to version {version}", { version })} />
          </span>
        ) : (
          t_i18n("Closed")
        );
      },
      sortValue: (r) => (isRestrictedIssue(r.issue) ? 3 : r.issue.open ? 0 : notAffectedOf(r) ? 2 : 1),
      csv: (r) => (isRestrictedIssue(r.issue) ? "" : r.issue.open ? "open" : notAffectedOf(r) ? "not affected" : "closed"),
    },
  ];

  // The header actions (#1751, case-actions.ts): Accept risk and the next state as the filled primary
  // (secondary first), every other case action in the More actions menu, disabled with its reason
  // when the state refuses it. Before remediation a person starts it (with an owner, #1503); in
  // remediation or validation they resolve it.
  // A CTEM viewer reads the case and chats about it, never acts on it (#5130): no Accept risk, no primary, no menu.
  // #6307: the one asset table, when the API serves it (absent before #6307 PR A).
  const assetTable = kase.asset_table;
  const devicesPending = assetTable ? undefined : kase.device_list;
  // An API older than #6307 PR A: neither the table nor its state is served.
  const oldSections = !assetTable && !devicesPending;
  const header = caseHeaderActions(kase.state, ctemRights.decide, caseDelete.allowed, kase.fixed_version_entry?.refusal);
  const primaryKind = (header.buttons[header.buttons.length - 1] ?? primaryCaseAction(kase.state)) as "start" | "resolve" | "reopen";
  const primary = { label: t_i18n(caseActionDef(primaryKind).label), kind: primaryKind };
  const runAction = (action: CaseActionId) => {
    if (action === "merge") setMergeAsked(true);
    if (action === "assign" || action === "due" || action === "merge") caseActions.open(action);
    else if (action === "start" || action === "resolve" || action === "reopen" || action === "accept") open(action);
    else byHand.open(action);
  };
  const moreActions: OverflowMenuItem[] = header.menu.map(({ id: action, availability }) => {
    const def = caseActionDef(action);
    return {
      id: `ctem-case-${action}`,
      label: t_i18n(def.singleLabel ?? def.label),
      onSelect: () => runAction(action),
      disabled: !availability.enabled,
      disabledReason: availability.reason ? t_i18n(availability.reason) : undefined,
      separatorBefore: action === "note" || action === "merge",
    };
  });
  // #6307: with the asset table, or while it is read (#6303), the Issues table is not on the page, so Split is in More
  // actions; its dialog picks the open issues to move. Offered only to a person who decides and only when an open issue
  // the caller sees remains.
  const splittable = issueRows.filter((r) => !isRestrictedIssue(r.issue) && r.issue.open);
  if (!oldSections && ctemRights.decide && splittable.length > 0)
    moreActions.push({
      id: "ctem-case-split",
      label: t_i18n("Split into a new case"),
      onSelect: () => open("split"),
      separatorBefore: true,
    });
  if (header.canDelete)
    moreActions.push({
      id: "ctem-case-delete",
      label: t_i18n("Delete"),
      onSelect: caseDelete.ask,
      destructive: true,
      separatorBefore: true,
    });

  const dialogTitle: Record<Exclude<DialogKind, null>, string> = {
    start: t_i18n("Start this case"),
    resolve: t_i18n("Resolve this case"),
    accept: t_i18n("Accept risk"),
    reopen: t_i18n("Reopen this case"),
    reason: t_i18n("Edit the accepted reason"),
    split: t_i18n("{count, plural, one {Split # issue into a new case} other {Split # issues into a new case}}", { count: picked.length }),
  };

  const confirm = () => {
    if (dialog === "split") splitOut();
    // The case's owner is kept (a team or a person, #5271); the caller owns an unowned one.
    else if (dialog === "start") submit({ state: "remediating", owner_user_id: kase.owner_user_id || kase.owner_group_id ? undefined : me?.id });
    else if (dialog === "resolve") submit({ state: "resolved", evidence: evidence.trim() });
    else if (dialog === "reopen") submit({ state: "new", reason: reason.trim() });
    // #6126: the accepted reason alone, audited on the history; state and expiry unchanged, no new decision.
    else if (dialog === "reason") submit({ reason: reason.trim() });
    else if (dialog === "accept")
      submit({
        state: "accepted_risk",
        // The case's owner is kept (a team or a person, #5271); the caller owns an unowned one.
        owner_user_id: kase.owner_user_id || kase.owner_group_id ? undefined : me?.id,
        reason: reason.trim(),
        accepted_until: endOfDayIso(expiry),
      });
  };

  // The platform group owning the case as a team (#2577), alone (#5271): the header names it, the basis is worded for it.
  const ownerTeam = owningTeam(kase.owner_basis, kase.owner_group_id, teamName(kase.owner_group_id));
  // Decided once per case from its whole data (UX r1 B1 on #2758); it also lifts the Affected assets cap (UX r2 B4).
  const pairable = pairVersionsAndAssets(kase);

  return (
    // Every "Open the decision" of the page opens over the case, never on the Work items screen (#3021).
    <CaseDecisionDialogProvider caseId={kase.id}>
    <div className="space-y-6">
      {/* The app's standard entity header (#1367, Sam 23 Nov 2026: no band with a surface and a border): the
          back link, the title, state, priority and owner on its meta row, the actions on the title line. */}
      <EntityPageHeader
        backTo={back?.backTo ?? "/ctem/cases"}
        backLabel={back?.backLabel ?? "Back to Cases"}
        badges={
          <>
            <CaseStateChip state={kase.state} />
            <CaseUrgencyChip severity={kase.severity} priority={kase.priority} />
            <CaseVersionChip facts={kase} />
            <span className="flex min-w-0 items-center gap-1">
              <CaseOwner name={ownerName} team={ownerTeam?.name} />
              <CaseOwnerWhy basis={kase.owner_basis} contributors={kase.owner_contributors} personName={personName} teamName={teamName} team={ownerTeam} route={kase.owner_route} />
              {/* #5151: the owner cannot answer the case decisions; they go down the Response tab's fallback chain. */}
              {kase.owner_cannot_decide && (
                <Badge variant="warning" className="shrink-0" data-testid="ctem-case.owner-cannot-decide">
                  {t_i18n("Owner can't decide")}
                </Badge>
              )}
            </span>
            <CaseOwnedBy owner={kase.owner_fleet} fleets={fleets.data} caseId={kase.id} />
            <CaseLoopLine c={kase} now={now} />
            {/* The list's own reading (#7226); the status chip already says a case waiting for decision, the loop card a queued one. */}
            {kase.state !== "waiting_decision" && kase.waits_on?.kind !== "queued" && kase.waits_on?.kind !== "spent" && (
              <CaseWaitsOnLine c={kase} ownerName={personName} />
            )}
            <CaseEvidenceReadLine c={kase} />
            <CaseNextCheckLine c={kase} wrap="clamped" />
            {/* #7377: a person asks for a check of this case now; what it read is on its own line. */}
            <CaseCheckNowButton c={kase} canAct={ctemRights.decide} />
            <CaseTicketChip tickets={kase.tickets} ticketing={kase.ticketing} showNotConnected />
            <CaseCheckResult c={kase} />
          </>
        }
        title={kase.title}
        wrapTitle
        // The facts run under the buttons at full width, so a check result keeps to two rows (#7377).
        actionsBesideTitle
        hint={t_i18n("Open issues grouped by the fix that closes them. You see the cases holding at least one issue you can see in OpenCTI or OpenAEV.")}
        hintLabel={t_i18n("About cases")}
        actions={
          <>
            {/* Chat about the case with the fleet that runs it, whatever its state (#4629), first message sent (#4773). */}
            <CaseChatButton caseId={kase.id} caseTitle={kase.title} owner={kase.owner_fleet} />
            {/* #5149: a person opens the case's ticket at any open stage, no Mobilize decision needed. */}
            <CaseTicketOpenButton tickets={kase.tickets} ticketing={kase.ticketing} caseId={kase.id} caseOpen={isOpenCaseState(kase.state)} canAct={ctemRights.decide} />
            {header.buttons.includes("accept") && (
              <Button variant="outline" onClick={() => open("accept")}>
                {t_i18n("Accept risk")}
              </Button>
            )}
            {header.buttons.length > 0 && (
              <Button onClick={() => open(primary.kind)} data-testid="ctem-case-primary-action">
                {primary.label}
              </Button>
            )}
            {/* Every other case action, the same set as the Cases bulk bar (#1751), at every width. */}
            {moreActions.length > 0 && (
              <span className="contents" data-testid="ctem-case-more-actions">
                <EntityHeaderMoreActions items={[]} menuOnly={moreActions} />
              </span>
            )}
          </>
        }
      />

      {caseActions.dialogs}
      {byHand.dialog}
      {caseDelete.dialog}

      {/* #3174: a ticket gone from its system is relinked or recreated here, in the body, never in the header row. */}
      <CaseTicketRelinkNotice tickets={kase.tickets} caseId={kase.id} caseOpen={isOpenCaseState(kase.state)} />

      {/* The why of the case by its type, its facts with a value only, then its dates on one line (#5128). */}
      <CaseAttentionNow c={kase} now={now} onChanged={() => void refetch()} />

      {kase.state === "accepted_risk" && (
        <CaseAcceptedRiskCard
          kase={kase}
          // #6126: the owner or a writer corrects the reason in their own words, without a reopen.
          onEditReason={
            ctemRights.decide
              ? () => {
                  open("reason");
                  setReason(kase.accepted_reason ?? "");
                }
              : undefined
          }
        />
      )}

      {/* #6307: one asset table replaces Issues, Findings, Affected assets and Named in evidence when the API serves it;
          the old sections stay only for an API older than #6307 PR A. Running versions stays on an upgrade case. */}
      {assetTable && kase.remediation_kind === "upgrade" && (
        <CaseRunningVersions productLabel={kase.product_label} fixedVersion={kase.fixed_version} versions={kase.running_versions} />
      )}
      {assetTable && (
        <CaseAssetsCard
          table={assetTable}
          titleGap={isOpenCaseState(kase.state) ? kase.title_version_gap : null}
          deviceList={kase.device_list}
          onRecordFix={header.menu.some((m) => m.id === "fix" && m.availability.enabled) ? () => byHand.open("fix") : undefined}
          fixMissing={(kase.remediation_kind === "patch" || kase.remediation_kind === "upgrade") && !kase.fixed_version && kase.fixed_version_entry?.refusal === null}
          fixEntry={<CaseFixedVersionEntry entry={kase.fixed_version_entry} personName={personName} />}
        />
      )}
      {/* #6303: the device list of a first open is still being read; the page reads the case again and fills it. */}
      {devicesPending && <CaseAssetsPendingCard list={devicesPending} />}

      {/* Running versions next to Affected assets on a wide page, stacked below it or when one card stands alone (#2750);
          no row when neither card renders, so the page keeps no empty spacing slot. */}
      {oldSections && versionsOrAssetsRender(kase) && (
        <CaseVersionsAssetsRow pairable={pairable}>
          {/* The running versions come from the asset inventory, never typed by hand in the software inventory (#1252). */}
          {kase.remediation_kind === "upgrade" && (
            <CaseRunningVersions productLabel={kase.product_label} fixedVersion={kase.fixed_version} versions={kase.running_versions} />
          )}

          {/* The assets the visible issues name, each with the version it runs from the inventory (#1176 slice 3b). */}
          <CaseAffectedAssets
            data={kase.affected_assets}
            paired={pairable}
            analystSources={kase.exposure_read?.recorded === true ? (kase.exposure_read.sources ?? []).map((s) => s.name) : []}
          />
        </CaseVersionsAssetsRow>
      )}

      {/* The hosts a signal's evidence named that the inventory lacks, apart from Affected assets (#2890). */}
      {oldSections && (
        <CaseAssetsNotInInventory names={kase.assets_not_in_inventory} issues={kase.issues} more={kase.more_assets_not_in_inventory} />
      )}

      {/* The exposure findings whose signal joined this case, each opening its own page (#5596). */}
      {oldSections && <CaseFindings caseId={kase.id} />}

      {kase.details_unavailable.length > 0 && (
        <p className="content-compact text-default-secondary">
          {t_i18n("{products} did not answer: details of its issues are unavailable.", { products: kase.details_unavailable.join(", ") })}
        </p>
      )}

      {/* #7338: a module no longer connected is no outage: its issues stay as they were, never closed. */}
      {(kase.sources_disconnected ?? []).length > 0 && (
        <p className="content-compact text-default-secondary" data-testid="ctem-case-sources-disconnected">
          {t_i18n("{count, plural, one {{products} is no longer connected: the issues it reported stay as they were, without details.} other {{products} are no longer connected: the issues they reported stay as they were, without details.}}", {
            count: (kase.sources_disconnected ?? []).length,
            products: formatList((kase.sources_disconnected ?? []).map((p) => CTEM_PRODUCT_INFO[p]?.name ?? p), intl.locale),
          })}
        </p>
      )}

      <CaseLoopProvider value={loopState}>
        {/* Origin of the case first, then who works it now (#2956). */}
        <CaseOpenedBy caseId={kase.id} history={kase.history} provenance={kase.provenance} />

        {kase.state !== "resolved" && kase.state !== "accepted_risk" && (
          <CaseWorkCard
            work={work}
            wait={loopWait}
            loopFleetId={loopFleet?.id ?? null}
            onStart={primaryKind === "start" ? () => open("start") : undefined}
            writers={kase.workers}
          />
        )}

        <CaseExploitation entries={kase.exploitation} />

        <CaseAttackPath reading={kase.attack_path} />

        <CaseAnalystReview caseId={kase.id} pkg={kase.threat_package} history={kase.history} gates={kase.gates} personName={personName} />

        <CaseValidation
          caseId={kase.id}
          validations={kase.validations}
          history={kase.history}
          gates={kase.gates}
          personName={personName}
          scenario={kase.scenario}
          caseState={kase.state}
          nextCheck={kase.next_check}
          stalledSince={kase.stalled_since}
          contradiction={kase.validation_contradiction}
          remediationKind={kase.remediation_kind}
        />

        {/* One Risk card: the treatment plan and the loss figures, each filled as its phase produces it (#5346). */}
        <CaseRisk risk={kase.risk} plan={kase.treatment_plan} />

        {/* The crypto components the inventories stored on the case's assets (#3976): post-quantum cases only. */}
        <CaseCryptoComponents crypto={kase.crypto} />

        {/* The data behind the case's asset groups, confirmed before OpenCRQ prices it (#3879): post-quantum cases only. */}
        <CaseDataContext caseId={kase.id} remediationKind={kase.remediation_kind} dataContext={kase.data_context} />

        {/* One Remediation flow: Fix chosen, Ticket, Production change, Re-test; the rules once, by lifecycle (#5346). */}
        <CaseMobilization
          caseId={kase.id}
          history={kase.history}
          tickets={kase.tickets}
          ticketing={kase.ticketing}
          gates={kase.gates}
          rules={kase.detection_rules}
          personName={personName}
          decisions={kase.case_decisions}
        />

        {/* The decisions no other section owns, scoping's and the end-of-loop closes, in one card (#2798, #5128). */}
        <CaseDecisions state={kase.state} gates={kase.gates} otherDecisions={kase.other_decisions} history={kase.history} personName={personName} />
      </CaseLoopProvider>

      {oldSections && (
      <Card>
        <CardHeader>
          <CardTitle>
            <CaseCardTitleText icon={CASE_SECTION_ICON.issues}>{t_i18n("Issues")}</CaseCardTitleText>
          </CardTitle>
        </CardHeader>
        <CardContent>
          <DataTable
            framed={false}
            rows={issueRows}
            columns={columns}
            // One row height for the table (UX round 1 B1 on #1945): two lines when any row holds
            // a caption (a signal's path, a fixed version source, a re-test date), else one.
            rowLines={issueRowLines}
            rowKey={(r) => r.key}
            selection={{
              selected: picked,
              onChange: setPicked,
              // Only an open issue the caller sees can leave the case (#11613).
              disabledReason: (key) => {
                const row = issueRows.find((r) => r.key === key);
                if (!row || isRestrictedIssue(row.issue)) return t_i18n("Restricted");
                return row.issue.open ? undefined : t_i18n("A closed issue stays with its case");
              },
              actions: (
                <Button size="sm" variant="ghost" className={TOOLBAR_CONTROL_HEIGHT} onClick={() => open("split")} data-testid="ctem-case-split">
                  {t_i18n("Split into a new case")}
                </Button>
              ),
            }}
            defaultSort={{ key: "cvss", direction: "desc" }}
            defaultPageSize={10}
            searchFields={(r) => (isRestrictedIssue(r.issue) ? [] : [r.issue.cve, issueLabel(r.issue, t_i18n)])}
            searchPlaceholder={t_i18n("Search CVE")}
            filtersInPill
            filters={[
              {
                key: "source",
                label: "Source",
                values: (r) => [isRestrictedIssue(r.issue) ? "restricted" : r.issue.source],
                options: [
                  { value: "opencti", label: "OpenCTI" },
                  { value: "openaev", label: "OpenAEV" },
                  { value: "restricted", label: t_i18n("Restricted") },
                ],
              },
            ]}
            exportName="ctem-case-issues"
            urlKey="i_"
            emptyLabel={t_i18n("No issue in this case")}
            rowTestId="ctem-case-issue-row"
          />
        </CardContent>
      </Card>
      )}

      <Card>
        <CardHeader>
          <CardTitle>
            <CaseCardTitleText icon={CASE_SECTION_ICON.history}>{t_i18n("History")}</CaseCardTitleText>
          </CardTitle>
        </CardHeader>
        <CardContent>
          <CaseAuditTrail
            rows={activity}
            phases={kase.phases}
            currentPhase={kase.current_phase}
            personName={personName}
            actorName={actorNameOf}
            actionText={actionTextOf}
            actionLines={actionLinesOf}
            changeText={changeTextOf}
            renderRun={renderRun}
            renderEvent={renderEvent}
            gates={kase.gates}
            history={kase.history}
            backTo={`/ctem/cases/${kase.id}`}
          />
        </CardContent>
      </Card>

      <Dialog open={dialog !== null} onOpenChange={(o) => !o && setDialog(null)}>
        <DialogContent size="md">
          <DialogHeader>
            <DialogTitle>{dialog ? dialogTitle[dialog] : ""}</DialogTitle>
            <DialogDescription>{kase.title}</DialogDescription>
          </DialogHeader>
          <DialogBody className="space-y-4">
            {dialog === "start" && <p className="content-base">{t_i18n("You become the owner if the case has none.")}</p>}
            {dialog === "split" && !oldSections && (
              <SettingsField id="case-split-issues" label={t_i18n("Issues to move")} required>
                <MultiSelect
                  id="case-split-issues"
                  options={splittable.map((r) => ({ value: r.key, label: isRestrictedIssue(r.issue) ? r.key : issueLabel(r.issue, t_i18n) }))}
                  selected={picked}
                  onChange={setPicked}
                  placeholder={t_i18n("Pick the open issues to move")}
                  searchPlaceholder={t_i18n("Search")}
                  emptyOptionsLabel={t_i18n("No open issue")}
                  noMatchLabel={t_i18n("No match")}
                />
              </SettingsField>
            )}
            {dialog === "split" && (
              <SettingsField
                id="case-split-title"
                label={t_i18n("Name of the new case")}
                helper={t_i18n("The new case starts in New and keeps these issues through every recompute.")}
                required
              >
                <Input
                  id="case-split-title"
                  aria-labelledby={settingsFieldLabelId("case-split-title")}
                  aria-describedby={settingsFieldHintId("case-split-title")}
                  maxLength={300}
                  value={splitTitle}
                  onChange={(e) => setSplitTitle(e.target.value)}
                />
              </SettingsField>
            )}
            {dialog === "resolve" && (
              <SettingsField id="case-evidence" label={t_i18n("Evidence")} helper={t_i18n("A ticket, a change or a validation run.")} required>
                <Textarea
                  id="case-evidence"
                  aria-labelledby={settingsFieldLabelId("case-evidence")}
                  aria-describedby={settingsFieldHintId("case-evidence")}
                  rows={3}
                  maxLength={1000}
                  value={evidence}
                  onChange={(e) => setEvidence(e.target.value)}
                />
              </SettingsField>
            )}
            {(dialog === "accept" || dialog === "reopen" || dialog === "reason") && (
              <SettingsField
                id="case-reason"
                label={t_i18n("Reason")}
                helper={dialog === "reason" ? t_i18n("The case stays accepted until the same date. The history keeps the previous reason.") : undefined}
                required
              >
                <Textarea
                  id="case-reason"
                  aria-labelledby={settingsFieldLabelId("case-reason")}
                  rows={3}
                  maxLength={REASON_MAX}
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                />
              </SettingsField>
            )}
            {dialog === "accept" && (
              <SettingsField id="case-expiry" label={t_i18n("Expires on")} helper={t_i18n("The case returns to New on that day.")} required>
                <DateFilterInput
                  id="case-expiry"
                  aria-labelledby={settingsFieldLabelId("case-expiry")}
                  aria-describedby={settingsFieldHintId("case-expiry")}
                  min={inDays(1)}
                  max={acceptanceMaxDay()}
                  value={expiry}
                  onChange={setExpiry}
                />
              </SettingsField>
            )}
            {formError && <p className="content-compact text-feedback-error-primary" role="alert">{formError}</p>}
          </DialogBody>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDialog(null)}>
              {t_i18n("Cancel")}
            </Button>
            <Button
              onClick={confirm}
              disabled={
                update.isPending ||
                split.isPending ||
                (dialog === "split" && (!splitTitle.trim() || picked.length === 0)) ||
                (dialog === "resolve" && !evidence.trim()) ||
                ((dialog === "accept" || dialog === "reopen" || dialog === "reason") && !reason.trim()) ||
                (dialog === "reason" && reason.trim() === (kase.accepted_reason ?? "").trim()) ||
                (dialog === "accept" && !expiry)
              }
            >
              {dialog === "reason" ? t_i18n("Save") : dialog ? dialogTitle[dialog] : ""}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
    </CaseDecisionDialogProvider>
  );
}
