// SPDX-License-Identifier: Apache-2.0

/**
 * CTEM Cases (dev-docs/ctem-cases.md): open exposures grouped by the fix they
 * share. Every read renders the case for the caller from their own source
 * read (#11613): a case they see nothing of is absent (404 on its page), a
 * member issue they cannot see is a bare `{ restricted: true }` row.
 */
import { keepPreviousData, useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { api, notFoundIsOrdinary } from "@/lib/api";
import { REFETCH_INTERVAL_SLOW, type CtemStageKey } from "@/lib/constants";
import { isNetworkError, retryQuery } from "@/lib/query-outage-policy";
import { saveBlobAs } from "@/lib/utils";
import type { AssetCrypto } from "./useInventoryApi";

/**
 * The statuses of a case in lifecycle order (backend models/ctem_case.CASE_STATES, #1503): the
 * loop moves a case through the open ones itself; a person accepts risk.
 */
export const CTEM_CASE_STATES = [
  "new",
  "analyzing",
  "waiting_decision",
  "remediating",
  "validating",
  "mitigated_watching",
  "resolved",
  "accepted_risk",
] as const;
export type CtemCaseState = (typeof CTEM_CASE_STATES)[number];
/** How a case came to be (`case_delete.origin`, #1723): a signal, a split, or a source read before signals. */
export type CtemCaseOpenedBy = "signal" | "split" | "legacy";
/** The statuses a case is still worked in (an SLA runs, a new signal joins it): backend OPEN_STATES. */
export const CTEM_OPEN_CASE_STATES = ["new", "analyzing", "waiting_decision", "remediating", "validating"] as const;

/** True for a status the case is still worked in. */
export function isOpenCaseState(state: string | null | undefined): boolean {
  return (CTEM_OPEN_CASE_STATES as readonly string[]).includes(state ?? "");
}
/** The statuses a case is closed in (backend CLOSED_STATES): its members still open at source are not worked (#2675). */
const CTEM_CLOSED_CASE_STATES: readonly string[] = ["mitigated_watching", "resolved", "accepted_risk"];

/** True for a closed status; an unknown or legacy status is not closed. */
export function isClosedCaseState(state: string | null | undefined): boolean {
  return CTEM_CLOSED_CASE_STATES.includes(state ?? "");
}

/** How a resolved case was closed, by resolution kind: the line the case page shows under its open-at-source count. */
const CTEM_RESOLVED_CLOSE_LINE: Readonly<Record<string, string>> = {
  closed_by_decision: "Case closed by decision",
  fixed: "Case closed as fixed",
  not_exposed: "Case closed as not exposed",
  not_relevant: "Case closed as not relevant",
  dismissed: "Case dismissed by a person",
  mitigated: "Case closed as mitigated",
  accepted_risk: "Case closed, risk accepted",
  closed_at_source: "Case closed at source",
  retired: "Case closed, every member retired",
};

/**
 * The i18n key of the line telling why a closed case is closed, from its true status and resolution kind
 * (UX round 1 on #2678, B1): accepted risk and mitigated-watching say so, a resolved case says its kind,
 * a legacy or unknown kind a generic "Case closed". Null for a case still worked.
 */
export function ctemCaseClosedLine(state: string | null | undefined, resolutionKind: string | null | undefined): string | null {
  if (state === "accepted_risk") return "Case closed, risk accepted";
  if (state === "mitigated_watching") return "Case mitigated, watching";
  if (state === "resolved") return CTEM_RESOLVED_CLOSE_LINE[resolutionKind ?? ""] ?? "Case closed";
  return null;
}
export type CtemCasePriority = "critical" | "high" | "medium" | "low";

/** The severity words an advisory gives (#4362), lowest first. */
export type CtemAdvisorySeverity = "low" | "medium" | "high" | "critical";

/** A case as one list row (`summary` in backend/app/services/ctem/reporting/cases_view.py). */
export interface CtemCaseSummary {
  id: string;
  title: string;
  remediation_kind: string;
  product_label: string | null;
  fixed_version: string | null;
  state: CtemCaseState;
  state_since: string | null;
  owner_user_id: string | null;
  /** The platform group owning the case as a team (#2577, by hand since #5246); `owner_user_id` is then null (#5271: one owner). */
  owner_group_id?: string | null;
  /** The one date every page shows (#6869): the date a person or an agent chose, else the SLA. */
  due_at: string | null;
  /** What `due_at` is: `chosen` by a person or an agent, or the `sla` (the same date as `sla_due_at`). */
  due_source?: "chosen" | "sla" | null;
  accepted_reason: string | null;
  accepted_until: string | null;
  priority: CtemCasePriority;
  priority_basis: string;
  issue_count: number;
  /** Open members of a case being worked; 0 on a closed case (#2675). */
  open_issue_count: number;
  /** On a closed case, the members the source still reports open (#2675); 0 on an open case, absent on an older API. */
  open_at_source_count?: number;
  restricted_count: number;
  /** Open members read without their details: then the detail aggregates are null, unknown for this reader, never 0. */
  members_without_details?: number;
  aggregates_restricted?: boolean;
  aggregates_reason?: string | null;
  /** Open signal members whose CVE facts (KEV, CVSS, EPSS) were not read for this reader (#2225): then the fact aggregates are null, unknown, never 0. */
  members_facts_unread?: number;
  facts_reason?: string | null;
  asset_count: number | null;
  /** What counted them: `issues` when the issues of the case name them. */
  asset_count_source?: string;
  /** The devices an open issue still names (#6596): 0 on a closed case, null when some are not readable. Absent on an older API. */
  open_asset_count?: number | null;
  /** The primary assets a manual or OpenCRQ link proves (#2396). */
  primary_asset_count: number | null;
  /** The primary assets only an inventory rule, a name match or the evidence infers (#2396, #2635). */
  inferred_primary_asset_count?: number | null;
  /** No asset and no primary asset matched: the kinds of scope source that opened the case (#2635), else []. */
  opened_on?: string[];
  kev_count: number | null;
  max_cvss: number | null;
  /** The CVSS version ("3" / "4") and source of the member giving `max_cvss` (#4442); null when unknown. */
  max_cvss_version?: string | null;
  max_cvss_source?: "opencti" | "advisory" | null;
  max_epss: number | null;
  /** The highest advisory severity of the members (#4362), shown when no CVSS is known; null when none or restricted. */
  max_severity?: CtemAdvisorySeverity | null;
  /** Every member is a development dependency (#4362). */
  development_only?: boolean;
  first_seen_at: string | null;
  /** When the case was opened and last changed (#1176). */
  created_at?: string | null;
  updated_at?: string | null;
  /** The signals that opened or joined the case (#1176). */
  signal_count?: number;
  /** How the case came to be, read from its history (#1723): the list's "Opened by" filter. */
  opened_by?: CtemCaseOpenedBy;
  /** The trigger paths of the signals behind the case this reader sees, [] for none (#2556): the Signal type filter. */
  signal_types?: string[];
  /** A demo copy (#3475): listed only under the hidden route `?c_demo=1` (#3549), outside the loop. */
  demo?: boolean;
  /** On the cases of an asset, one no issue names it on (#7472): a check of the case names it, with the result of that check. */
  listed_by_check?: {
    why: string;
    asset: string;
    asset_id: string | null;
    result: "failed" | "unnamed" | "test_failed" | "passed" | "not_exposed" | "mitigated" | "inconclusive" | "pending";
    at: string | null;
  };
  /** Products that did not answer this read: their issues show without details. */
  details_unavailable: string[];
  /** #7338: products no longer connected that reported an issue of the case: their issues stay as they were. */
  sources_disconnected?: string[];
  /** The loop (#857): how the case started, its severity and SLA, its proof. */
  trigger_path?: string;
  severity?: CtemCaseSeverity | null;
  sla_due_at?: string | null;
  sla_breached_at?: string | null;
  /** The newest scoping verdict is unproven: the SLA date is indicative, no countdown (#4312). */
  sla_provisional?: boolean;
  validations?: CtemCaseValidation[];
  resolution_kind?: string | null;
  /** Ticket references (#891); the one with `sync` is the ticket the sync manages (#917). */
  tickets?: CtemCaseTicket[];
  /** The CTEM phase the case is in, from its history (#1490, #1503); null with no event, absent on an older API. */
  phase?: CtemStageKey | null;
  /**
   * The gate the case waits on now: its key, who (a user id, a role or a policy, as the loop wrote it) and since when (#1503).
   * With no gate waited, `decisions` counts the open cards the case waits on (#5740).
   */
  waiting_on?: { gate: string | null; by: string | null; since: string | null; decisions?: number } | null;
  /** When the case sweep found the case waiting on nobody, while nothing moved it since (#1736); null otherwise. */
  stalled_since?: string | null;
  /**
   * The agent read the case waits on when every open evidence request is one (#4849): what is read, the
   * fleet member reading it, the next attempt and how many reads are open. No decision is owed for it.
   */
  evidence_read?: { what: string | null; agent: string | null; next_try_at: string | null; count: number } | null;
  /**
   * The armed loop reminder of an open case (#4309): when the loop looks again and the step it
   * deferred (`action`, capped; null when the reminder names none). `after_sla`: due after the
   * SLA due date. Absent when no reminder is armed.
   */
  next_check?: { kind: "time"; due_at: string; action: string | null; after_sla: boolean } | null;
  /**
   * What the open case waits on, the server's one reading (#7226, `ctem_case_waits`); null on a closed case. The
   * list, the Kanban, the filter and the case page draw it and derive nothing.
   */
  waits_on?: CtemCaseWaitsOn | null;
  /** Its place in the catch-up backlog, on an open case still waiting for the loop's ask (#2345, #2811); absent otherwise. */
  catch_up?: CtemCaseCatchUp | null;
  /** True when the loop asked its owner the most times it asks, with no run and no open case item (#2811): an orphan. */
  catch_up_spent?: boolean;
  /** A running version not read, or that OpenCTI cannot place (#2004, #6705); priority and SLA unchanged. */
  version_unverified?: boolean;
  /** The agents' sentence, in English: a screen reads the code and `version_missing`, never this. */
  version_unverified_reason?: string | null;
  version_unverified_code?: "not_reported" | "not_known" | null;
  version_missing?: CtemCaseVersionMissing | null;
  /** The version reads that did not answer for this row (#6247). */
  version_inventory_unread?: "failed" | "pending";
  /** The version the title names after the case's product when no recorded fix is that version (#6694); `fixes` is empty when none is recorded. */
  title_version_gap?: CtemCaseTitleVersionGap | null;
}

/** What an open case waits on (#7226), first match in this order. */
export interface CtemCaseWaitsOn {
  kind: "decision" | "read" | "loop" | "check" | "ticket" | "stalled" | "queued" | "spent" | "none" | "unknown";
  /** The "Waits on" filter's value; null when it could not be read. */
  facet: "person" | "agent" | "time" | "ticket" | "nobody" | null;
  /** Since when it waits, or the date ahead; on a ticket, the end of its follow-up window, never a scheduled check. */
  at: string | null;
  /** `decision`: the person's id, else null, and the gate waited, null for a decision card. */
  by?: string | null;
  gate?: string | null;
  /** `ticket`: its key. */
  ticket?: string;
}

/** Which running version a case misses (#6705), from the issues this viewer sees. */
export interface CtemCaseVersionMissing {
  /** The first devices with no version read; `device_count` counts them all. */
  devices: string[];
  device_count: number;
  /** An issue names no device, and no open request says which machine. */
  no_device: boolean;
  /** The versions OpenCTI does not know, when the code is `not_known`. */
  versions: string[];
  /** The open evidence request asking for the version, in the agent's words. */
  request: string | null;
  restricted_issues: number;
}

export interface CtemCaseTitleVersionGap {
  product: string;
  named: string;
  fixes: string[];
}

/** A case's place in the catch-up backlog (`case_routing.catch_up_places`, #2345). */
export interface CtemCaseCatchUp {
  /** 1: asked by the next pass. */
  position: number;
  /** Cases waiting in all. */
  backlog: number;
  /** Most cases one pass asks. */
  batch_size: number;
  /** Full passes before the one that asks it (0: the next pass). */
  passes_ahead: number;
  /** The scheduled pass cadence. */
  sweep_seconds: number;
  /** Asks already made with no run (0: never asked). */
  asked_before: number;
}

/** Where a synced ticket stands against its case (backend ticket_record.TICKET_SYNC_STATES, #917). */
export type CtemTicketSyncState = "linked" | "in_sync" | "out_of_date" | "error";

/** A ticket reference on a case (`case.tickets`, backend ticket_record.record_ticket). */
export interface CtemCaseTicket {
  integration: string;
  key: string;
  url: string | null;
  status: "open" | "in_progress" | "done" | "cancelled";
  at: string;
  sync?: {
    state: CtemTicketSyncState;
    since?: string;
    /** #6227: `out_of_date` because the sync pass has not read the ticket in a full lap, not because a read failed. */
    read_overdue?: boolean;
    /** #6865: why the ticket's description no longer matches the case (`kept`, `waiting`, `refused`, `no_assets`). */
    description_outdated?: string | null;
    provider?: string;
    external_status?: string;
    /** The ticket's priority as the ticketing system names it (Jira priority, ServiceNow urgency), #3079. */
    priority?: string;
    error?: string;
    fix?: string;
    /** The stable code of the fix (backend ticketing.FIX_CODES): the UI words it in the reader's language. */
    fix_code?: string;
    /** A creation that failed after the Mobilize decision (#2888): no key yet, retried by the scheduled pass. */
    pending_create?: boolean;
    attempts?: number;
    next_retry_at?: string;
    /** Taken out of the sync by a relink or a recreate (#3174): history only, never the case's ticket. */
    retired_at?: string;
    retired_reason?: string;
    /** The key of the ticket this one replaced (#3174). */
    relinked_from?: string;
  };
}

/** Whether a ticketing target is declared (CTEM-19-UI, #1032); absent on an older API. */
export interface CtemTicketingTarget {
  connected: boolean;
  reason?: string;
  settings: string;
}

export type CtemCaseSeverity = "P1" | "P2" | "P3";

/** One validation reference written on a case (OpenAEV run, re-test, provider scan). */
interface CtemCaseValidation {
  provider: string;
  kind: string;
  ref: string;
  /** "inconclusive" (#1692): a pass that proves nothing, the word given kept in `reported_result`. */
  result: "passed" | "not_exposed" | "failed" | "pending" | "inconclusive";
  reported_result?: "passed" | "not_exposed";
  /** #1458: false when the check that reported a pass proves nothing; absent when the writer did not say. */
  conclusive?: boolean;
  /** #1500: "remediation" (the fix read in place), "validation" (a detection or behaviour test) or "exposure" (#2118). */
  evidence_type?: string;
  at: string;
  mitigation_only?: boolean;
  /** #7343: the case was reopened after this pass, at `at`: it proves nothing of `devices`, or of the whole case without them. */
  before_reopening?: { at: string; devices?: string[] };
  note?: string | null;
  /** CTEM-12: the target asset groups in the order they were tested. */
  run_order?: string[];
  /** #3023: where it ran (the case's own assets, the whole group, a sample, assets named), how many assets, which group. */
  scope?: "case_assets" | "default" | "sample" | "custom";
  asset_count?: number;
  scope_label?: string;
  /** The versions the check read on its assets, absent when it read none (a port scan). */
  running_versions?: { asset?: string | null; product?: string | null; version?: string | null }[];
  /** "active" (it probed the asset) or "passive"; absent when the writer did not say. */
  source_mode?: string | null;
  /** #6849: a re-test launched from the case; `state` "unknown" or "launching": the platform did not confirm its start; `reported`: what it answered. */
  run?: { state?: string; reported?: string } | null;
  /** The port check that proves the scanner reached the network (#4305): `answered` null when the writer did not say. */
  control?: { target?: string; answered?: boolean | null } | null;
  /** #7475: "exposure" (it says whether the weakness is there) or "retest" (made after the fix); absent on an older API. */
  step?: "exposure" | "retest";
  /** #7475: made before the last reopening of the case. */
  earlier?: boolean;
  /** #7475: the viewer cannot read the platform of the check, so nothing names its record. */
  restricted?: boolean;
  /** #7475: the page of the record the check was read on, else of its one device, else the agent run that read it. */
  link?: CtemCaseCheckLink;
  /** The device of a check whose `link` is the agent run that read it. */
  device_link?: CtemCaseCheckLink;
}

/** The page a check opens (#7475): `record` is the proof itself, `device` only the device it is about. */
export interface CtemCaseCheckLink {
  url: string;
  opens: "record" | "device" | "run";
  type: string;
  platform: string;
}

/** A member issue the caller sees. */
export interface CtemCaseVisibleIssue {
  restricted?: false;
  source: string;
  external_id: string;
  open: boolean;
  name?: string;
  cve?: string | null;
  cvss?: number | null;
  /** #4442: the CVSS version ("2", "3", "4") of `cvss`, absent when unknown or with no score. */
  cvss_version?: string;
  /** #4442: where `cvss` was read (OpenCTI or the advisory), absent when unknown or with no score. */
  cvss_source?: "opencti" | "advisory";
  epss?: number | null;
  kev?: boolean;
  /** A signal: every CVE it names that is in the KEV catalog. Its `cve` is only the first it names. */
  kev_cves?: string[];
  /** A signal: what changed on the attack surface, as it records it (#6700). Null when it does not say; absent on an older API. */
  surface_change?: "internet_facing_asset" | "public_address_asset" | "unknown_asset" | "new_host" | "new_port" | "tls_change" | null;
  assets?: string[];
  /** A signal: the hosts its evidence named that the inventory lacks (#2890). */
  assets_not_in_inventory?: string[];
  primary_assets?: string[];
  first_seen_at?: string | null;
  details_unavailable?: boolean;
  /** Version knowledge from the viewer's own OpenCTI read (CTEM-11, #946): the declared version, the fix and where it came from. */
  installed_version?: string | null;
  fixed_version?: string | null;
  /** The OpenCTI Software ("name version") that remediates the vulnerability, when it gave the fix. */
  fixed_by?: string | null;
  /** The course of action that named the fix, when no remediating Software did. */
  course_of_action_name?: string | null;
  /** OpenCTI relates no vulnerability to the declared version: no case opens for it. */
  not_affected?: boolean;
  /** With a declared version: whether OpenCTI holds a Software of it; null when none is declared. */
  declared_version_known?: boolean | null;
  /** OpenAEV finding lifecycle (CTEM-14-UI); absent when the source carries none. */
  retest_status?: "open" | "not_reproduced" | "resolved" | null;
  last_tested_at?: string | null;
  retest_pending?: boolean;
  /**
   * A signal member (source "signal", #1936): what it is, so a row never shows its id. The name is
   * the subject label, else its ref; absent on an API older than #1936.
   */
  trigger_path?: string;
  trigger_path_label?: string | null;
  lens?: string;
  source_provider?: string;
  source_name?: string;
  /** The source's own id of the object a module pivot opens (an OpenCTI entity, an OpenAEV finding), or null. */
  source_external_id?: string | null;
  /** The link to the object its source delivered (OpenCRQ, OpenCTI `link`, OpenAEV `platform_url`), or null. */
  source_link?: string | null;
  subject_kind?: string;
}

/** A member issue the caller cannot see in its source product: nothing but the flag. */
export interface CtemCaseRestrictedIssue {
  restricted: true;
}

export type CtemCaseIssue = CtemCaseVisibleIssue | CtemCaseRestrictedIssue;

export interface CtemCaseEvent {
  at: string | null;
  actor: string;
  kind: string;
  /** The member it is about, or "Restricted" when the caller cannot see it. */
  issue: string | null;
  /** The name of the signal the event is about, when the caller sees it (#1936); never the id. */
  issue_label?: string | null;
  /** The trigger path label of a signal member the caller sees, untranslated: the fallback when it has no name. */
  issue_path_label?: string | null;
  from: string | null;
  to: string | null;
  reason: string | null;
  evidence: string | null;
  /**
   * The audit trail (#1490): the CTEM phase the event belongs to, its autonomy class, who acted
   * (and the agent's name when the viewer may see it), one sentence for a note, the task, run and
   * item ids a note names. Absent on an API older than #1494.
   */
  phase?: string;
  autonomy?: string;
  actor_type?: "person" | "agent" | "system";
  actor_name?: string | null;
  /** #5355: an owner event's previous and new owner by name (a person or a team); absent on an older API. */
  from_name?: string | null;
  to_name?: string | null;
  /** #6126: the name of the agent that relayed an edited accepted reason, when the viewer may see it. */
  relayed_by_name?: string | null;
  headline?: string | null;
  refs?: { kind: "task" | "run" | "item"; id: string; full: boolean }[];
  /** A waiting gate: its later answer, null while it still waits. */
  answer?: { at: string | null; outcome: string | null; by: string | null; option: string | null } | null;
  /** The answer of a gate: since when it waited. */
  waited_since?: string | null;
}

/** One CTEM phase of a case (#1490): when it was entered and left, its time and counts. */
export interface CtemCasePhase {
  phase: string;
  entered_at: string | null;
  exited_at: string | null;
  seconds: number;
  events: number;
  runs: number;
  /** Gates of the phase still waiting for a person. */
  waiting: number;
  current: boolean;
  autonomy?: Record<string, number>;
}

/**
 * How the CVE would be exploited on one supporting asset of the risk scenario
 * (CTEM-24, #936), read from OpenCRQ by the triage step. `asset` is
 * "Restricted" and `risk_scenario_id` null for a viewer who does not read OpenCRQ.
 */
export interface CtemCaseExploitation {
  asset: string;
  risk_scenario_id: string | null;
  exposure: "internet_facing" | "internal" | "unknown";
  /** ATT&CK technique ids in attack order. */
  techniques: string[];
  reading: string;
  at: string | null;
}

/**
 * What a finding on the affected asset reaches along the OpenAEV attack paths
 * (CTEM-23-UI, #1289), read from OpenCRQ by the triage step. Every asset name is
 * "Restricted" and the simulation name and page null for a viewer who does not
 * read OpenCRQ. The raw simulation id is never served (UX round 1 on #1296, B2).
 */
export interface CtemCaseAttackPath {
  origin: { asset: string; exposure: "internet_facing" | "internal" | "unknown" };
  /** Nearest first: each hop proven by an OpenAEV execution, or inferred. */
  hops: {
    from: string;
    to: string;
    nature: "proven" | "inferred";
    /** The OpenAEV simulation that showed the hop, by name, and its page. */
    simulation_name: string | null;
    simulation_url: string | null;
    /** ISO date of that execution. */
    seen_at: string | null;
  }[];
  reached: { asset: string; depth: number | null; criticality: string | null }[];
  /** The primary (business) assets behind the reached ones: the blast radius. */
  primary: string[];
  at: string | null;
}

/**
 * The OpenCRQ treatment plan the remediation decision created for a case
 * (CTEM-18-UI, #1068). `restricted` true for a viewer who does not read
 * OpenCRQ: then only `at` is served.
 */
export interface CtemCaseTreatmentPlan {
  restricted: boolean;
  id?: string;
  name?: string | null;
  url?: string | null;
  at: string | null;
}

/**
 * The case's expected loss as risk quantification priced it (#3068): before
 * the fix, the treatment plan's simulated after, the re-priced after once the
 * re-test passed and the loss avoided, all in `currency` (OpenCRQ's, never
 * relabelled). `restricted` true for a viewer who does not read OpenCRQ: then
 * no figure is served.
 */
export interface CtemCaseRisk {
  restricted: boolean;
  currency?: string;
  scenario_id?: string | null;
  scenario_url?: string | null;
  plan_id?: string | null;
  expected_loss_before?: number | null;
  expected_loss_planned?: number | null;
  expected_loss_after?: number | null;
  loss_avoided?: number | null;
  repriced_at?: string | null;
}

/** One labelled data store behind an asset group, and why it maps there (#3879, `data_context.suggest_for_groups`). */
interface CtemDataContextEvidence {
  store: string;
  store_id?: string;
  qualified_name?: string | null;
  /** What matched the store to the assets: cloud_resource_id, fqdn, hostname or name. */
  matched_on: string;
  assets: string[];
  labels: { name: string; kind: string }[];
  lifetime_years: number | null;
  lifetime_source: "retention" | "default" | null;
}

/** The suggestion for one asset group: null lifetime when no label carries one (nothing invented). */
export interface CtemDataContextGroupSuggestion {
  group_name?: string;
  classification: string | null;
  sensitivity_lifetime_years: number | null;
  decryption_horizon_years: number | null;
  lifetime_source: "retention" | "default" | null;
  evidence: CtemDataContextEvidence[];
}

/** A data store the platform labels that maps to no asset of the inventory: listed, never guessed. */
interface CtemDataContextNotMapped {
  store: string;
  store_id?: string;
  qualified_name?: string | null;
  labels: string[];
}

/** The newest suggestion recorded on the case (`data_context_loop.suggest`, read by the case sweep, #5473). */
export interface CtemDataContextSuggestion {
  provider: string;
  groups: Record<string, CtemDataContextGroupSuggestion>;
  not_mapped: CtemDataContextNotMapped[];
  warning?: string | null;
  read_at?: string | null;
  stage?: string;
  at?: string | null;
}

/** One confirmed group, as the owner sent it. */
export interface CtemDataContextConfirmedGroup {
  group_id: string;
  sensitivity_lifetime_years: number;
  decryption_horizon_years: number;
  classification: string | null;
}

/** The owner's confirmation, written to the OpenCRQ scenario (`data_context_loop.confirm`). */
interface CtemDataContextConfirmation {
  scenario_id: string;
  groups: CtemDataContextConfirmedGroup[];
  inputs: { sensitivity_lifetime_years: number; decryption_horizon_years: number };
  at?: string | null;
}

/** The data context of a post-quantum case (#3879): the newest suggestion and confirmation. */
export interface CtemCaseDataContext {
  suggestion: CtemDataContextSuggestion | null;
  confirmation: CtemDataContextConfirmation | null;
}

/**
 * The threat package the review step drafted for a case (CTEM-16-UI, #1115):
 * the OpenCTI Grouping and the security coverage requested on it. `restricted`
 * true for a viewer who does not read OpenCTI: then only the status fields
 * (`state`, `coverage_requested`, `coverage_drafted`, `draft_overdue`) and `at`
 * are served. `state` is `drafted` while the package sits in an OpenCTI draft
 * (its link is the draft page, nothing reached OpenAEV) and `validated` once it
 * is in the live graph; `coverage_requested` is true only for a validated
 * package (#1480). From the analyst review gate (#1573): `awaiting_review`
 * while it waits, `replan` once answered with free text or another option,
 * `rejected` once refused; `validated` needs the review approved.
 */
export type CtemThreatPackageState = "drafted" | "awaiting_review" | "replan" | "rejected" | "validated";

/** The OpenAEV scenario of the validation and its playability (#2468); name, id and link to an OpenAEV reader only. */
export interface CtemCaseScenario {
  restricted: boolean;
  scenario_id?: string | null;
  name?: string | null;
  url?: string | null;
  techniques_total?: number | null;
  techniques_playable?: number | null;
  techniques_missing?: number | null;
  /** #5355: each kind of untested technique apart; `techniques_missing` sums them. */
  techniques_no_payload?: number | null;
  techniques_disabled?: number | null;
  techniques_incompatible?: number | null;
  playable?: boolean | null;
  playable_tests?: string | null;
  at?: string | null;
}

export interface CtemCaseThreatPackage {
  restricted: boolean;
  state?: CtemThreatPackageState;
  coverage_requested: boolean;
  /** The coverage is written in the draft: not sent to OpenAEV until the draft is validated. */
  coverage_drafted?: boolean;
  /** Still drafted past the case SLA. */
  draft_overdue?: boolean;
  grouping_id?: string;
  name?: string | null;
  url?: string | null;
  coverage_id?: string | null;
  at: string | null;
}

/** One version of an upgrade case's product on the assets (backend case_versions.running_versions, #1252). */
export interface CtemCaseRunningVersion {
  /** The version string, or "unknown" when a source reports the product without one. */
  version: string;
  asset_count: number;
  /** The sources that report it: an integration (intune, defender), a product (openaev), sbom, csv, manual, api, validation (a conclusive validation read it, #2980). Read as possibly absent (#3316). */
  sources?: string[];
  /** Against the fixed version, when one is known; not_affected: outside every vulnerable range of the case's advisories (#4360). */
  status?: "below_fixed" | "fixed" | "not_comparable" | "not_affected";
  /** The manifests (path and dependency scope) the version is declared in: its advisories' for a vulnerable version (#4360), else those of the case (#4441). */
  manifests?: { manifest_path?: string; scope?: string }[];
  /** The advisories (CVE id, else GHSA id) whose vulnerable range holds this version (#4441). */
  advisories?: string[];
  /** The asset's os_family (#1572); null when the inventory does not know it. */
  platform?: string | null;
  /** The first asset ids of the row; more_asset_ids counts the rest (#1572). */
  asset_ids?: string[];
  /** #4871: the display names of `asset_ids`, in the same order (an upgrade case's newest-reading read). */
  asset_names?: string[];
  more_asset_ids?: number;
  /** "fix not known for this platform" when no fixed version applies to the row's platform (#1572). */
  status_reason?: string;
  /** The fixed version of the row's platform, when the remediation names one (#1572). */
  fixed_version?: string;
}

/** The versions an upgrade case's product runs on the organization's assets, read from the asset inventory (#1252). */
export interface CtemCaseRunningVersions {
  product_label: string | null;
  fixed_version: string | null;
  versions: CtemCaseRunningVersion[];
  more_versions: number;
  version_count: number;
  /** Distinct assets running the product. */
  asset_count: number;
  sources: string[];
  /** With a fixed version: each asset counted once, by its worst version. */
  assets_below_fixed?: number;
  assets_on_fixed?: number;
  assets_not_comparable?: number;
  /** Package cases with advisory ranges (#4360): assets outside every vulnerable range. */
  assets_not_affected?: number;
  /** Package cases (#4360): one entry per advisory, its vulnerable range and fix, its manifest and scope. */
  fixed_ranges?: { range: string; fixed_version?: string; manifest_path?: string; scope?: string; advisory?: string }[];
  /** Package cases (#4441): the highest fix of the ranges, the version a row must reach to read "Fixed or later". */
  upgrade_target?: string;
  /** With no fixed version: the sources the fixed version was looked for in. */
  fixed_version_checked?: string[];
  /** {platform: version} when the remediation names platforms (#1572). */
  fixed_versions?: Record<string, string>;
  /** A generic fixed version over assets of several platforms: never read as fixed (#1572). */
  platform_unverified?: boolean;
  assets_fix_not_known_for_platform?: number;
  /** Distinct assets running more than one version: counted in each of their rows (#1572). */
  assets_multi_version?: number;
  platforms?: string[];
  /** #4871: "case" when the totals count the case's own assets, "product" when its signals name none (every asset running the product). */
  inventory_scope?: "case" | "product";
  /** #4871: the assets running the product outside the case, never counted in the totals. */
  same_product_elsewhere?: { asset_count: number; asset_ids: string[]; asset_names?: string[] };
  /** #4871: assets whose older reading by another source lists a version the newest reading does not; the newest counts. */
  disagreements?: CtemCaseVersionDisagreement[];
  more_disagreements?: number;
}

/** One asset whose sources disagree on the running version (#4871): the newest reading counts, the older is shown. */
interface CtemCaseVersionDisagreement {
  asset_id: string;
  asset_name: string;
  versions: string[];
  sources: string[];
  synced_at: string;
  older: { sources: string[]; synced_at: string; versions: string[] };
}

/** One asset a case's visible issues name (#1176 slice 3b), with the version it runs when the inventory knows it. */
export interface CtemCaseAffectedAsset {
  name: string;
  issue_count: number;
  open_issue_count: number;
  /** #7338: null when no issue is known exploited and one was not read: unknown, never a no. */
  kev: boolean | null;
  max_cvss: number | null;
  /** #4442: the CVSS version of `max_cvss`, absent when unknown. */
  max_cvss_version?: string;
  /** Whether the inventory holds an asset of that name (#4039: resolved by name, exactly one match, whatever it runs). */
  in_inventory?: boolean;
  /** #4417: set when several inventory assets carry this name; none is guessed, so the row opens nothing. */
  ambiguous?: boolean;
  /** #4417: how many inventory assets carry this name, with `ambiguous`. */
  inventory_matches?: number;
  /** Upgrade and patch cases: whether the inventory reads the case's product on the asset (#4039). Absent on an older API. */
  product_read?: boolean;
  /** The other names the issues give this inventory asset (hostname, FQDN, IP), folded to this one row (#4295). */
  aliases?: string[];
  asset_id?: string;
  versions?: string[];
  sources?: string[];
  status?: "below_fixed" | "fixed" | "not_comparable" | "not_affected";
  /** Patch cases (#3885): the newest inventory reading the versions come from, its sources and sync date. */
  version_reading?: { sources: string[]; synced_at: string } | null;
  /** Patch cases (#3885): set when the issues do not name the asset and the inventory runs it below the fix. */
  joined_from?: "inventory";
  /** Patch cases (#4331): false for a member no affected product runs on, or one on the fix. Absent on an older API. */
  affected?: boolean;
  /** Patch cases (#4331): why the member is set apart: the inventory reads none of the case's products on it. */
  apart_reason?: "product_not_seen";
  /** Patch cases (#6772): why a member no product is read on stays affected: the inventory lists no software on it. */
  unread_reason?: "no_software_listed";
  /** Patch cases (#4331): the older readings the newest one won over, newest first. */
  older_readings?: { sources: string[]; synced_at: string; versions: string[] }[];
  /** Patch cases (#4331): with no product reading, when each source last saw the asset, newest first. */
  asset_seen?: { source: string; seen_at: string }[];
}

/** The assets of a case and where their versions come from: the asset inventory, or none yet. */
export interface CtemCaseAffectedAssets {
  assets: CtemCaseAffectedAsset[];
  asset_count: number;
  more_assets: number;
  version_source: "inventory" | "none";
  /** Patch cases (#3885): assets still below the fix or not read, and assets read on the fix. Absent on an older API. */
  exposed_count?: number;
  fixed_count?: number;
  /** Patch cases (#3885): inventory assets the issues do not name that joined the case. */
  joined_count?: number;
  /** Patch cases (#4331): members no affected product runs on, listed apart and out of exposed_count. */
  not_affected_count?: number;
}

/** One factor the Threat Relevance Analyst scored (#5355): its fixed weight and a one-line reason. */
export interface CtemRelevanceFactor {
  name: "sector" | "region" | "software" | "primary_assets" | "pir" | "activity";
  score: number;
  weight: number;
  applicable: boolean;
  reason: string;
}

/** The rule that qualified a threat (#5355): score at the bar, PIR at the PIR bar, or exploited with exposure proven. */
export type CtemRelevanceRule = "score_bar" | "pir_bar" | "exploited_exposed";

/**
 * What the relevance panel shows (#5355, backend relevance_record.relevance_explained): the structured
 * record written with the scoping verdict, never a note's words. `factors` null on a record written
 * before they were.
 */
export interface CtemCaseRelevance {
  relevant: boolean | null;
  pir_score: number | null;
  pir_bar: number | null;
  rule: CtemRelevanceRule | null;
  /** False when the platform derived the rule from the figures. */
  rule_recorded: boolean;
  factors: CtemRelevanceFactor[] | null;
  /** The weighted sum of the applicable factors, one decimal. */
  weighted_sum: number | null;
  rounding: "half_up" | null;
  /** Whether the recorded score is the weighted sum rounded. */
  sum_matches: boolean;
  decisive: CtemRelevanceFactor["name"] | null;
  scorer: { agent_id: string | null; agent_name: string | null; run_id: string | null; at: string | null } | null;
  pir_id: string | null;
  /** The decisive PIR named, with the policy fields the organization left empty. */
  pir: { id: string; name: string; missing: Array<"question" | "owner" | "review_cadence"> } | null;
  /** CVEs a source linked to the threat by a name match alone, with the link's confidence. */
  name_match_cves: Array<{ cve: string; confidence: number }>;
}

/** The scoping verdict the case header shows (#5128): read from the newest `Verdict scoping:` note, its figures from the relevance record (#5329). */
interface CtemCaseScoping {
  verdict: "proven affected" | "proven not affected" | "unproven";
  /** The relevance score and bar the note states, null when it states none. */
  score: number | null;
  bar: number | null;
  at: string;
  /** Absent on an API older than #5355; null without a relevance record. */
  relevance?: CtemCaseRelevance | null;
}

/** One source the agent read for its exposure verdict (#5355), as it wrote it. */
interface CtemCaseExposureSource {
  name: string;
  /** When it was read (ISO-8601), null when not stated. */
  read_at: string | null;
  /** The period read ("30 days"), null when not stated. */
  window: string | null;
  result: string;
}

/**
 * What the agent read for the newest exposure verdict (#5355, `exposure_read_of` in
 * backend/app/services/ctem/reporting/cases_view.py): `recorded` false for a verdict written without it.
 */
export interface CtemCaseExposureRead {
  recorded: boolean;
  sources: CtemCaseExposureSource[];
  unreadable: { name: string; reason: string }[];
  at: string;
}

/** A detection rule the detection desk drafted on a case (backend cases_view.detection_rules_of, #5194). */
export interface CtemCaseDetectionRule {
  /** The detection gap it was drafted for. */
  key: string | null;
  /** What the rule detects, its title and technique, unique on the case: the artifact's name. */
  filename: string;
  /** The rule's own title (a Sigma `title:`), null when its text names none (#5363). */
  title?: string | null;
  /** The severity the rule declares (a Sigma `level:`), null when none. */
  level?: string | null;
  language: string | null;
  text: string;
  technique: string | null;
  root_cause: string | null;
  proposed_at: string | null;
  /** The answer's outcome, null while the gap is open. */
  outcome: string | null;
}

/** #6307: the live state of the asset at one source: Open, Fixed, the source could not be read, (#6632) it stopped listing the finding with no proof of a fix, or (#6858) it ignored or deleted it. */
export type CtemCaseAssetSourceState = "open" | "fixed" | "unread" | "not_proven" | "listed" | "ignored" | "deleted";

export interface CtemCaseAssetSource {
  provider: string;
  state: CtemCaseAssetSourceState;
  last_seen: string | null;
  finding_id: string | null;
  /** #6338: what the state badge's tooltip and drawer name: the finding at its source, its product and versions. */
  first_seen?: string | null;
  fixed_at?: string | null;
  source_link?: string | null;
  title?: string | null;
  product?: string | null;
  installed_version?: string | null;
  fixed_version?: string | null;
  /** #6632, on a finding not proven fixed: since when the device is silent, or when it came back; null when not known. */
  silent_since?: string | null;
  returned_at?: string | null;
  /** #6688: the finding is on a record the source replaced, and it has not assessed the device's new record yet. */
  not_assessed?: boolean;
  /** #6688: the device runs a version below the fix, read since the replaced record went silent. */
  below_fix?: boolean;
  /** #6688: what of the device's current record settled the finding of a replaced one; the source never reported it fixed. */
  settled_by?: "version" | "assessment" | null;
  /** The date of that evidence; `last_seen` stays the finding's own last listing. */
  proven_at?: string | null;
}

/** How old the device list of the case page is (#6303, backend `kept_devices.read`). */
export interface CtemCaseDeviceList {
  /** Up to date; shown while a newer one is read; not read yet; or the last read failed. */
  state: "current" | "updating" | "pending" | "failed";
  /** When the list shown was read; null when there is none to show. */
  as_of: string | null;
  /** When the last read failed; null once one succeeded. */
  failed_at: string | null;
}

/** #6338: the one state of a case asset row (`case_asset_table.row_state`), worst first. */
export type CtemCaseAssetRowState =
  | "exposed"
  /** #6632: a source stopped listing the finding while the device sent it no newer data. */
  | "not_proven"
  /** #6723: the last version read is below the fix, and that reading is no longer current. */
  | "old_reading"
  | "fix_unknown"
  /** #6581: the three states only a case its checks close has: no check settles the asset, a mitigation is proven, a check found it not exposed. */
  | "to_check"
  | "no_data"
  | "mitigated"
  | "accepted"
  /** #7240: every issue of the open case on the device is closed; it proves no fix. Only on a case its checks close. */
  | "closed"
  | "fixed"
  | "not_exposed"
  | "not_affected";

/** #6581: the newest check of the case that speaks for an asset, on a case no version closes. */
export interface CtemCaseAssetCheck {
  /** "unnamed": it failed on several assets without naming one; "test_failed": a failed test that proves nothing open. */
  result: "failed" | "unnamed" | "test_failed" | "passed" | "not_exposed" | "mitigated";
  provider: string | null;
  ref?: string | null;
  /** When the evidence was observed, else when it was recorded. */
  at: string | null;
  source_mode?: string | null;
  /** A detection or behaviour test, not a scan. */
  test?: boolean;
}

/** #6581: the devices a check decides, per what closes them; `closed` once the case is resolved. */
export interface CtemCaseAssetClosingChecks {
  checked: number;
  tested: number;
  unnamed: number;
  /** #7240: the devices whose open issues the daily inventory evaluation, the read of the control, or a validation ends. Absent on an older API. */
  evaluation?: number;
  control_read?: number;
  validation?: number;
  to_check: number;
  mitigated: number;
  closed: boolean;
  /** On a closed case, the devices no check proves settled. */
  unproven: number;
}

/** #6338: a finding of another product than the case's on the same device, on its row's one line (#6477). */
export interface CtemCaseAssetOtherProduct {
  product: string | null;
  sources: CtemCaseAssetSource[];
  installed_version: string | null;
  fixed_version: string | null;
  state: "exposed" | "not_proven" | "ignored" | "deleted" | "fixed";
}

/** #6338: the newest conclusive reading a retest made on the device, when one did. */
interface CtemCaseAssetValidated {
  provider?: string | null;
  /** Null when a check cleared the device with no version to give: the software was removed (#6839). */
  version: string | null;
  at?: string | null;
  status: "fixed" | "below_fixed" | null;
  /** #6749: what the inventory reads instead, when no date says which of the two is newer: the retest settles nothing. */
  unsettled_by?: string[];
}

/** #6723: a reading below the fix that is no longer current (`old_reading.judge`). */
interface CtemCaseAssetOldReading {
  at: string;
  sources: string[];
  /** Since when the source that gave it no longer returns the device; null while it does. */
  missing_since: string | null;
  /** The newest source that saw the device on a later day. */
  seen_since: { source: string; at: string } | null;
  /** false: nothing can read the device again and no issue names it, so the case does not wait for it. */
  holds_close: boolean;
  /** The days of silence past which a device its source no longer returns stops holding the close. */
  stale_after_days: number;
}

/** #6338: what closes the case, from its rows. */
interface CtemCaseAssetClosing {
  counts: Partial<Record<CtemCaseAssetRowState, number>>;
  closable: boolean;
  /** #6581: null on a case a version closes; absent on an older API. */
  checks?: CtemCaseAssetClosingChecks | null;
  /** #6721: the Windows build lines the case holds no fix for; absent on an older API. */
  missing_fix_lines?: string[];
  /** #6721: the Fix unknown devices the fixes of those lines do not settle, the rows past the cap included. */
  fix_unknown_without_line?: number;
  /** #6723: the old readings that hold the close and the ones that do not; absent on an older API. */
  old_reading?: { holding: number; released: number; stale_after_days: number | null };
  /** #6338: the case is in accepted risk: it does not close, it reopens when the acceptance ends. */
  accepted?: boolean;
  /** The day the acceptance ends (YYYY-MM-DD), null when the case carries none. */
  accepted_until?: string | null;
  /**
   * #6724: the devices that are not on the case and are still to act on, how many of them the close waits for (split by
   * what added them) and how many it does not. Every other count here is about the devices of the case. Absent on an older API.
   */
  added_left?: number;
  added_holding?: number;
  added_joined?: number;
  added_finding?: number;
  added_free?: number;
  /** Those the close waits for whose state no fix alone settles, and among them the ones whose fix is not known. */
  added_unsettled?: number;
  added_fix_unknown?: number;
  /** #7280: those later than the fix with no affected range stated, not counted in `added_fix_unknown`; absent on an older API. */
  added_no_range?: number;
  /** #7280: the Fix unknown devices whose fix the case holds, by what keeps it from being confirmed; absent on an older API. */
  fix_unconfirmed?: { build: number; range: number; reading: number };
  /** The case is closed: it waits for nothing. `case_left` is how many of its own devices are still to act on all the same. */
  closed?: boolean;
  case_left?: number;
  /** #6858: on a closed case, its devices whose source ignored or deleted the finding: nothing to act on, no fix proven. */
  case_dropped?: number;
  /** #6385: the devices of the case past the read's cap: no row lists them and nothing read them. */
  not_listed?: number;
  /** #7276: the devices the case's pending evidence requests ask about, and those of them with no data. Absent on an older API. */
  asked?: number;
  asked_no_data?: number;
  /** #7569: the repository branches the scoping names that the inventory did not read. Absent on an older API. */
  branches_not_read?: string[];
  /** #7569: those branches could not be read, so the case stays open. Absent on an older API. */
  branches_unread?: boolean;
}

/** #6307: one asset of a case, the one row of the case page's asset table. */
export interface CtemCaseAssetRow {
  name: string;
  asset_id: string | null;
  /** #6724: false on a device listed beside the case, never counted in its total. Absent on an older API: every row is the case's. */
  on_case?: boolean;
  /** The inventory added the row: it runs the product below the fix and no issue of the case names it. */
  joined?: boolean;
  /** #6596: what else named a device no issue of the case names. */
  added_by?: "finding" | "validation" | null;
  in_inventory: boolean;
  /** #6386: several inventory assets carry the name, `inventory_matches` of them, and none is picked. */
  ambiguous?: boolean;
  inventory_matches?: number | null;
  running_versions: string[];
  fixed_version: string | null;
  version_status: "below_fixed" | "fixed" | "not_comparable" | "not_read" | null;
  sources: CtemCaseAssetSource[];
  /** The device's last contact with a source; never the date a source last listed a finding (#6688). */
  last_seen: string | null;
  /** #6688: when a source last listed a finding on it, set only while no last contact is known. */
  last_listed?: string | null;
  severity: string | null;
  cvss: number | null;
  cvss_version: string | null;
  epss: number | null;
  /** #7338: null when no issue is known exploited and one was not read: unknown, never a no. */
  kev: boolean | null;
  /** false: no affected product runs on it. What the table shows follows `state` (#6693). */
  affected: boolean;
  apart_reason: string | null;
  /** #6772: why no product is read on an asset the inventory holds: it lists no software on it at all. Absent on an older API. */
  unread_reason?: "no_software_listed" | null;
  /** #7056: the version the case's own signal reports on a device the inventory reads no product of the case on. Absent on an older API. */
  signal_version?: string | null;
  /** The caller cannot see the issue behind this row: its name only. */
  restricted: boolean;
  /** #6338: the row's one state, and the date of the reading it rests on. */
  state: CtemCaseAssetRowState;
  state_at?: string | null;
  /** When the inventory read the running version. */
  reading_at?: string | null;
  other_products?: CtemCaseAssetOtherProduct[];
  validated?: CtemCaseAssetValidated | null;
  /** #6581, #6839: the check that speaks for the asset, and whether the row's state rests on it, on a case its versions close too. */
  check?: CtemCaseAssetCheck | null;
  by_check?: boolean;
  /** #7240: when and why the last issue of the case on the device closed; null while one is open, absent on an older API. */
  closed_on_case?: { at: string; reason: string | null } | null;
  /** #6723: what an Old reading row rests on; null on a current reading, absent on an older API. */
  old_reading?: CtemCaseAssetOldReading | null;
  /** #6721: the Windows build lines of a Fix unknown row the case holds no fix for (`10.0.26300`). */
  missing_fix_lines?: string[];
  /** #6757: the products of a Fix unknown row proven affected with no fix on the case (`Acme Agent 1.2`); absent on an older API. */
  affected_no_fix?: string[];
  /** #7280: what keeps a Fix unknown row from being confirmed while the case holds its fix: a system's build, an affected range, a reading of today. */
  unconfirmed_fix?: { kind: "build"; systems: string[] } | { kind: "range"; version: string; fix: string } | { kind: "reading" } | null;
  /** #6757: the products of an Exposed row below their own fix, when it runs several; absent on an older API. */
  below_fix?: string[];
  /** #6720: the older copy that keeps the device open beside one on the fix, and where it is; set only when it decides. */
  second_copy?: { name: string; where: string | null } | null;
}

export interface CtemCaseAssetTable {
  /** Every device, the ones beside the case included (`on_case` false). */
  rows: CtemCaseAssetRow[];
  /** #6724: the devices of the case, its one device count. */
  total: number;
  /** The devices of the case nothing settles yet, the ones past the cap included unless its risk is accepted. Absent on an older API. */
  to_act_on?: number;
  /** #6724: the devices listed beside the case; `unread`: the case is past one read, so the inventory was not searched for others. */
  added?: { total: number; more: number; to_act_on: number; unread: boolean };
  /** Rows past the server's cap, counted, never listed. */
  more: number;
  affected_count: number;
  not_affected_count: number;
  /** Signals that named an asset by a raw device id only, with their sources. */
  ids_only: { count: number; providers: string[] } | null;
  /** Sources the read could not reach: their rows say not read. */
  sources_unread: string[];
  /** Assets a source still reports open. */
  open_at_source: number;
  /** #6338: what closes the case, from the same rows. */
  closing?: CtemCaseAssetClosing;
  /** #6581: no version closes the case: its rows are read from its checks. */
  led_by_checks?: boolean;
  /** The rows per state, the ones past the cap included. Absent on an older API. */
  state_counts?: Partial<Record<CtemCaseAssetRowState, number>>;
  /** #6596: the devices the issues of the case name (its device count), then the rows none names, per what added them. Absent on an older API. */
  member_count?: number;
  joined_count?: number;
  finding_only_count?: number;
  validation_only_count?: number;
  /** #7276: at least how many devices the scope gate matched by software name, when the rows are a sample of them; else null. */
  matched_at_least?: number | null;
}

export interface CtemCaseProvenance {
  by_source: { provider: string; count: number }[];
  total: number;
}

/** The check a person asks for on an open case (#7377, backend `case_check.check_view`). */
export interface CtemCaseCheck {
  /** The last check asked for; null when none was. The read facts are absent while it runs or when it ended with no result. */
  last: {
    state: "running" | "read" | "failed";
    requested_at: string;
    source?: string | null;
    read_at?: string | null;
    devices_read?: number | null;
    devices_open?: number | null;
    devices_not_read?: number | null;
    summary?: string | null;
  } | null;
  /** Why none can be asked now, `until` when it can again; null when one can. */
  unavailable: { reason: "running" | "recent" | "no_fleet" | "no_automation"; until: string | null } | null;
}

/** The read period of a case while its check runs. */
const CTEM_CASE_CHECK_POLL_MS = 5_000;

export interface CtemCaseDetail extends CtemCaseSummary {
  /** #7377; absent on an older API. */
  check?: CtemCaseCheck;
  keys: string[];
  /** #5151: the case owner cannot decide; its decision cards go down the fallback chain. Absent on an older API. */
  owner_cannot_decide?: boolean;
  /** #5151: an administrator set the case owner; the routing keeps it. Absent on an older API. */
  owner_pinned?: boolean;
  /** The hosts its visible signals' evidence named that the inventory lacks, never in asset_count (#2890). */
  assets_not_in_inventory?: string[];
  /** How many more such hosts were counted past the server's caps, never listed (#2890). */
  more_assets_not_in_inventory?: number;
  issues: CtemCaseIssue[];
  history: CtemCaseEvent[];
  /** #7345: absent on an older API. */
  fixed_version_entry?: CtemCaseFixedVersionEntry;
  /** The phases of the audit trail in CTEM order (#1490); absent on an API older than #1494. */
  phases?: CtemCasePhase[];
  current_phase?: string | null;
  /** #5355: the agents that wrote to the case, most active first (the ones the viewer may see); absent on an older API. */
  workers?: CtemCaseWorker[];
  /** #5355: the one line of why of the owner (routing version, fallback, who set it); absent on an older API. */
  owner_route?: CtemCaseOwnerRoute | null;
  /** Absent on an API older than #936. */
  exploitation?: CtemCaseExploitation[];
  /** Null before triage read it; absent on an API older than #1289. */
  attack_path?: CtemCaseAttackPath | null;
  /** Null when no plan is attached; absent on an API older than #1068. */
  treatment_plan?: CtemCaseTreatmentPlan | null;
  /** The detection rules drafted on the case's detection gaps (#5194); absent on an older API. */
  detection_rules?: CtemCaseDetectionRule[];
  /** #5284: the detection gaps with no answer yet (techniques a simulated attack ran undetected); absent on an older API. */
  detection_gaps_open?: number;
  /** Null while nothing is priced; absent on an API older than #3068. */
  risk?: CtemCaseRisk | null;
  /** Post-quantum cases only: null before any suggestion; absent on an API older than #3879. */
  data_context?: CtemCaseDataContext | null;
  /** The crypto components stored on a post-quantum case's assets (#3976); null on any other case or when unreadable. */
  crypto?: AssetCrypto | null;
  /** Null when no package is attached; absent on an API older than #1115. */
  threat_package?: CtemCaseThreatPackage | null;
  /** Null when no scenario is recorded; absent on an API older than #2468. */
  scenario?: CtemCaseScenario | null;
  /** #7475: a conclusive check proves the exposure after a decision closed the case; absent on an older API. */
  validation_contradiction?: { closed_at: string; check_at: string } | null;
  /** Null before scoping wrote a verdict; absent on an older API. */
  scoping?: CtemCaseScoping | null;
  /**
   * #6024: the PIR match the case's signals were opened on (backend cases_view.with_opening_pir): the PIR,
   * its name when stored, the score at delivery, the PIR's bar and the matched entity. Null when no signal
   * carries a PIR read; absent on an older API.
   */
  opening_pir?: { id: string; name: string | null; score: number; bar: number; entity: string | null } | null;
  /** What was read for that verdict (#5355): null before scoping wrote a verdict. */
  exposure_read?: CtemCaseExposureRead | null;
  ticketing?: CtemTicketingTarget;
  /** Upgrade cases only: null when no asset runs the product; absent on an API older than #1252. */
  running_versions?: CtemCaseRunningVersions | null;
  /** Absent on an API older than #1176 slice 3b. */
  affected_assets?: CtemCaseAffectedAssets;
  /**
   * #6307: one row per asset of the case, folding its issues, its findings per source and its inventory versions.
   * Absent on an API older than #6307 PR A: the page then keeps the Issues, Findings and Affected assets sections.
   */
  asset_table?: CtemCaseAssetTable;
  /** #6303: how old the device facts of this answer are; absent on an older API and on a read without `kept_devices`. */
  device_list?: CtemCaseDeviceList;
  /** #6307: the signals of the case counted by source; absent on an older API. */
  provenance?: CtemCaseProvenance;
  /** The fleet that runs the case (#1390); absent on an API older than #1396. */
  owner_fleet?: CtemCaseOwnerFleet | null;
  /** One resolved decision record per gate the case met (#1518); absent on an API older than #1524. */
  gates?: CtemCaseGateRecord[];
  /**
   * The open decisions of the case keyed outside the gate catalog (#2782), one gate-shaped record each
   * with its `title`: drawn with the same decision card; absent on an older API.
   */
  other_decisions?: CtemCaseGateRecord[];
  /**
   * The open decision cards of the case keyed outside `ctem:<x>:<case id>` (#5740): execution faults, PIR desk
   * cards, detection gap cards and a rule's production change, read with the viewer's visibility. An answered
   * card stays with `waiting` false until its item is done or cancelled; absent on an older API.
   */
  case_decisions?: CtemCaseDecisionCard[];
  /** Why the case has its owner, as data (#2571): null when unexplained; absent on an API older than #2571. */
  owner_basis?: CtemCaseOwnerBasis | null;
  /** The other asset group owners who contribute (#2560); `group` is absent on an API older than #2571. */
  owner_contributors?: CtemCaseOwnerContributor[];
  /** The other open cases that fix a CVE of this one with another update (#7356); absent on an older API. */
  same_flaw_cases?: CtemCaseSameFlaw[];
}

/** An open case that shares CVEs with the one shown, under another update (#7356). */
export interface CtemCaseSameFlaw {
  id: string;
  title: string;
  cves: string[];
}

/** An agent that wrote to a case (#5355), with how many events it wrote and when last. */
interface CtemCaseWorker {
  agent_id: string;
  name: string;
  events: number;
  last_at: string | null;
}

/** How a case's owner was set (#5355): the routing version, whether it fell back, or the person who set it. */
export interface CtemCaseOwnerRoute {
  version: number | null;
  fallback: boolean | null;
  set_by: string | null;
}

/** The platform group owning a case as a team (#2577), carried on the routing basis. */
export interface CtemCaseOwnerTeam {
  id: string;
  name: string;
}

/**
 * How a case's owner was found (backend case_owner.owner_details, #2571). `asset`: the owner
 * set on the assets themselves (#5148); `primary_asset` is only read from cases routed before #5148.
 */
export type CtemCaseOwnerBasis =
  | { kind: "asset_group"; name: string; assets: number; affected: number | null; team?: CtemCaseOwnerTeam }
  | { kind: "asset"; assets: number; affected: number | null; team?: CtemCaseOwnerTeam }
  | { kind: "primary_asset"; name: string; team?: CtemCaseOwnerTeam }
  | { kind: "default" }
  | { kind: "decider"; source: "decide_group" | "administrator"; candidates: number }
  | { kind: "kept" }
  | { kind: "person"; team?: CtemCaseOwnerTeam }
  /** #5355: a person gave the case to a team. */
  | { kind: "team"; team_id: string | null };

/** Another asset group owner of a case (#2560): a person (`user_id`) or a team (`group_id`, #5271). */
export interface CtemCaseOwnerContributor {
  user_id?: string | null;
  group_id?: string | null;
  group?: string | null;
}

/** The status of a gate record (`case_gate_records.STATUSES`). */
export type CtemCaseGateStatus = "waiting" | "answered" | "passed_automatically" | "expired" | "cancelled";

/** Why a gate ran without a person (`case_gate_records.REASON_KINDS`). */
type CtemCaseGateReasonKind =
  | "runbook"
  | "within_threshold"
  | "above_threshold"
  | "loss_unknown"
  | "fleet_level"
  | "person";

/** A person, group or audience a decision was asked of; `name` null when the viewer may not see it. */
export interface CtemCaseGateRecipient {
  type: "user" | "group" | "company" | "admins" | string;
  id?: string;
  name?: string | null;
}

/**
 * The decision record of one gate (#1518, `case_gate_records.resolve`):
 * the decision row joined with the case's `gate` events, so an answered
 * decision reads as answered even before the case recorded it.
 */
export interface CtemCaseGateRecord {
  key: string;
  /** Its work item's title, the name the page shows: a decision outside the gate catalog (#2782), or a re-test on another platform (#6849). */
  title?: string | null;
  phase: string | null;
  status: CtemCaseGateStatus;
  asked_at: string | null;
  asked_of: CtemCaseGateRecipient | null;
  asked_by_agent: { id: string; name: string | null } | null;
  deadline: string | null;
  answered_at: string | null;
  answered_by: { id: string; name: string | null } | null;
  /** Who gave the answer on that person's behalf, on a decision card alone (#7396). */
  acted_by?: { id: string; name: string | null } | null;
  /** The channel the answer came from (`decision_router.SURFACES`). */
  surface: string | null;
  option: { key: string; label: string | null } | null;
  comment: string | null;
  reason: { kind: CtemCaseGateReasonKind; runbook?: string } | null;
  passed_at: string | null;
  /** When a cancelled decision was withdrawn (#4805); absent on an older API. */
  cancelled_at?: string | null;
  wait_seconds: number | null;
  decision_id: string | null;
  work_item_id: string | null;
  /**
   * On a waiting record: whether an open decision item of the gate exists for anyone (#1954).
   * False: the gate reads waiting but no decision was filed, so nobody can answer it. Absent on an older API.
   */
  decision_filed?: boolean | null;
  /** False while the answer is on the decision but no `gate answered` event is on the case yet. */
  recorded_on_case: boolean;
  /** The first later event of the case: its kind, and `from` / `to` as the history stores them (a state's new value, a gate key and its outcome). */
  next: {
    at: string;
    kind: string | null;
    from?: string | null;
    to?: string | null;
    headline: string | null;
    actor_type: string | null;
    actor_name: string | null;
  } | null;
}

/** One open decision card of a case keyed outside the gate catalog (#5740, `gate_order.case_decisions`). */
export interface CtemCaseDecisionCard {
  work_item_id: string;
  key: string;
  title: string | null;
  family: "execution_fault" | "pir_desk" | "detection_gap" | "rule_change" | string;
  /** True while the card waits for a person; false once answered and not yet done or cancelled. */
  waiting: boolean;
  asked_at: string | null;
  /** When a card that no longer waits was answered (#7396); absent on an older API. */
  answered_at?: string | null;
  /** The person whose answer it is; `name` null when only a raw id is known. */
  answered_by?: { id: string; name: string | null } | null;
  /** Who gave the answer on that person's behalf; null when the person answered. */
  acted_by?: { id: string; name: string | null } | null;
  deadline: string | null;
  overdue?: boolean;
  /** A PIR desk card's scope (#5875): `hunt` is a decision of its hunting case; `filing` decides a filing outside cases. */
  scope?: "hunt" | "filing" | null;
}

/** Whether a decision card is a decision of the case: every card but a PIR desk filing card (#5875). */
export function isCaseDecisionCard(card: Pick<CtemCaseDecisionCard, "family" | "scope">): boolean {
  return card.family !== "pir_desk" || card.scope === "hunt";
}

/** `owner_fleet` of a case: `active` false when no active fleet owns it (#1390). */
export interface CtemCaseOwnerFleet {
  slug: string;
  name: string;
  active: boolean;
  fleet_id?: string | null;
}

/**
 * When the shared cases were last recomputed from the source products, with no
 * user action (dev-docs/ctem-cases.md s.4.3), and the products that did not
 * answer since. Absent on an API older than the automatic recompute.
 */
export interface CtemCasesFreshness {
  updated_at: string | null;
  missing: string[];
  missing_at: string | null;
}

export interface CtemCaseList {
  vertical: string;
  counts: Record<CtemCaseState, number>;
  cases: CtemCaseSummary[];
  details_unavailable: string[];
  /** Why each product of `details_unavailable` did not answer (#1852): rejected, too_large, timeout, not_connected, unavailable. */
  details_unavailable_reasons?: Record<string, string>;
  ticketing?: CtemTicketingTarget;
  freshness?: CtemCasesFreshness;
  /** The English label of each trigger path, in the trigger model's order (#2556): translated by its key. */
  signal_types?: Record<string, string>;
  /** The teams the caller manages or belongs to (#5271): a case one of them owns is "Mine". */
  my_team_ids?: string[];
}

export interface CtemCaseUpdate {
  state?: CtemCaseState;
  owner_user_id?: string;
  /** A team (#5246): the case goes to that platform group alone, no person owner kept (#5271). */
  owner_group_id?: string;
  clear_owner?: boolean;
  due_at?: string;
  reason?: string;
  evidence?: string;
  accepted_until?: string;
  note?: string;
  /** How a move to resolved closes the case: "dismissed" is a person's own (#2252). */
  resolution_kind?: string;
  /** One case only (#7345): the fixed version a person read, of which product and where. */
  fixed_version?: string;
  fixed_version_product?: string;
  fixed_version_source?: string;
}

/** Why no fixed version can be recorded on a case by hand (`person_fix.refusal`, #7345); null when one can. */
export type CtemCaseFixRefusal = "not_by_version" | "closed" | "named_by_source";

/** The `detail` of a refused fixed version (`person_fix.refused_detail`, #7345); `fix`: the version a source names. */
export interface CtemCaseFixRefused {
  code: CtemCaseFixRefusal | "invalid_version" | "limit";
  message: string;
  fix: string | null;
}

/** The fixed version a person recorded and what the sources name beside it (`person_fix.view`, #7345). */
export interface CtemCaseFixedVersionEntry {
  refusal: CtemCaseFixRefusal | null;
  person: { version: string; product: string | null; source: string | null; by: string; at: string } | null;
  named_by_sources: string[];
}

/** A validation a person records on a case (`POST /ctem-cases/{id}/validations`, #7345). */
export interface CtemCaseValidationInput {
  provider: string;
  kind: string;
  ref: string;
  result: "passed" | "failed";
  evidence_type: "remediation" | "validation";
  note?: string;
}

/** The answer of a bulk change: the cases written, and each refused one with its rule. */
export interface CtemCaseBulkResult {
  updated: string[];
  failed: { id: string; reason: string }[];
}

export function isRestrictedIssue(issue: CtemCaseIssue): issue is CtemCaseRestrictedIssue {
  return issue.restricted === true;
}

/**
 * A read the server refused (an HTTP answer such as a 404) is one request per
 * view (#11999): no automatic retry. An outage (the backend unreachable) keeps
 * the app's outage policy, so the sections catch up once the backend answers.
 */
export function ctemCasesRetry(failureCount: number, error: unknown): boolean {
  return isNetworkError(error) ? retryQuery(failureCount, error) : false;
}

/**
 * The poll stops after a read the server refused (#11999): the section's Retry
 * reads again, never a request every 30 s. After an outage the poll goes on,
 * so the sections never freeze on data read before it.
 */
export function ctemCasesPollInterval(status: "pending" | "error" | "success", error?: unknown): number | false {
  return status === "error" && !isNetworkError(error) ? false : REFETCH_INTERVAL_SLOW;
}

/** The query key of the Cases list (`useCtemCases`). */
export const CTEM_CASE_LIST_KEY = ["ctem-cases", "list"] as const;

/**
 * The list row of one case, when the Cases list is in the query cache (#1986):
 * the case page draws its header from it while the case itself is read.
 */
export function cachedCaseSummary(list: CtemCaseList | undefined, id: string | undefined): CtemCaseSummary | undefined {
  return id ? list?.cases?.find((c) => c.id === id) : undefined;
}

/** Most cases one `GET /ctem-cases` page returns (`MAX_PAGE` in backend/app/services/ctem/cases/cases_store.py). */
export const CTEM_CASES_PAGE = 200;

/**
 * Every case of one `GET /ctem-cases` read, across its pages (#2377): the API caps a page at
 * {@link CTEM_CASES_PAGE}. The first page's counts by state cover every case of the read (the
 * hooks pass no state, owner or priority filter), so their sum is the total; the other pages are
 * read in parallel, one round trip more for every 200 cases, never one after the other. A case
 * seen on two pages (a recompute between two reads) is kept once. The demo copies (#3475) are
 * listed but in no count, so a read with `include_demo=true` whose last page comes back full goes
 * on reading, one page at a time, until a page comes back shorter than {@link CTEM_CASES_PAGE}; a
 * read without it stops at the counted total.
 */
export async function readAllCtemCases(query = ""): Promise<CtemCaseList> {
  const path = (offset: number) => `/ctem-cases?limit=${CTEM_CASES_PAGE}&offset=${offset}${query ? `&${query}` : ""}`;
  const first = await api.get<CtemCaseList>(path(0));
  const total = Object.values(first.counts ?? {}).reduce((sum, n) => sum + (n ?? 0), 0);
  const withDemo = query.includes("include_demo=true");
  if (first.cases.length < CTEM_CASES_PAGE || (!withDemo && total <= CTEM_CASES_PAGE)) return first;
  const offsets: number[] = [];
  for (let offset = CTEM_CASES_PAGE; offset < total; offset += CTEM_CASES_PAGE) offsets.push(offset);
  const rest = await Promise.all(offsets.map((offset) => api.get<CtemCaseList>(path(offset))));
  // Rows past the counts (the demo copies): read on until a page is short.
  let next = CTEM_CASES_PAGE * (offsets.length + 1);
  while (withDemo && (rest.length ? rest[rest.length - 1] : first).cases.length >= CTEM_CASES_PAGE) {
    rest.push(await api.get<CtemCaseList>(path(next)));
    next += CTEM_CASES_PAGE;
  }
  const seen = new Set<string>();
  const cases: CtemCaseSummary[] = [];
  for (const page of [first, ...rest]) {
    for (const c of page.cases ?? []) {
      if (seen.has(c.id)) continue;
      seen.add(c.id);
      cases.push(c);
    }
  }
  return { ...first, cases };
}

/** `ids` cut in runs of at most `size` (a bulk route takes 200 case ids a call). */
export function chunkIds(ids: string[], size = CTEM_CASES_PAGE): string[][] {
  const runs: string[][] = [];
  for (let i = 0; i < ids.length; i += size) runs.push(ids.slice(i, i + size));
  return runs;
}

/** Every case the caller sees, every page read (#2377). */
export function useCtemCases(options?: {
  /**
   * A section of a larger page (the command center Cases row) passes `false`:
   * a failed read then stays in its own line with a Retry instead of handing
   * the whole page to the error boundary.
   */
  throwOnError?: boolean;
  /**
   * `false` until the list is needed: the case page reads it only for the
   * Merge dialog (#1986), never on open; a list already in the cache shows at once.
   */
  enabled?: boolean;
  /** Administrators' hidden route `?c_demo=1` (#3475, #3549): the demo copies join the list. */
  includeDemo?: boolean;
}) {
  const includeDemo = options?.includeDemo === true;
  return useQuery<CtemCaseList>({
    // The default list keeps its key (other pages read it from the cache); the demo list has its own.
    queryKey: includeDemo ? [...CTEM_CASE_LIST_KEY, "demo"] : CTEM_CASE_LIST_KEY,
    queryFn: () => readAllCtemCases(includeDemo ? "include_demo=true" : ""),
    enabled: options?.enabled ?? true,
    retry: ctemCasesRetry,
    refetchInterval: (query) => ctemCasesPollInterval(query.state.status, query.state.error),
    placeholderData: keepPreviousData,
    ...(options?.throwOnError === false ? { throwOnError: false } : {}),
  });
}

/** What a page's cases are about: one asset or one asset group by id (#5204, #6688), or one primary asset by name. */
export interface CtemCasesScope {
  assetId?: string;
  assetGroup?: string;
  primaryAsset?: string;
}

/** A page of a server-paged case table: the API's `total` counts the whole filtered read (#5204). */
type CtemCasePage = CtemCaseList & { total?: number };

/** The search, the statuses and the sort of the cases table of one inventory page. */
export interface CtemScopedCasesQuery {
  q: string;
  states: readonly string[];
  /** A sort key of the Cases list; none = by priority, the order of the cases list the API builds. */
  sort: { key: string; direction: "asc" | "desc" } | null;
}

/**
 * The Cases list read (#6141) narrowed to an inventory object (#7307): the same statuses, search, sorts and counts as
 * the Cases page, over the cases on that object alone. `open_only` is not used: it keeps accepted and mitigated cases.
 */
function scopedCasesParams(scope: CtemCasesScope, query: CtemScopedCasesQuery): string {
  const params = new URLSearchParams(
    ctemCasesListParams({
      scope: "all",
      toggles: [],
      filters: { status: query.states },
      q: query.q,
      sort: query.sort ?? { key: "priority", direction: "desc" },
      group: null,
    }),
  );
  if (scope.assetId) params.set("asset_id", scope.assetId);
  if (scope.assetGroup) params.set("asset_group", scope.assetGroup);
  if (scope.primaryAsset?.trim()) params.set("primary_asset", scope.primaryAsset.trim());
  return params.toString();
}

/**
 * One page of the cases on an asset (an issue the caller sees is about it, #1178), on any asset of an asset group, or
 * reaching a primary asset (#1980 S2), each case once: filtered, sorted, counted by status and paged on the server.
 */
export function useCtemScopedCases(scope: CtemCasesScope, query: CtemScopedCasesQuery, page: { offset: number; limit: number }) {
  const params = scopedCasesParams(scope, query);
  return useQuery<CtemCasesListPage>({
    queryKey: ["ctem-cases", "scoped", params, page.offset, page.limit],
    queryFn: () => api.get(`/ctem-cases?limit=${page.limit}&offset=${page.offset}&${params}`),
    // Never read without its object: the answer would be every case.
    enabled: Boolean(scope.assetId || scope.assetGroup || scope.primaryAsset?.trim()),
    placeholderData: keepPreviousData,
    retry: ctemCasesRetry,
    throwOnError: false,
  });
}

/** Every case the table's filters keep, in its sort, read page by page: the CSV export (#5204). */
export async function readEveryScopedCase(scope: CtemCasesScope, query: CtemScopedCasesQuery): Promise<CtemCaseSummary[]> {
  return readEveryMatch(scopedCasesParams(scope, query));
}

/**
 * The state of the Cases list as the server pages it (#6141): its scope (`?state=`), toggles (`?c_quick=`),
 * filters (`c_f_*`), search, sort and grouping. The list used to read every case to show 25 (ctem.one: 1,328
 * cases in 7 parallel pages of about 460 KB, the database primary pinned); it now reads one page.
 */
export interface CtemCasesListQuery {
  scope: string;
  toggles: readonly string[];
  filters: Record<string, readonly string[]>;
  q: string;
  sort: { key: string; direction: "asc" | "desc" } | null;
  group: string | null;
  includeDemo?: boolean;
  /** The Kanban's columns (`state` or `phase`): the server counts every match per column (`column_counts`). */
  columns?: "state" | "phase" | null;
}

/** One page of the Cases list with the counts its chips, its Filters panel and its group headers draw (#6141). */
export type CtemCasesListPage = CtemCasePage & {
  chip_counts?: Record<string, number>;
  facet_counts?: Record<string, Record<string, number>>;
  group_counts?: Record<string, number>;
  /** Every match per Kanban column, when the read named its `columns` (UX r1 B1 on #6147). */
  column_counts?: Record<string, number>;
};

/** The query string of a Cases list read (`GET /ctem-cases` server mode, #6141), without limit and offset. */
export function ctemCasesListParams(query: CtemCasesListQuery): string {
  const params = new URLSearchParams({ scope: query.scope });
  if (query.toggles.length) params.set("quick", query.toggles.join(","));
  for (const [key, values] of Object.entries(query.filters).sort(([a], [b]) => a.localeCompare(b))) {
    for (const value of values) params.append("f", `${key}:${value}`);
  }
  if (query.q.trim()) params.set("q", query.q.trim());
  if (query.sort) {
    params.set("list_sort", query.sort.key);
    params.set("list_order", query.sort.direction);
  }
  if (query.group) params.set("group", query.group);
  if (query.columns) params.set("columns", query.columns);
  if (query.includeDemo) params.set("include_demo", "true");
  return params.toString();
}

/** One page of the Cases list, filtered, sorted, counted and paged by the server: one request (#6141). */
export function useCtemCasesListPage(query: CtemCasesListQuery, page: { offset: number; limit: number }) {
  const params = ctemCasesListParams(query);
  return useQuery<CtemCasesListPage>({
    queryKey: [...CTEM_CASE_LIST_KEY, "page", params, page.offset, page.limit],
    queryFn: () => api.get(`/ctem-cases?limit=${page.limit}&offset=${page.offset}&${params}`),
    retry: ctemCasesRetry,
    refetchInterval: (q) => ctemCasesPollInterval(q.state.status, q.state.error),
    placeholderData: keepPreviousData,
  });
}

/** Every case of the Cases list's state, in its order, read on demand: its CSV export (#6141). */
export async function readEveryListCase(query: CtemCasesListQuery): Promise<CtemCaseSummary[]> {
  return readEveryMatch(ctemCasesListParams({ ...query, group: null, columns: null }));
}

/**
 * Every case a filtered `GET /ctem-cases` read matches, in its order (#6141): pages of 200 up to its
 * `total`, the matches of the filters alone (the counts by state cover every case the caller sees).
 */
async function readEveryMatch(params: string): Promise<CtemCaseSummary[]> {
  const path = (offset: number) => `/ctem-cases?limit=${CTEM_CASES_PAGE}&offset=${offset}&${params}`;
  const first = await api.get<CtemCasesListPage>(path(0));
  // `total` counts the matches of the list's state, never every case the caller sees.
  const total = first.total ?? first.cases.length;
  const offsets: number[] = [];
  for (let offset = CTEM_CASES_PAGE; offset < total; offset += CTEM_CASES_PAGE) offsets.push(offset);
  const rest = await Promise.all(offsets.map((offset) => api.get<CtemCasesListPage>(path(offset))));
  const seen = new Set<string>();
  return [first, ...rest].flatMap((page) => page.cases ?? []).filter((c) => (seen.has(c.id) ? false : (seen.add(c.id), true)));
}

/** One loop duration over the cases the caller sees: the median in hours, `null` with no sample. */
interface CtemLoopDuration {
  median_hours: number | null;
  count: number;
}

/** How fast the loop runs (`GET /ctem-cases/measures`, CTEM-30), read from the case history. */
interface CtemLoopMeasures {
  signal_to_case: CtemLoopDuration;
  case_to_validation: CtemLoopDuration;
  case_to_decision: CtemLoopDuration;
  case_to_passing_retest: CtemLoopDuration;
  closed_on_proof: { share: number | null; proven: number; resolved: number };
  case_count: number;
}

/** One open case a phase card lists (`GET /ctem-cases/overview`, #1621). */
export interface CtemCasesOverviewCase {
  id: string;
  title: string;
  state: CtemCaseState;
  priority: CtemCasePriority;
  created_at: string | null;
  updated_at: string | null;
  state_since: string | null;
  waiting_on: { gate: string | null; by: string | null; since: string | null } | null;
  /** The primary asset the case touches among the issues the caller sees; null when none. */
  primary_asset: string | null;
}

/** One CTEM phase of the overview: its open and waiting cases and the five that need attention first. */
interface CtemCasesOverviewPhase {
  open: number;
  waiting: number;
  counts: Record<CtemCaseState, number>;
  top: CtemCasesOverviewCase[];
}

/** A case waiting for a decision, with the gate it waits on. */
export interface CtemCasesOverviewWait {
  case_id: string;
  title: string;
  phase: CtemStageKey | null;
  gate: string | null;
  since: string | null;
}

/**
 * The cases in motion for the command center and the stage pages (#1621): the same
 * visibility as the list, so every count equals the list it links to.
 */
export interface CtemCasesOverview {
  vertical: string;
  counts: Record<CtemCaseState, number>;
  open: number;
  phases: Record<CtemStageKey, CtemCasesOverviewPhase>;
  no_phase_open: number;
  waiting: { count: number; oldest: CtemCasesOverviewWait | null; oldest_hours: number | null; cases: CtemCasesOverviewWait[] };
  funnel: { in_case: number; resolved_window_days: number; resolved_recent: number };
}

export function useCtemCasesOverview() {
  return useQuery<CtemCasesOverview>({
    queryKey: ["ctem-cases", "overview"],
    queryFn: () => api.get("/ctem-cases/overview"),
    retry: ctemCasesRetry,
    refetchInterval: (query) => ctemCasesPollInterval(query.state.status, query.state.error),
    throwOnError: false,
  });
}

export function useCtemLoopMeasures() {
  return useQuery<{ vertical: string; measures: CtemLoopMeasures }>({
    queryKey: ["ctem-cases", "measures"],
    queryFn: () => api.get("/ctem-cases/measures"),
    retry: ctemCasesRetry,
    refetchInterval: (query) => ctemCasesPollInterval(query.state.status, query.state.error),
    throwOnError: false,
  });
}

/** The status of one post-quantum requirement (#3975), the most urgent first. */
export type PqcComplianceStatus = "overdue" | "at_risk" | "migrating" | "ready" | "no_data";

/** A readiness group counted against a requirement. */
interface PqcComplianceGroup {
  group: string;
  endpoints: number;
  case_id: string | null;
  case_state: string | null;
  open: boolean;
}

/** One dated requirement of the post-quantum compliance view (`GET /ctem-cases/pqc-compliance`). */
export interface PqcComplianceRequirement {
  key: string;
  authority: string;
  title: string;
  deadline: string;
  covers: string[];
  reference: string;
  milestone?: { date: string; label: string };
  status: PqcComplianceStatus;
  days_left: number;
  open_endpoints: number;
  accepted_endpoints: number;
  cleared_endpoints: number;
  groups: PqcComplianceGroup[];
  case_ids: string[];
  /** A group's evidence predates the count this requirement reads: read again on its next change. */
  partial: boolean;
}

export interface PqcCompliance {
  as_of: string;
  at_risk_days: number;
  requirements: PqcComplianceRequirement[];
  counts: Record<PqcComplianceStatus, number>;
  groups: { total: number; open: number; endpoints: number; unknown: number };
  measured: Record<string, number>;
}

/** The post-quantum compliance view (#3975): each requirement, its deadline and its status. */
export function useCtemPqcCompliance() {
  return useQuery<PqcCompliance>({
    queryKey: ["ctem-cases", "pqc-compliance"],
    queryFn: () => api.get("/ctem-cases/pqc-compliance"),
    retry: ctemCasesRetry,
    refetchInterval: (query) => ctemCasesPollInterval(query.state.status, query.state.error),
    throwOnError: false,
  });
}

/** The audit export of the post-quantum compliance view (#3975), saved as a JSON file. */
export function useExportPqcComplianceEvidence() {
  return useMutation<{ filename: string }, Error, void>({
    mutationFn: async () => {
      const { blob, filename } = await api.download("/ctem-cases/pqc-compliance/evidence");
      const resolved = filename ?? "pqc-compliance-evidence.json";
      saveBlobAs(blob, resolved);
      return { filename: resolved };
    },
  });
}

/** The read period while the device list is read behind (#6303): the read takes one to seven seconds. */
const CTEM_CASE_DEVICES_POLL_MS = 2_000;
/** The read period after a failed device read: the server waits 30 s before it reads again. */
const CTEM_CASE_DEVICES_RETRY_MS = 35_000;

/**
 * How soon the case page reads the case again for its device list (#6303): soon while a newer list is on its way,
 * later after a failed read, never once the list is up to date.
 */
export function ctemCaseDevicesPollInterval(list: CtemCaseDeviceList | undefined, status: "pending" | "error" | "success"): number | false {
  if (status === "error" || !list || list.state === "current") return false;
  return list.state === "failed" ? CTEM_CASE_DEVICES_RETRY_MS : CTEM_CASE_DEVICES_POLL_MS;
}

/** How long after its creation a case without a CVSS is read again, waiting for its enrichment (#2630). */
const CTEM_CASE_ENRICHMENT_WINDOW_MS = 120_000;
/** The read period inside that window: the enrichment lands seconds after the creation. */
const CTEM_CASE_ENRICHMENT_POLL_MS = 3_000;

/**
 * The case page reads the case again while its enrichment may still land (#2630):
 * a case created less than {@link CTEM_CASE_ENRICHMENT_WINDOW_MS} ago with no
 * `max_cvss` yet is read every {@link CTEM_CASE_ENRICHMENT_POLL_MS}, so the CVSS
 * written after the creation shows without a reload. Any other case is not polled.
 * A case whose CVE facts are unread for this reader is polled the same way, inside the
 * same bounded window: the enrichment can still make them readable (UX round 1 on #2645, B1).
 */
export function ctemCasePollInterval(
  data: Pick<CtemCaseSummary, "max_cvss" | "created_at" | "aggregates_restricted"> | undefined,
  status: "pending" | "error" | "success",
  now: number,
): number | false {
  if (status === "error" || !data || data.max_cvss != null || data.aggregates_restricted === true || !data.created_at) return false;
  const created = Date.parse(data.created_at);
  if (Number.isNaN(created)) return false;
  return now - created < CTEM_CASE_ENRICHMENT_WINDOW_MS ? CTEM_CASE_ENRICHMENT_POLL_MS : false;
}

/** Why the Max CVSS card shows what it shows (UX round 1 on #2645, B1). */
export type CtemCaseMaxCvssBasis = "case" | "visible_issues" | "restricted" | "facts_unread" | "not_scored";

/**
 * The Max CVSS of the case page, always in agreement with the issues drawn on the same page
 * (UX round 1 on #2645, B1): the case's own `max_cvss` when it is written; else, with readable
 * aggregates, the highest CVSS of the open visible issues; else "-" with its reason. "Not scored"
 * is said only when no open visible issue carries a CVSS and no member's CVE facts are unread.
 */
export function ctemCaseMaxCvss(
  kase: Pick<CtemCaseDetail, "max_cvss" | "aggregates_restricted" | "members_facts_unread" | "issues">,
): { value: number | null; basis: CtemCaseMaxCvssBasis } {
  if (kase.max_cvss != null) return { value: kase.max_cvss, basis: "case" };
  if (kase.aggregates_restricted === true) return { value: null, basis: "restricted" };
  const visible = (kase.issues ?? [])
    .filter((issue): issue is CtemCaseVisibleIssue => !isRestrictedIssue(issue) && issue.open)
    .map((issue) => issue.cvss)
    .filter((cvss): cvss is number => typeof cvss === "number");
  if (visible.length > 0) return { value: Math.max(...visible), basis: "visible_issues" };
  return { value: null, basis: (kase.members_facts_unread ?? 0) > 0 ? "facts_unread" : "not_scored" };
}

export function useCtemCase(id: string | undefined) {
  return useQuery<CtemCaseDetail>({
    queryKey: ["ctem-cases", "case", id],
    // #6303: the last device list read, dated, never a wait of several seconds for a new one.
    queryFn: () => api.get(`/ctem-cases/${id}?kept_devices=true`),
    enabled: Boolean(id),
    refetchInterval: (query) => {
      const devices = ctemCaseDevicesPollInterval(query.state.data?.device_list, query.state.status);
      // A running check never slows the read of a device list on its way (#7377, #6303).
      if (query.state.data?.check?.last?.state === "running") return Math.min(CTEM_CASE_CHECK_POLL_MS, devices || CTEM_CASE_CHECK_POLL_MS);
      return devices || ctemCasePollInterval(query.state.data, query.state.status, Date.now());
    },
    // An unknown case, or one the caller sees nothing of (#11613), is a 404
    // the page shows as NotFoundState, never the ErrorBoundary.
    ...notFoundIsOrdinary,
  });
}

/** One fleet run a case event started (`CaseRunEntry`, `GET /fleets/case-runs/{id}`, #915). */
export interface CtemCaseRun {
  id: string;
  agent_id: string;
  agent_name: string | null;
  status: string;
  created_at: string;
  completed_at: string | null;
  outcome: string;
}

/**
 * The fleet runs working on one case, oldest first, the ones the caller may
 * see. Only with agentic AI licensed (`enabled`): the route is gated like the
 * other fleet reads. Polled while a run is in flight so steps show live.
 */
export function useCtemCaseRuns(id: string | undefined, enabled: boolean) {
  return useQuery<{ case_id: string; runs: CtemCaseRun[] }>({
    queryKey: ["ctem-cases", "runs", id],
    queryFn: () => api.get(`/fleets/case-runs/${id}`),
    enabled: Boolean(id) && enabled,
    refetchInterval: (query) => (query.state.data?.runs.some((r) => r.outcome === "active") ? 10_000 : REFETCH_INTERVAL_SLOW),
    ...notFoundIsOrdinary,
  });
}

/** Why no chat about a case can open (backend `case_chat.REASONS`, #4629). */
export type CtemCaseChatReason = "no_owner" | "no_orchestrator" | "agent_unavailable" | "chat_disabled";

/** Who a chat about a case opens with: the owning fleet's orchestrator, or why none can (#4629). */
export interface CtemCaseChatTarget {
  available: boolean;
  reason: CtemCaseChatReason | null;
  fleet_id: string | null;
  fleet_name: string | null;
  agent_id: string | null;
  agent_name: string | null;
}

export function useCtemCaseChatTarget(id: string | undefined, enabled = true) {
  return useQuery<CtemCaseChatTarget>({
    queryKey: ["ctem-cases", "case", id, "chat"],
    queryFn: () => api.get(`/ctem-cases/${id}/chat`),
    enabled: Boolean(id) && enabled,
    ...notFoundIsOrdinary,
  });
}

/** Start a conversation about the case with the agent that runs it, bound to the case (#4629). */
export function useStartCtemCaseChat(id: string) {
  return useMutation<CtemCaseChatTarget & { conversation_id: string }, Error, void>({
    mutationFn: () => api.post(`/ctem-cases/${id}/chat`, {}),
  });
}

/** Ask for a check of an open case now (#7377); read again whatever the answer, so a refusal shows its reason. */
export function useCheckCtemCase(id: string) {
  const qc = useQueryClient();
  return useMutation<CtemCaseCheck, Error, void>({
    mutationFn: () => api.post(`/ctem-cases/${id}/check`, {}),
    onSettled: () => qc.invalidateQueries({ queryKey: ["ctem-cases", "case", id] }),
  });
}

/**
 * What a write answers, on the case page at once (#7345). The answer holds less than `GET /ctem-cases/{id}`: no
 * devices, no next step, a history without its actors' types. It goes over the case held, whose history stays,
 * and the whole case is read again; a case never read is left to its first read.
 */
function keepCaseWritten(qc: QueryClient, id: string, data: CtemCaseDetail) {
  const queryKey = ["ctem-cases", "case", id];
  qc.setQueryData<CtemCaseDetail>(queryKey, (held) => held && { ...held, ...data, history: held.history });
  void qc.invalidateQueries({ queryKey, exact: true });
}

/** `drawsErrors`: the caller draws every refusal itself, so no second, global toast (#7345). */
export function useUpdateCtemCase(id: string, { drawsErrors = false }: { drawsErrors?: boolean } = {}) {
  const qc = useQueryClient();
  return useMutation<CtemCaseDetail, Error, CtemCaseUpdate>({
    mutationFn: (body) => api.patch(`/ctem-cases/${id}`, body),
    meta: { suppressGlobalErrorToast: drawsErrors },
    onSuccess: (data) => {
      keepCaseWritten(qc, id, data);
      void qc.invalidateQueries({ queryKey: ["ctem-cases", "list"] });
      // A case accepted, corrected or reopened changes its accepted risk (#6744).
      void qc.invalidateQueries({ queryKey: ["ctem-accepted-risks"] });
    },
  });
}

/** Record a validation on a case (#7345); the answer is the case it left, resolved or not. */
export function useRecordCtemCaseValidation(id: string) {
  const qc = useQueryClient();
  return useMutation<CtemCaseDetail, Error, CtemCaseValidationInput>({
    mutationFn: (body) => api.post(`/ctem-cases/${id}/validations`, body),
    // The dialog draws the refusal itself: no second, global toast.
    meta: { suppressGlobalErrorToast: true },
    onSuccess: (data) => {
      keepCaseWritten(qc, id, data);
      void qc.invalidateQueries({ queryKey: ["ctem-cases", "list"] });
    },
  });
}

/** The owner confirms the data context: only then is it written to the case's OpenCRQ scenario (#3879). */
export function useConfirmCtemCaseDataContext(id: string) {
  const qc = useQueryClient();
  return useMutation<{ status: string }, Error, { groups: CtemDataContextConfirmedGroup[] }>({
    mutationFn: (body) => api.post(`/ctem-cases/${id}/data-context/confirm`, body),
    meta: { suppressGlobalErrorToast: true },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["ctem-cases", "case", id] });
      void qc.invalidateQueries({ queryKey: ["ctem-cases", "list"] });
    },
  });
}

/** Replace a case's ticket that no longer exists (#3174): link an existing ticket by key, or open a new one without. */
export function useRelinkCtemCaseTicket(id: string) {
  const qc = useQueryClient();
  return useMutation<CtemCaseDetail, Error, { key?: string }>({
    mutationFn: (body) => api.post(`/ctem-cases/${id}/ticket/relink`, body),
    // The notice draws the refusal as the key field's error: no second, global toast (UX round 2 on #3180, B1).
    meta: { suppressGlobalErrorToast: true },
    onSuccess: (data) => {
      keepCaseWritten(qc, id, data);
      void qc.invalidateQueries({ queryKey: ["ctem-cases", "list"] });
    },
  });
}

/**
 * A person opens the case's ticket from the case page (#5149): at any open stage, no Mobilize decision, the
 * Community Edition path. 422 `{code, message}` (`not_connected`, `not_opened`) when nothing was opened.
 */
export function useOpenCtemCaseTicket(id: string) {
  const qc = useQueryClient();
  return useMutation<CtemCaseDetail, Error, void>({
    mutationFn: () => api.post(`/ctem-cases/${id}/ticket/open`, {}),
    meta: { suppressGlobalErrorToast: true },
    onSuccess: (data) => {
      keepCaseWritten(qc, id, data);
      void qc.invalidateQueries({ queryKey: ["ctem-cases", "list"] });
    },
  });
}

/** One case's status changed from the list (the Kanban's drop, #1503): the case id goes with the change. */
export function useMoveCtemCase() {
  const qc = useQueryClient();
  return useMutation<CtemCaseDetail, Error, CtemCaseUpdate & { id: string }>({
    mutationFn: ({ id, ...body }) => api.patch(`/ctem-cases/${id}`, body),
    onSuccess: (data, { id }) => {
      keepCaseWritten(qc, id, data);
      void qc.invalidateQueries({ queryKey: ["ctem-cases", "list"] });
    },
  });
}

/** One change applied to several cases (the list's bulk actions, S5c of #11545). */
export function useBulkUpdateCtemCases() {
  const qc = useQueryClient();
  return useMutation<CtemCaseBulkResult, Error, CtemCaseUpdate & { case_ids: string[] }>({
    // The route takes 200 ids a call: a larger selection is sent in runs, one after the other (#2377).
    mutationFn: async ({ case_ids, ...change }) => {
      const merged: CtemCaseBulkResult = { updated: [], failed: [] };
      for (const ids of chunkIds(case_ids)) {
        const result = await api.post<CtemCaseBulkResult>("/ctem-cases/bulk", { ...change, case_ids: ids });
        merged.updated.push(...(result.updated ?? []));
        merged.failed.push(...(result.failed ?? []));
      }
      return merged;
    },
    onSuccess: () => qc.invalidateQueries({ queryKey: ["ctem-cases"] }),
  });
}

/** What one case delete removes (`CaseDeletion.summary` in backend/app/services/ctem/cases/case_delete.py, #1723). */
interface CtemCaseDeletion {
  id: string;
  title: string;
  state: CtemCaseState;
  opened_by: CtemCaseOpenedBy;
  members: number;
  events: number;
  /** Open work items of the case, cancelled with a note. */
  work_items: string[];
  /** Armed timers of the case, cancelled. */
  timers: string[];
  /** Signals of the case, sent back to the scope gate. */
  signals: string[];
}

export interface CtemCaseDeleteResult {
  dry_run: boolean;
  count: number;
  cases: CtemCaseDeletion[];
  unknown: string[];
}

/**
 * Delete cases, administrators only (POST /ctem-cases/bulk-delete, #1723): `dry_run` answers
 * what would go and writes nothing; the real delete refreshes every case read. A refusal
 * (a 409 while a recompute holds the lock, a 500) is shown once, by the caller: the dialog
 * line for the dry run, the "Delete failed" toast for the delete, never the global toast too.
 */
export function useDeleteCtemCases() {
  const qc = useQueryClient();
  return useMutation<CtemCaseDeleteResult, Error, { case_ids: string[]; dry_run: boolean; reason?: string }>({
    // The route takes 200 ids a call: a larger selection is sent in runs, one after the other (#2377),
    // so a recompute lock (409) is met by one run, never by parallel ones.
    mutationFn: async ({ case_ids, ...rest }) => {
      const runs = chunkIds(case_ids);
      if (runs.length <= 1) return api.post<CtemCaseDeleteResult>("/ctem-cases/bulk-delete", { case_ids, ...rest });
      const merged: CtemCaseDeleteResult = { dry_run: rest.dry_run, count: 0, cases: [], unknown: [] };
      for (const ids of runs) {
        const result = await api.post<CtemCaseDeleteResult>("/ctem-cases/bulk-delete", { case_ids: ids, ...rest });
        merged.count += result.count ?? 0;
        merged.cases.push(...(result.cases ?? []));
        merged.unknown.push(...(result.unknown ?? []));
      }
      return merged;
    },
    meta: { suppressGlobalErrorToast: true },
    onSuccess: (result) => {
      if (!result.dry_run) void qc.invalidateQueries({ queryKey: ["ctem-cases"] });
    },
  });
}

/** What an accepted risk did not take from a merge (#6726): each is decided on its own. */
export interface CtemMergeNotCovered {
  name: string;
  devices: string[];
}

/** Merge cases into a surviving one, which keeps its state, owner and history. */
export function useMergeCtemCases() {
  const qc = useQueryClient();
  return useMutation<
    CtemCaseDetail & { not_covered?: CtemMergeNotCovered[] },
    Error,
    { target_id: string; case_ids: string[]; reason?: string }
  >({
    mutationFn: (body) => api.post("/ctem-cases/merge", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["ctem-cases"] }),
  });
}

/** Why a signal opened no case although a person asked (backend scoping/person_choice.py, #7337). */
export type CtemOpeningRefusal = "already_in_case" | "accepted_risk" | "asset_not_running_product";

/** What opening cases by hand does, or would do: a case not created yet has no id in a preview (#7337). */
export interface CtemCaseOpeningResult {
  cases: { id: string | null; title: string; severity: CtemCaseSeverity; created: boolean; signal_ids: string[] }[];
  refused: { signal_id: string; label: string; code: CtemOpeningRefusal; case_id: string | null }[];
}

/** Cases opened by hand: from signals, one per fix, or from what no source reported (#7337). */
export type CtemCaseOpen =
  | { reason: string; signal_ids: string[] }
  | { reason: string; title: string; severity: CtemCaseSeverity; asset_ids: string[]; owner_user_id?: string; owner_group_id?: string };

/** The cases these signals would open or join, nothing written. */
export function useCtemCaseOpeningPreview(signalIds: string[]) {
  return useQuery<CtemCaseOpeningResult>({
    queryKey: ["ctem-cases", "opening-preview", signalIds],
    queryFn: () => api.post("/ctem-cases/preview", { signal_ids: signalIds }),
    enabled: signalIds.length > 0,
    gcTime: 0,
    refetchOnWindowFocus: false,
    retry: ctemCasesRetry,
    throwOnError: false,
  });
}

/** Open cases by hand (#7337); the signals follow, since the ones opened leave the triage. */
export function useOpenCtemCases() {
  const qc = useQueryClient();
  return useMutation<CtemCaseOpeningResult, Error, CtemCaseOpen>({
    mutationFn: (body) => api.post("/ctem-cases", body),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["ctem-signals"] });
      void qc.invalidateQueries({ queryKey: ["ctem-cases"], predicate: (query) => query.queryKey[1] !== "opening-preview" });
    },
    meta: { suppressGlobalErrorToast: true },
  });
}

/** Split open issues out of their cases into a new manual case. */
export function useSplitCtemCase() {
  const qc = useQueryClient();
  return useMutation<CtemCaseDetail, Error, { title: string; issue_ids: string[]; reason?: string }>({
    mutationFn: (body) => api.post("/ctem-cases/split", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["ctem-cases"] }),
  });
}

/** Whether case opening runs, and the confirmed signals that wait for their case (#1951). */
export interface CtemCaseOpening {
  vertical: string;
  on: boolean;
  waiting: number;
}

/** The answer of a change: `draining` when the waiting signals are opening their cases now. */
export interface CtemCaseOpeningChange extends CtemCaseOpening {
  changed: boolean;
  draining: boolean;
}

/** GET /ctem-cases/opening: read by everyone who reads cases; polled while signals wait. */
export function useCtemCaseOpening() {
  return useQuery<CtemCaseOpening>({
    queryKey: ["ctem-cases", "opening"],
    queryFn: () => api.get("/ctem-cases/opening"),
    retry: ctemCasesRetry,
    // While cases open from the waiting signals the count falls: read it again every few seconds.
    refetchInterval: (query) => (query.state.data?.on && query.state.data.waiting > 0 ? 3000 : REFETCH_INTERVAL_SLOW),
  });
}

/** The routing steps of a case owner (#4963), in order, then a person's choice and the rest. */
export const CTEM_CASE_ROUTING_BASES = ["asset_group", "primary_asset", "default", "decider", "person", "other"] as const;
export type CtemCaseRoutingBasis = (typeof CTEM_CASE_ROUTING_BASES)[number];

/** How open cases get their owner (#4963): the default owner setting, its seed, the decide groups, the counts. */
export interface CtemCaseRouting {
  default_owner: string;
  seed: string;
  decide_groups: string[];
  open: number;
  counts: Record<CtemCaseRoutingBasis, number>;
}

/** GET /ctem-cases/routing, administrators only (#4963). */
export function useCtemCaseRouting(enabled = true) {
  return useQuery<CtemCaseRouting>({
    queryKey: ["ctem-cases", "routing"],
    queryFn: () => api.get("/ctem-cases/routing"),
    retry: ctemCasesRetry,
    enabled,
  });
}

/** PUT /ctem-cases/opening, administrators only: pause or resume case opening. */
export function useSetCtemCaseOpening() {
  const qc = useQueryClient();
  return useMutation<CtemCaseOpeningChange, Error, { on: boolean }>({
    mutationFn: (body) => api.put("/ctem-cases/opening", body),
    onSuccess: (data) => {
      qc.setQueryData(["ctem-cases", "opening"], { vertical: data.vertical, on: data.on, waiting: data.waiting });
      void qc.invalidateQueries({ queryKey: ["ctem-cases", "list"] });
    },
  });
}
