// SPDX-License-Identifier: Apache-2.0

/**
 * The why of a loop decision, the same component everywhere it shows
 * (dev-docs/ctem-loop-visibility.md section 3): the state in words as a hot
 * tone ToneBadge (#1267), one sentence built from the decision record's `reason_code` and
 * `reason_params` (the English `reason` line is for agents, never drawn), and
 * the inputs the rule read, labelled. No decision yet reads "Waiting for
 * reconcile"; a decided record whose code this version does not know keeps
 * its chip and says so, never an empty cell.
 */
import { knownSourceName } from "@/components/ui/source-badge";
import { type HotTone, ToneBadge } from "@/components/ui/tone-badge";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import type { CtemDecisionRecord, CtemSignalFilterState, CtemSignalState } from "@/hooks/api/useCtemSignalsApi";
import { useFormatter } from "@/i18n";
import { formatList } from "@/lib/format-list";
import { exactCount, formatCount } from "@/lib/number-format";
import { formatDayIntl } from "@/lib/relative-time";
import { cn } from "@/lib/utils";
import { CRITICALITY_LABELS } from "@/lib/organization-profile";
import { criticalityNextStep, criticalityReason } from "./criticality-rule-text";
import { primaryAssetsRow, thresholdSource, thresholdWithSource } from "./decision-primary-assets";
import { parkedAfterGate } from "./loop-stages";

type Translate = (id: string, values?: Record<string, string | number>) => string;

/** English labels of the signal states, translated where drawn; `case_closed` is a case_opened signal of a closed case (#4241). */
export const SIGNAL_STATE_LABEL: Record<CtemSignalFilterState, string> = {
  new: "New",
  confirmed: "Confirmed",
  // The stored state keeps its name; it reads as what it is, never as a task (Sam, 23 Nov 2026, #1505).
  to_validate: "Unmatched",
  discarded: "Discarded",
  watchlist: "Watchlist",
  case_opened: "Case opened",
  case_closed: "Case closed",
};

/** A signal state in the hot tones of the case states (#1267). */
const SIGNAL_STATE_TONE: Record<CtemSignalFilterState, HotTone> = {
  new: "blue",
  confirmed: "blue",
  to_validate: "neutral",
  discarded: "neutral",
  watchlist: "yellow",
  case_opened: "orange",
  // A closed case is no live work: neutral, as a stopped signal (#4241).
  case_closed: "neutral",
};

/**
 * The sentence of each `reason_code` the reconcile and scope gate writes
 * (backend/app/services/ctem/scoping/scope_gate.py, one per outcome branch), with its
 * ICU params. A backend item that adds a code adds its sentence here and in
 * the four catalogs. @i18n-keys
 */
const REASON_SENTENCE = {
  subject_unresolved: "Not in your inventory",
  dismissed_by_user: "Dismissed by {by}",
  // #7548: set aside by the platform, no person's dismissal; `setAsideSentence` says why when the record does.
  set_aside_by_platform: "Set aside by the platform",
  opened_by_person: "Case opened by {by}: {reason}",
  joined_by_person: "Added to an open case by {by}: {reason}",
  contradicted_by_evidence: "Contradicted by the verdict of its own source",
  contradicted_by_signals: "Contradicted by {count, plural, one {# other signal} other {# other signals}}",
  excluded_by_policy: "Excluded by the policy ({kind}: {value})",
  accepted_risk: "Accepted risk owned by {owner} until {until}",
  score_below_policy: "{score} {value} below the policy minimum {minimum}",
  score_missing: "No score read: {score} held for validation (policy minimum {minimum})",
  internet_exposure_required: "No internet-facing asset, and the policy requires internet exposure",
  primary_asset_below_policy: "No primary asset at or above {minimum}",
  // #6614: several assets carry the name the signal gives, and only one it does not single out is linked.
  asset_name_shared:
    "{assets, plural, one {# asset is} other {# assets are}} named {name}, and the signal does not say if it is the one linked to a primary asset",
  below_severity_floor: "Severity {severity} below the policy minimum {minimum}",
  dev_dependency: "Development or test dependency, not shipped with the product",
  no_risk_scenario: "No risk scenario holds the subject",
  risk_scenario_unreadable: "A risk scenario is required and OpenCRQ could not be read",
  criticality_unknown: "Criticality unknown, below the scope threshold {threshold}",
  below_scope_threshold: "Criticality {criticality} below the scope threshold {threshold}",
  in_scope: "In scope: criticality {criticality} (threshold {threshold}), confidence {confidence}",
  no_dependency: "No primary asset depends on this organization",
  // #5318: an OpenAEV scenario's mitigation regression whose inject targets are in no inventory row.
  regression_targets_unresolved: "Mitigation regression of an OpenAEV scenario whose targets are not in your inventory",
  account_disabled: "Not exposed: the account is disabled",
  repository_not_imported: "Not in scope: the GitHub asset sync leaves out {reason, select, archived {archived repositories} other {forks}}",
  advisory_fork: "Not in scope: a temporary private fork GitHub opens for a security advisory",
  version_not_verified:
    "Version not verified: matched on {assets, plural, one {# asset} other {# assets}} by software name, no running version proven",
  // #5238: every asset running the product reports a version at or above the CVE's fix.
  version_not_affected:
    "Not affected: {assets, plural, one {# asset runs} other {# assets run}} the product at a version at or above its fix",
  // #5777: a host no inventory source has seen past the stale threshold; the source is drawn by its product name (UX r1 B1).
  asset_not_seen:
    "Not relevant: {asset} not seen by {source} for {days, plural, one {# day} other {# days}} (threshold {stale_after_days, plural, one {# day} other {# days}})",
  // #6698: an asset OpenAEV listed as exposed, before and after a port scan answered on it.
  exposure_not_confirmed: "Exposure not confirmed: OpenAEV listed this asset, no conclusive port scan read yet",
  no_open_port:
    "Not exposed: {count, plural, one {{shown} port} other {{shown} ports}} scanned over {protocols}, none open",
  finding_note: "OpenAEV note ({type}): context, not a weakness",
  finding_passive: "Passive OpenAEV observation: seen by third-party lookups only",
  finding_orphan: "OpenAEV finding linked to no asset, host or inject",
  finding_unlinked: "Host to review: OpenAEV linked it to no asset of your inventory",
  finding_unread: "OpenAEV finding not read yet",
  // #7333: a vulnerability named by another catalogue than CVE, with neither a CVE nor a product known, or followed under its CVE.
  no_product_named: "No CVE and no affected product known for this vulnerability yet",
  same_vulnerability: "Same vulnerability as {cve}, which another signal follows",
  // #5183: the PIR desk codes (#4968, #5178) and the join of an open case (#4840, admission.py).
  pir_desk_hunt: "Threat hunted for a PIR: case opened on the threat, reach to your assets not proven yet",
  pir_desk_hits_no_case: "Hits on a threat hunted for a PIR, and no open case of that threat to join",
  joined_open_case: "Joined an open case already covering it",
  // #6328: the open upgrade case covering its fix runs a product none of its assets runs.
  upgrade_asset_not_running_product: "Not joined: none of its assets runs the product of the open upgrade case covering its fix",
  // #5618: a passive sighting that adds nothing to a case resolved on the same key.
  resolved_no_new_fact: "Seen again by a passive lookup with nothing new since its case was resolved",
  // #5902: a signal that adds nothing to a fix scoping settled below the relevance bar.
  settled_not_relevant: "Seen again with nothing new since its case was closed as not relevant to your organization",
  // #6685: the score was not settled, so the close holds the devices it covered.
  not_relevant_same_devices:
    "Seen again on the same devices with nothing new since its case was closed as not relevant to your organization",
  // #6685: several CVEs, some held on a settled score, the others on the devices already covered.
  not_relevant_several_cases: "Seen again with nothing new since its cases were closed as not relevant to your organization",
  // #5961: a member's signal that adds nothing to a case a person closed by decision.
  decided_no_new_fact: "Seen again with nothing new since a person closed its case by decision",
  // #6703: a decision about a flaw holds the devices its case covered.
  decided_same_devices: "Seen again on the same devices with nothing new since a person closed its case by decision",
  // #7440: a silent computer nobody saw active since its case was closed.
  same_silence: "Not seen active since its case was closed",
  accepted_same_devices: "Accepted risk on the same devices, owned by {owner} until {until}",
  accepted_no_new_fact: "Accepted risk owned by {owner} until {until}",
} as const;
const REASON_SENTENCES: Readonly<Record<string, string>> = REASON_SENTENCE;

/**
 * The asset_not_seen sentence when the stored source names no known integration, or none at all
 * (#5777 UX r1 B1): a generic word, never the stored key. @i18n-keys
 */
const ASSET_NOT_SEEN_WITHOUT_NAME = {
  unnamed:
    "Not relevant: {asset} not seen by its inventory source for {days, plural, one {# day} other {# days}} (threshold {stale_after_days, plural, one {# day} other {# days}})",
  empty:
    "Not relevant: {asset} not seen by any inventory source for {days, plural, one {# day} other {# days}} (threshold {stale_after_days, plural, one {# day} other {# days}})",
} as const;

/**
 * A listed asset on which a scan counted an open port OpenAEV has not named yet (#6698 UX r1 B4): its state,
 * reason and next step say the port is open, until the next read of that scan opens the case. @i18n-keys
 */
const OPEN_PORT_UNNAMED = {
  state: "Waiting for port name",
  reason: "Exposure not confirmed: a port scan found an open port, OpenAEV has not named it yet",
  next: "Becomes a case at the next read of this scan, even if the port has no name by then",
} as const;

function awaitsPortName(decision: CtemDecisionRecord | null | undefined): boolean {
  return decision?.reason_code === "exposure_not_confirmed" && decision.reason_params?.open_port === "unnamed";
}

/** #7548: why the platform set a coverage signal aside (`reason_params.why`, `coverage_cases.SET_ASIDE_WHY`). @i18n-keys */
const SET_ASIDE_SENTENCE = {
  case_closed: "Set aside by the platform: a person closed the coverage case of its cause with no action",
  covered_by_inventory: "Set aside by the platform: your inventory holds the OS version from another source",
  version_read: "Set aside by the platform: OpenCRQ now reads the OS version",
} as const;
const SET_ASIDE_SENTENCES: Readonly<Record<string, string>> = SET_ASIDE_SENTENCE;

function setAsideSentence(decision: CtemDecisionRecord): string | undefined {
  return decision.reason_code === "set_aside_by_platform" ? SET_ASIDE_SENTENCES[String(decision.reason_params?.why ?? "")] : undefined;
}

/** #6744: the reason of a signal held by an accepted risk a person gave no end date. @i18n-keys */
const ACCEPTED_NO_END_SENTENCE = {
  accepted_risk: "Accepted risk owned by {owner}, with no end date",
  accepted_same_devices: "Accepted risk on the same devices, owned by {owner}, with no end date",
  accepted_no_new_fact: "Accepted risk owned by {owner}, with no end date",
} as const;
const ACCEPTED_NO_END_SENTENCES: Readonly<Record<string, string>> = ACCEPTED_NO_END_SENTENCE;

/** The backend sends an empty `until` when the accepted risk has no end date (`until_day` in accepted_device.py). */
function acceptedWithNoEnd(decision: CtemDecisionRecord): boolean {
  return Boolean(ACCEPTED_NO_END_SENTENCES[decision.reason_code ?? ""]) && !String(decision.reason_params?.until ?? "").trim();
}

/** #7338: a CVE signal with no CVSS anywhere is weighed on the severity its source gives. @i18n-keys */
const SEVERITY_FOR_CVSS = {
  reason: "Severity {value}, with no CVSS read: below the policy minimum of {minimum}",
} as const;

function weighedOnSeverity(decision: CtemDecisionRecord): boolean {
  return decision.reason_code === "score_below_policy" && typeof decision.reason_params?.value === "string";
}

/** #7338: OpenCRQ is not connected at all, which is no failed read. @i18n-keys */
const OPENCRQ_NOT_CONNECTED = {
  reason: "A risk scenario is required and OpenCRQ is not connected",
  next: "Becomes a case once OpenCRQ is connected and a risk scenario holds it",
} as const;

function needsOpencrqConnected(decision: CtemDecisionRecord): boolean {
  return decision.reason_code === "risk_scenario_unreadable" && Boolean(decision.reason_params?.not_connected);
}

/** The sentence of a record, its variants chosen by the params (a source with no name, an open port with none). */
function reasonSentence(decision: CtemDecisionRecord): string | undefined {
  const code = decision.reason_code;
  if (!code) return undefined;
  if (awaitsPortName(decision)) return OPEN_PORT_UNNAMED.reason;
  if (acceptedWithNoEnd(decision)) return ACCEPTED_NO_END_SENTENCES[code];
  if (weighedOnSeverity(decision)) return SEVERITY_FOR_CVSS.reason;
  if (needsOpencrqConnected(decision)) return OPENCRQ_NOT_CONNECTED.reason;
  if (code !== "asset_not_seen") return setAsideSentence(decision) ?? REASON_SENTENCES[code];
  const source = String(decision.reason_params?.source ?? "").trim();
  if (!source) return ASSET_NOT_SEEN_WITHOUT_NAME.empty;
  return knownSourceName(source) ? REASON_SENTENCE.asset_not_seen : ASSET_NOT_SEEN_WITHOUT_NAME.unnamed;
}

/**
 * What would make a stopped signal a case, per `reason_code` (#874, Sam: "even
 * if the signal is ignored, we should understand why"). Built from the same
 * params as the reason; an in-scope or unknown code has no next step. @i18n-keys
 */
const NEXT_STEP = {
  subject_unresolved: "It stays here until your inventory holds it",
  dismissed_by_user: "Restore it to send it through the loop again",
  set_aside_by_platform: "Restore it to send it through the loop again",
  contradicted_by_evidence: "Becomes a case if a new sighting is not contradicted by its source",
  contradicted_by_signals: "Becomes a case if a new sighting is not contradicted by the other signals",
  excluded_by_policy: "Becomes a case if the policy exclusion is removed",
  accepted_risk: "Becomes a case when the accepted risk ends on {until}",
  score_below_policy: "Becomes a case if {score} reaches {minimum}",
  score_missing: "Decided again once a {score} is read for it",
  internet_exposure_required: "Becomes a case if an internet-facing asset holds it",
  primary_asset_below_policy: "Becomes a case if a primary asset at or above {minimum} holds it",
  asset_name_shared: "Decided again once your inventory or a new sighting tells these assets apart",
  below_severity_floor: "Becomes a case if its severity reaches {minimum}, it is known exploited or its EPSS reaches the policy minimum",
  dev_dependency: "Becomes a case if it is known exploited or critical",
  no_risk_scenario: "Becomes a case once a risk scenario holds it",
  risk_scenario_unreadable: "Becomes a case once OpenCRQ can be read and a risk scenario holds it",
  criticality_unknown: "Becomes a case once an asset at or above {threshold} holds it",
  below_scope_threshold: "Becomes a case if criticality rises to {threshold}",
  no_dependency: "Becomes a case once a primary asset depends on this organization",
  regression_targets_unresolved: "Becomes a case once your inventory holds an asset the scenario targets",
  account_disabled: "Becomes a case if the account is enabled again",
  repository_not_imported: "Decided again once the GitHub asset sync includes {reason, select, archived {archived repositories} other {forks}}",
  version_not_verified: "Becomes a case once an asset reports the affected product with its version",
  version_not_affected: "Becomes a case if an asset reports a version below the fix",
  asset_not_seen: "Decided again once an inventory source sees this host",
  exposure_not_confirmed: "Becomes a case once OpenAEV finds a port open on it",
  no_open_port: "Becomes a case if OpenAEV finds a port open on it",
  finding_note: "Becomes a case if OpenAEV reports a weakness on this host",
  finding_passive: "Becomes a case if an active test confirms it",
  finding_orphan: "Becomes a case if OpenAEV links it to an asset",
  finding_unlinked: "Becomes a case once your inventory holds this exact host",
  finding_unread: "Decided again once OpenAEV can be read",
  no_product_named: "Decided again once OpenCTI names a CVE or an affected product for it",
  same_vulnerability: "Decided with the signal of {cve}",
  // #5183: pir_desk_hunt and joined_open_case are case outcomes, which have no next step.
  pir_desk_hits_no_case: "Joins the case of the threat once that case is open",
  upgrade_asset_not_running_product: "Joins the upgrade case once one of its assets is seen running the product",
  resolved_no_new_fact: "Becomes a case on a new port, service or CVE, an active read showing it open, or a sighting past the quiet period",
  same_silence: "Becomes a case if it is seen active again, then goes silent",
  settled_not_relevant:
    "Becomes a case if it is known exploited, matches a PIR, is proven exploitable, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
  not_relevant_same_devices:
    "Becomes a case if it is reported on another device, is known exploited, matches a PIR, is proven exploitable, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
  not_relevant_several_cases:
    "Becomes a case if it is reported on another device, is known exploited, matches a PIR, is proven exploitable, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
  decided_no_new_fact:
    "Becomes a case if it is known exploited, matches a PIR, is proven exploitable, names a new fixed version, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
  decided_same_devices:
    "Becomes a case if it is reported on another device, is known exploited, matches a PIR, is proven exploitable, names a new fixed version, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
  accepted_same_devices:
    "Becomes a case when the accepted risk ends on {until}, or before if it is reported on another device, is known exploited, matches a PIR, is proven exploitable, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
  accepted_no_new_fact:
    "Becomes a case when the accepted risk ends on {until}, or before if it is known exploited, matches a PIR, is proven exploitable, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
} as const;
const NEXT_STEPS: Readonly<Record<string, string>> = NEXT_STEP;

/** #6685, #6703: the next step of a flaw already known exploited (`reason_params.known_exploited`): that fact opens nothing. @i18n-keys */
const KNOWN_EXPLOITED_STEP = {
  settled_not_relevant:
    "Becomes a case if it matches a PIR, is proven exploitable, its CVSS rises by {cvss_step, number, ::.0} or more, its EPSS rises by {epss_step, number, ::.0} or more, or an affected version is verified on another device",
  not_relevant_same_devices:
    "Becomes a case if it is reported on another device, matches a PIR, is proven exploitable, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
  not_relevant_several_cases:
    "Becomes a case if it is reported on another device, matches a PIR, is proven exploitable, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
  decided_no_new_fact:
    "Becomes a case if it matches a PIR, is proven exploitable, names a new fixed version, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
  decided_same_devices:
    "Becomes a case if it is reported on another device, matches a PIR, is proven exploitable, names a new fixed version, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
  accepted_same_devices:
    "Becomes a case when the accepted risk ends on {until}, or before if it is reported on another device, matches a PIR, is proven exploitable, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
  accepted_no_new_fact:
    "Becomes a case when the accepted risk ends on {until}, or before if it matches a PIR, is proven exploitable, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
} as const;
const KNOWN_EXPLOITED_STEPS: Readonly<Record<string, string>> = KNOWN_EXPLOITED_STEP;

/** #6744: the next step of a signal held by an accepted risk with no end date: no day to wait for. @i18n-keys */
const NO_END_STEP = {
  accepted_risk: "Becomes a case if the accepted risk is ended",
  known_exploited:
    "Becomes a case if it matches a PIR, is proven exploitable, its CVSS rises by {cvss_step, number, ::.0} or more, or its EPSS rises by {epss_step, number, ::.0} or more",
} as const;
const NO_END_STEPS: Readonly<Record<string, string>> = {
  accepted_risk: NO_END_STEP.accepted_risk,
  accepted_same_devices: NEXT_STEP.not_relevant_same_devices,
  accepted_no_new_fact: NEXT_STEP.settled_not_relevant,
};
const NO_END_KNOWN_EXPLOITED_STEPS: Readonly<Record<string, string>> = {
  accepted_same_devices: KNOWN_EXPLOITED_STEP.not_relevant_same_devices,
  accepted_no_new_fact: NO_END_STEP.known_exploited,
};

/** #2542: the lookups that settle a decision (`scope_gate.LOOKUP_SETTLED`); any other one is a read that did not answer. */
const SETTLED_LOOKUPS = new Set(["read", "not needed", "not applicable", "not connected"]);
const FAILED_LOOKUPS = new Set(["OpenCTI did not answer", "no OpenCTI access"]);
/** #7323: OpenCTI is connected and no account could read it (`cve_software.ACCOUNT_LOOKUPS`): not an outage. */
const ACCOUNT_LOOKUPS = new Set(["no reader", "no OpenCTI access"]);

/** #7323: whether a decision waits because no account can read OpenCTI, whatever the state of its signal. */
function lacksOpenctiAccount(decision: CtemDecisionRecord): boolean {
  if (decision.incomplete !== true) return false;
  const { threat_lookup, cve_lookup, fix_lookup, vulnerability_lookup } = decision.reconcile ?? {};
  return [threat_lookup, cve_lookup, fix_lookup, vulnerability_lookup].some((value) => typeof value === "string" && ACCOUNT_LOOKUPS.has(value));
}

/**
 * #2542: whether an unmatched decision waits for an OpenCTI software read: "scheduled" (the
 * retry pass takes it again), else null. #6237: retries never stop, so there is no other state;
 * a signal waiting for OpenCTI is `new` ("Waiting for reconcile") and the page says the outage once.
 * A record of a build before #2542 carries no `incomplete` flag: a failed lookup reads as scheduled.
 */
export function lookupRetry(decision: CtemDecisionRecord | null | undefined): "scheduled" | null {
  if (!decision || decision.reason_code !== "subject_unresolved") return null;
  if (decision.incomplete === false) return null;
  if (decision.incomplete !== true) {
    const reconcile = decision.reconcile ?? {};
    const failed = [reconcile.threat_lookup, reconcile.cve_lookup].some((value) => typeof value === "string" && FAILED_LOOKUPS.has(value));
    if (!failed) return null;
  }
  return "scheduled";
}

/** The level words a record carries (criticality, threshold, confidence), translated before they fill a sentence. */
const LEVEL_LABEL: Record<string, string> = { low: "Low", medium: "Medium", high: "High", critical: "Critical" };
const LEVEL_PARAMS = new Set(["confidence", "severity"]);
/** Those that are a criticality (a severity `minimum` is read before them; a number passes through). */
const CRITICALITY_PARAMS = new Set(["criticality", "threshold", "minimum"]);

/**
 * #4125 UX r1 B1: a vulnerability severity in words, with the severity keys. The bare "Medium"
 * key means a duration in fr/es/ja ("Moyen terme"), so a severity never goes through LEVEL_LABEL. @i18n-keys
 */
const SEVERITY_LEVEL_LABEL = {
  low: "Low (severity)",
  medium: "Medium (severity)",
  high: "High (severity)",
  critical: "Critical (severity)",
} as const;
const SEVERITY_LEVEL_LABELS: Readonly<Record<string, string>> = SEVERITY_LEVEL_LABEL;
/** The reason codes whose `severity` and `minimum` params are vulnerability severities. */
const SEVERITY_REASONS = new Set(["below_severity_floor"]);
/** The reason codes of the criticality rule (#7389), whose sentence names both levels. */
const CRITICALITY_REASONS = new Set(["criticality_unknown", "below_scope_threshold"]);
/** The policy rules whose value and threshold are vulnerability severities. */
export const SEVERITY_RULES = new Set(["vulnerability_severity_min"]);

/** A vulnerability severity in words; anything else goes through levelLabel. */
export function severityLevelLabel(value: unknown, t_i18n: Translate): string | number {
  if (typeof value === "string" && SEVERITY_LEVEL_LABELS[value]) return t_i18n(SEVERITY_LEVEL_LABELS[value]);
  return levelLabel(value, t_i18n);
}

/** #4125: the dependency scopes the dev_dependency check records (`value`, `threshold`), in words. @i18n-keys */
const DEPENDENCY_SCOPE_LABEL = { development: "Development", dev: "Development", test: "Test scope", runtime: "Runtime" } as const;
const DEPENDENCY_SCOPE_LABELS: Readonly<Record<string, string>> = DEPENDENCY_SCOPE_LABEL;

/** The exclusion kinds the gate reads (`reason_params.kind` of excluded_by_policy), in words (#851 UX round 4 B7). @i18n-keys */
const EXCLUSION_KIND_LABEL = { product: "Product", asset_group: "Asset group", tag: "Tag" } as const;
const EXCLUSION_KIND_LABELS: Readonly<Record<string, string>> = EXCLUSION_KIND_LABEL;

/** The lens words, as the trace header draws them. @i18n-keys */
const LENS_LABEL = { inside: "Inside", outside: "Outside", world: "World" } as const;
const LENS_LABELS: Readonly<Record<string, string>> = LENS_LABEL;

/** The policy rules the gate checks (`policy_checks[].rule`), in words. @i18n-keys */
const POLICY_RULE_LABEL = {
  exclusion: "Exclusion",
  accepted_risk: "Accepted risk",
  kev_always_in: "Known exploited always in",
  cvss_min: "CVSS minimum",
  epss_min: "EPSS minimum",
  internet_exposure_required: "Internet exposure required",
  min_primary_asset_criticality: "Primary asset minimum criticality",
  criticality: "Criticality",
  vulnerability_severity_min: "Vulnerability severity minimum",
  dev_dependency: "Development dependency",
  require_risk_scenario: "Risk scenario required",
  finding_class: "OpenAEV finding type",
} as const;
const POLICY_RULE_LABELS: Readonly<Record<string, string>> = POLICY_RULE_LABEL;

/** #4557 UX r1 B1: the classes of an OpenAEV finding (`finding_class` check value and threshold), in words. @i18n-keys */
const FINDING_CLASS_LABEL = {
  note: "Note",
  passive: "Passive observation",
  orphan: "Linked to nothing",
  unlinked: "Host to review",
  // UX r2 B2: its own key, never the shared "Not read yet" (feminine in fr/es).
  unread: "Finding not read yet",
  weakness: "Weakness",
} as const;
const FINDING_CLASS_LABELS: Readonly<Record<string, string>> = FINDING_CLASS_LABEL;

/** An OpenAEV finding class in words; a class this version does not know keeps its name. */
export function findingClassLabel(value: unknown, t_i18n: Translate): string {
  const key = String(value ?? "");
  return FINDING_CLASS_LABELS[key] ? t_i18n(FINDING_CLASS_LABELS[key]) : key;
}

/**
 * #4557 UX r1 B2: the OpenAEV output types a note carries (`reason_params.type` of finding_note,
 * OpenAEV ContractOutputType), in words; an unknown type reads as a generic output, never its raw key. @i18n-keys
 */
const FINDING_TYPE_LABEL = {
  text: "Text",
  number: "Number",
  port: "Port",
  portscan: "Port scan",
  ipv4: "IPv4 address",
  ipv6: "IPv6 address",
  credentials: "Credentials",
  username: "Username",
  asset: "Asset",
  computer: "Computer",
  file: "File",
  action_output: "Action output",
} as const;
const FINDING_TYPE_LABELS: Readonly<Record<string, string>> = FINDING_TYPE_LABEL;

/** An OpenAEV output type in words, "Other output" for a type this version does not name. */
export function findingTypeLabel(value: unknown, t_i18n: Translate): string {
  const key = String(value ?? "").trim().toLowerCase();
  return t_i18n(FINDING_TYPE_LABELS[key] ?? "Other output");
}

/** A level word is translated; a number (a CVSS or EPSS minimum) passes through as it is. */
export function levelLabel(value: unknown, t_i18n: Translate): string | number {
  if (typeof value === "number") return value;
  if (typeof value !== "string" || !value) return "";
  if (LEVEL_LABEL[value]) return t_i18n(LEVEL_LABEL[value]);
  return DEPENDENCY_SCOPE_LABELS[value] ? t_i18n(DEPENDENCY_SCOPE_LABELS[value]) : value;
}

/** A criticality in words, with its own keys: the bare "Medium" means a duration in fr/es/ja (#7389). */
export function criticalityLevelLabel(value: unknown, t_i18n: Translate): string | number {
  const labels: Readonly<Record<string, string>> = CRITICALITY_LABELS;
  return typeof value === "string" && labels[value] ? t_i18n(labels[value]) : levelLabel(value, t_i18n);
}

function lensLabel(value: unknown, t_i18n: Translate): string {
  const lens = String(value);
  return LENS_LABELS[lens] ? t_i18n(LENS_LABELS[lens]) : lens;
}

/** A policy rule in words; a rule this version does not know keeps its name. */
export function policyRuleLabel(rule: string, t_i18n: Translate): string {
  return POLICY_RULE_LABELS[rule] ? t_i18n(POLICY_RULE_LABELS[rule]) : rule;
}

function policyCheckLabel(rule: string, passed: boolean, t_i18n: Translate, evaluated = true): string {
  const label = policyRuleLabel(rule, t_i18n);
  if (!evaluated) return t_i18n("{rule}: not checked", { rule: label });
  return passed ? t_i18n("{rule}: passed", { rule: label }) : t_i18n("{rule}: failed", { rule: label });
}

/**
 * The English label of a signal's state, read with its decision: an Unmatched decision
 * taken while OpenCTI did not answer is not final and says so (UX r1 B1 on #2548):
 * "Waiting for OpenCTI" while a retry is scheduled (#6237: retries never stop). A signal the case
 * step parked after the gate matched it (#6328 UX round 1 B1) reads "Waiting for a case", never "Unmatched".
 * An asset OpenAEV listed matched too: it waits for a port scan (#6698).
 */
export function signalStateLabel(state: CtemSignalFilterState, decision: CtemDecisionRecord | null | undefined): string {
  if (parkedAfterGate(state, decision)) return "Waiting for a case";
  if (state === "to_validate") {
    const lookup = lookupRetry(decision);
    if (lookup === "scheduled") return "Waiting for OpenCTI";
    if (awaitsPortName(decision)) return OPEN_PORT_UNNAMED.state;
    if (decision?.reason_code === "exposure_not_confirmed") return "Waiting for a port scan";
  }
  return SIGNAL_STATE_LABEL[state] ?? state;
}

function SignalStateChip({ state, decision }: { state: CtemSignalFilterState; decision?: CtemDecisionRecord | null }) {
  const { t_i18n } = useFormatter();
  return <ToneBadge tone={SIGNAL_STATE_TONE[state] ?? "neutral"}>{t_i18n(signalStateLabel(state, decision))}</ToneBadge>;
}

/** How the figures and lists of a sentence are written: the reader's locale, compact unless `exact` (a tooltip, a CSV). */
interface SentenceFigures {
  locale: string;
  exact?: boolean;
}
const DEFAULT_FIGURES: SentenceFigures = { locale: "en" };

/**
 * The sentence of a decision record, or the waiting and unknown-code wordings.
 * `formatDay` draws a date param (the `until` of an accepted risk) with the
 * product date formatter (#851 UX round 4 B8); without it the ISO day is kept.
 */
export function decisionSentence(
  decision: CtemDecisionRecord | null | undefined,
  t_i18n: Translate,
  formatDay: (iso: string) => string = (iso) => iso,
  figures: SentenceFigures = DEFAULT_FIGURES,
): string {
  if (decision && lacksOpenctiAccount(decision)) return t_i18n("No OpenCTI account");
  if (!decision || (!decision.reason_code && !decision.outcome)) return t_i18n("Waiting for reconcile");
  // #2542: an unmatched decision taken while OpenCTI did not answer is not final, and says so.
  const lookup = lookupRetry(decision);
  if (lookup === "scheduled") return t_i18n("OpenCTI software not read, will retry");
  const sentence = reasonSentence(decision);
  if (!sentence) return t_i18n("Reason not available in this version");
  const criticality = CRITICALITY_REASONS.has(decision.reason_code ?? "") ? criticalityReason(decision.reason_params, t_i18n) : null;
  if (criticality) return criticality;
  return t_i18n(sentence, sentenceParams(decision, t_i18n, formatDay, figures));
}

/** The record's params, words translated and dates formatted, for a sentence. */
function sentenceParams(
  decision: CtemDecisionRecord,
  t_i18n: Translate,
  formatDay: (iso: string) => string,
  figures: SentenceFigures = DEFAULT_FIGURES,
): Record<string, string | number> {
  const params: Record<string, string | number> = {};
  const severityReason = SEVERITY_REASONS.has(decision.reason_code ?? "");
  for (const [key, value] of Object.entries(decision.reason_params ?? {})) {
    if (severityReason && (key === "severity" || key === "minimum")) params[key] = severityLevelLabel(value, t_i18n);
    else if (key === "value" && weighedOnSeverity(decision)) params[key] = severityLevelLabel(value, t_i18n);
    else if (CRITICALITY_PARAMS.has(key)) params[key] = criticalityLevelLabel(value, t_i18n);
    else if (LEVEL_PARAMS.has(key)) params[key] = levelLabel(value, t_i18n);
    else if (key === "kind" && EXCLUSION_KIND_LABELS[String(value)]) params[key] = t_i18n(EXCLUSION_KIND_LABELS[String(value)]);
    else if (key === "until" && typeof value === "string" && value) params[key] = formatDay(value);
    else if (key === "type" && decision.reason_code === "finding_note") params[key] = findingTypeLabel(value, t_i18n);
    else if (key === "source" && decision.reason_code === "asset_not_seen") params[key] = knownSourceName(String(value ?? "")) ?? "";
    else if (typeof value === "string" || typeof value === "number") params[key] = value;
  }
  // #6698 UX r1 B1, A1: the ports read, compact, and their protocols joined in the reader's language.
  if (decision.reason_code === "no_open_port") {
    const { locale, exact } = figures;
    params.shown = (exact ? exactCount : formatCount)(locale, Number(params.count));
    params.protocols = formatList(String(params.protocols ?? "").split(", "), locale);
  }
  return params;
}

/**
 * What would make a stopped signal a case, or null when the signal is not
 * stopped (in scope, waiting, or a code this version does not know).
 */
export function nextStepSentence(
  decision: CtemDecisionRecord | null | undefined,
  t_i18n: Translate,
  formatDay: (iso: string) => string = (iso) => iso,
  unmatchedRetentionDays?: number | null,
): string | null {
  if (decision && lacksOpenctiAccount(decision)) return t_i18n("Decided again once an account can read OpenCTI");
  if (!decision?.reason_code || decision.outcome === "case") return null;
  if (lookupRetry(decision) === "scheduled") return t_i18n("Decided again once OpenCTI answers");
  // #2726: an unmatched signal not seen for the retention window is deleted; 0 keeps the sentence above.
  if (decision.reason_code === "subject_unresolved" && unmatchedRetentionDays && unmatchedRetentionDays > 0) {
    return t_i18n("Deleted if not seen for {count, plural, one {# day} other {# days}}, decided again at its next sighting", {
      count: unmatchedRetentionDays,
    });
  }
  const code = decision.reason_code;
  const criticality = CRITICALITY_REASONS.has(code) ? criticalityNextStep(decision.reason_params, t_i18n) : null;
  if (criticality) return criticality;
  const exploited = Boolean(decision.reason_params?.known_exploited);
  const pick = (steps: Readonly<Record<string, string>>, exploitedSteps: Readonly<Record<string, string>>) => (exploited && exploitedSteps[code]) || steps[code];
  const sentence = awaitsPortName(decision)
    ? OPEN_PORT_UNNAMED.next
    : needsOpencrqConnected(decision)
    ? OPENCRQ_NOT_CONNECTED.next
    : (acceptedWithNoEnd(decision) && pick(NO_END_STEPS, NO_END_KNOWN_EXPLOITED_STEPS)) || pick(NEXT_STEPS, KNOWN_EXPLOITED_STEPS);
  return sentence ? t_i18n(sentence, sentenceParams(decision, t_i18n, formatDay)) : null;
}

/** What one gate of the loop decided for a signal, drawn as a step of the trace (#874 S2). */
export interface GateStep {
  /** The outcome in words: Confirmed, In scope, or the state the signal stopped in. */
  decision: string;
  /** The why, from the record's reason code; empty when the gate gave none. */
  reason: string;
  /** The same reason with its exact figures, when they are drawn compact. */
  reasonExact?: string;
  /** What would make a stopped signal go on (S1's next step), null when it went on. */
  next: string | null;
}

/**
 * What a reconcile confidence means, in plain words (#5355): the level the gate gave from the
 * independent views that report the subject and whether anything proves it (`_confidence` in
 * backend/app/services/ctem/scoping/scope_gate.py). @i18n-keys
 */
const CONFIDENCE_SENTENCE = {
  high: "Confidence high: proven on your side (a validation, an exploitation flag) or reported by three independent views",
  medium: "Confidence medium: reported by two independent views, nothing proves it on your side yet",
  low: "Confidence low: reported by one view only, nothing proves it on your side yet",
} as const;
const CONFIDENCE_SENTENCES: Readonly<Record<string, string>> = CONFIDENCE_SENTENCE;

/**
 * Why a case is in scope when no asset matched (#5355): the threat path that opened it, by the
 * scope gate's reason code (`PIR_DESK_HUNT_CODE` in scope_gate.py, `JOINED_OPEN_CASE_CODE` in
 * admission.py). `joined_open_case` carries two joins: PIR desk hits joining their threat's case
 * (`join_threat_hits`, #5178, no asset match needed) and a held dependency signal joining the upgrade
 * case covering its fix (`join_held_signal`, #4840: it matched, only an admission threshold held it),
 * told apart by `reason_params.held_on`, an admission hold code on the second only. @i18n-keys
 */
const IN_SCOPE_NO_ASSET = {
  pir_desk_hunt: "In scope with no asset matched: an analyst hunts this threat for a PIR, so the case opened on the threat itself",
  joined_open_case: "In scope with no asset matched: hits on a threat hunted for a PIR join that threat's open case",
} as const;
const IN_SCOPE_NO_ASSETS: Readonly<Record<string, string>> = IN_SCOPE_NO_ASSET;
/** `ADMISSION_HOLD_CODES` in admission.py: the holds a covering open case overrides (#4840). */
const ADMISSION_HOLDS: ReadonlySet<string> = new Set(["score_missing", "score_below_policy", "dev_dependency"]);

/** The in-scope sentence of a passed scope gate (#5355), empty when the code has none. */
function inScopeReason(
  decision: CtemDecisionRecord | null | undefined,
  t_i18n: Translate,
  formatDay: (iso: string) => string,
): string {
  const code = decision?.reason_code ?? "";
  const heldOn = String((decision?.reason_params as Record<string, unknown> | undefined)?.held_on ?? "");
  if (code === "joined_open_case" && ADMISSION_HOLDS.has(heldOn)) {
    return t_i18n("In scope: it joined the open case already covering the same fix, so its admission threshold was not applied");
  }
  const noAsset = IN_SCOPE_NO_ASSETS[code];
  if (noAsset) return t_i18n(noAsset);
  return code === "in_scope" ? decisionSentence(decision, t_i18n, formatDay) : "";
}

/**
 * The decision of the reconcile gate (`stage` "reconcile") or of the scope gate
 * (`stage` "scope") for a signal, read from its state and decision record (#874 S2,
 * dev-docs/ctem-loop-visibility.md section 3: the trace lists the gates as labelled
 * steps). `status` is the stage's status in `signalLoop`: a gate not reached yet or
 * still waiting has no decision (null). A signal that passed reconcile reads
 * "Confirmed" with the confidence; one that passed the scope gate reads "In scope" with
 * the in-scope sentence; the gate it stopped at carries its state, reason and next step.
 */
export function gateStep(
  stage: string,
  status: string,
  state: CtemSignalState,
  decision: CtemDecisionRecord | null | undefined,
  t_i18n: Translate,
  formatDay: (iso: string) => string = (iso) => iso,
  unmatchedRetentionDays?: number | null,
  locale = DEFAULT_FIGURES.locale,
): GateStep | null {
  // #6328 UX round 1 B1: a signal parked at the case step after the gate passed shows its decision, reason and next step there.
  const parkedAtCase = stage === "case" && status === "parked";
  if (stage !== "reconcile" && stage !== "scope" && !parkedAtCase) return null;
  if (status === "stopped" || status === "parked") {
    const reason = decisionSentence(decision, t_i18n, formatDay, { locale });
    const exact = decisionSentence(decision, t_i18n, formatDay, { locale, exact: true });
    return {
      decision: t_i18n(signalStateLabel(state, decision)),
      reason,
      reasonExact: exact === reason ? undefined : exact,
      next: nextStepSentence(decision, t_i18n, formatDay, unmatchedRetentionDays),
    };
  }
  if (status !== "passed") return null;
  if (stage === "reconcile") {
    const confidence = String(decision?.reconcile?.confidence ?? "");
    const sentence = CONFIDENCE_SENTENCES[confidence];
    return {
      decision: t_i18n(SIGNAL_STATE_LABEL.confirmed),
      reason: sentence ? t_i18n(sentence) : confidence ? t_i18n("Confidence {confidence}", { confidence: levelLabel(confidence, t_i18n) }) : "",
      next: null,
    };
  }
  // In scope with no asset matched (#5355): the threat path that opened the case is the why, never a bare "In scope".
  return { decision: t_i18n("In scope"), reason: inScopeReason(decision, t_i18n, formatDay), next: null };
}

/** One input of the trace: a value on one line, or several lines drawn whole (the primary asset chains). */
export type DecisionInput = {
  key: string;
  label: string;
  value: string;
  lines?: string[];
  /** A long list (the matched assets): the count and the first names drawn, every name in the tooltip. */
  names?: string[];
  /** UX r2 B7 on #1995: the names are a floor (the record's list was cut), so the count reads "At least". */
  capped?: boolean;
  /** UX r1 B1 on #2533: what the names count ("assets" by default, "software" for the software tried). */
  noun?: "assets" | "software";
};

/**
 * UX r1 B2 on #2533: why the software of the signal was never read from OpenCTI, from the record's
 * `threat_lookup` then `cve_lookup` (#2523 / #2171); empty when the read went through or was not needed.
 */
function softwareNotRead(reconcile: NonNullable<CtemDecisionRecord["reconcile"]>, t_i18n: Translate): string {
  const lookup = [reconcile.threat_lookup, reconcile.cve_lookup].find((value) => typeof value === "string" && value && !SETTLED_LOOKUPS.has(value));
  if (lookup === "no OpenCTI access") return t_i18n("Not read: no OpenCTI access");
  if (lookup === "OpenCTI did not answer") return t_i18n("Not read: OpenCTI did not answer");
  if (lookup === "no reader") return t_i18n("Not read: no OpenCTI reader");
  return "";
}

/**
 * Whether the matched asset list of a record is shorter than what it matched (UX r2 B7 on #1995):
 * the record says so (`assets_capped`), or, on a record older than that flag, a primary asset
 * is reached by more inventory assets than the list names.
 */
function matchedAssetsCapped(reconcile: NonNullable<CtemDecisionRecord["reconcile"]>, count: number): boolean {
  if (reconcile.assets_capped) return true;
  const totals = reconcile.primary_asset_totals;
  if (!totals || typeof totals !== "object") return false;
  return Object.values(totals as Record<string, { assets?: unknown }>).some((t) => typeof t?.assets === "number" && t.assets > count);
}

/** The inputs the gate read, labelled, in the order the rule reads them; empty values are left out. */
export function decisionInputs(decision: CtemDecisionRecord | null | undefined, t_i18n: Translate): DecisionInput[] {
  if (!decision) return [];
  const level = (value: unknown) => String(levelLabel(value, t_i18n));
  const list = (value: unknown) => (Array.isArray(value) ? value.filter(Boolean).map(String).join(", ") : "");
  const reconcile = decision.reconcile ?? {};
  const scope = decision.scope ?? null;
  const checks = (decision.policy_checks ?? []).map((c) => policyCheckLabel(c.rule, c.passed, t_i18n, c.evaluated !== false)).join(", ");
  const lensList = Array.isArray(reconcile.lenses) ? reconcile.lenses.filter(Boolean) : [];
  const lenses = lensList.length
    ? t_i18n("{lenses} ({count, plural, one {# lens} other {# lenses agree}})", {
        lenses: lensList.map((lens) => lensLabel(lens, t_i18n)).join(", "),
        count: lensList.length,
      })
    : "";
  // Asset matched or not (#874): a decided record says "None matched", never an empty row.
  // CTEM-29-UI: a leaked identity resolves through the owned domain it is on, not an asset.
  const domains = list((scope?.sources ?? []).filter((s) => s.from === "owned_domain").map((s) => s.name));
  // UX r2 B7 on #1995: each name once (an older record can name an asset twice).
  const assetNames = Array.isArray(reconcile.assets) ? [...new Set(reconcile.assets.filter(Boolean).map(String))] : [];
  const assetsCapped = assetNames.length > 0 && matchedAssetsCapped(reconcile, assetNames.length);
  const matched = list(assetNames) || (decision.reconcile && !domains ? t_i18n("None matched") : "");
  const reached = primaryAssetsRow(decision, t_i18n);
  // #2523: an unmatched signal names the software the gate tried, so a reader sees why nothing matched;
  // UX r1 B2 on #2533: a read that never happened says so instead of an empty row.
  const unresolved = decision.reason_code === "subject_unresolved";
  const triedNames = unresolved && Array.isArray(reconcile.software_refs) ? [...new Set(reconcile.software_refs.filter(Boolean).map(String))] : [];
  const notRead = unresolved ? softwareNotRead(reconcile, t_i18n) : "";
  const rows: DecisionInput[] = [
    { key: "lenses", label: t_i18n("Lenses"), value: lenses },
    { key: "confidence", label: t_i18n("Confidence"), value: level(reconcile.confidence) },
    {
      key: "matched_assets",
      label: t_i18n("Matched assets"),
      value: matched,
      names: assetNames.length > 0 ? assetNames : undefined,
      capped: assetsCapped || undefined,
    },
    // UX r1 B3 on #1796: the names the record matched, next to the primary assets reached below.
    { key: "primary_assets_named", label: t_i18n("Primary assets named"), value: list(reconcile.primary_assets_named) },
    { key: "software", label: t_i18n("Software"), value: list(reconcile.products) },
    {
      key: "software_tried",
      label: t_i18n("Software tried"),
      value: list(triedNames) || notRead,
      names: triedNames.length > 0 ? triedNames : undefined,
      noun: "software",
    },
    // UX r1 B2 on #2533: names were tried from the evidence, but the OpenCTI read of more never happened.
    { key: "software_not_read", label: t_i18n("OpenCTI software read"), value: triedNames.length > 0 ? notRead : "" },
    { key: "owned_domain", label: t_i18n("Owned domain"), value: domains },
    { key: "criticality", label: t_i18n("Criticality"), value: criticalityAgainstThreshold(scope, t_i18n) },
    // #1591 S3: the primary assets reached and their chains, then the one threshold and where it comes from.
    { key: "primary_assets_reached", label: t_i18n("Primary assets reached"), value: reached.join("\n"), lines: reached },
    {
      key: "scope_threshold",
      label: t_i18n("Scope threshold"),
      value: thresholdWithSource(scope?.threshold ? String(criticalityLevelLabel(scope.threshold, t_i18n)) : "", thresholdSource(decision), t_i18n),
    },
    { key: "risk_scenarios", label: t_i18n("Risk scenarios"), value: list((scope?.risk_scenarios ?? []).map((s) => s.name)) },
    { key: "policy_checks", label: t_i18n("Policy checks"), value: checks },
  ];
  return rows.filter((row) => row.value);
}

/**
 * The hero tile of the criticality (UX r1 B1 on #1995): the level alone as the value,
 * "≥ High" or "< High" (the threshold) as its caption, so the tile never repeats the sentence.
 */
export function criticalityFigure(
  scope: CtemDecisionRecord["scope"],
  t_i18n: Translate,
): { value: string; caption?: string } | null {
  if (!scope || (!scope.criticality && !scope.threshold)) return null;
  const threshold = scope.threshold ? String(criticalityLevelLabel(scope.threshold, t_i18n)) : "";
  const value = scope.criticality ? String(criticalityLevelLabel(scope.criticality, t_i18n)) : t_i18n("Unknown");
  if (!threshold || heldAboveThreshold(scope)) return { value };
  const rank = (level: string | null | undefined) => ["low", "medium", "high", "critical"].indexOf(String(level));
  const above = Boolean(scope.criticality) && rank(scope.criticality) >= rank(scope.threshold);
  return { value, caption: above ? t_i18n("≥ {threshold}", { threshold }) : t_i18n("< {threshold}", { threshold }) };
}

/** #7389: a level at or above the threshold that let nothing in, the other side of the rule lacking its minimum. */
function heldAboveThreshold(scope: NonNullable<CtemDecisionRecord["scope"]>): boolean {
  const rank = (value: string | null | undefined) => ["low", "medium", "high", "critical"].indexOf(String(value));
  return scope.criticality_met === false && Boolean(scope.criticality) && rank(scope.criticality) >= rank(scope.threshold);
}

/** How many names a list input shows before "+N" (UX r1 B5 on #1995). */
const LIST_INPUT_NAMES = 3;

/** The criticality found, against the threshold X of the scope gate (#874). */
function criticalityAgainstThreshold(scope: CtemDecisionRecord["scope"], t_i18n: Translate): string {
  if (!scope) return "";
  const threshold = scope.threshold ? String(criticalityLevelLabel(scope.threshold, t_i18n)) : "";
  if (!scope.criticality) return threshold ? t_i18n("Unknown, threshold {threshold}", { threshold }) : "";
  const found = String(criticalityLevelLabel(scope.criticality, t_i18n));
  if (!threshold || heldAboveThreshold(scope)) return found;
  const rank = (value: string | null | undefined) => ["low", "medium", "high", "critical"].indexOf(String(value));
  return rank(scope.criticality) >= rank(scope.threshold)
    ? t_i18n("{criticality}, at or above {threshold}", { criticality: found, threshold })
    : t_i18n("{criticality}, below {threshold}", { criticality: found, threshold });
}

/**
 * The inputs the gate read as a labelled list (`ctem-decision-inputs`). The loop trace v2
 * (#1979) draws it in its scope section and leaves out the rows it draws elsewhere
 * (`omit`: the policy checks as the funnel, the primary assets reached as cards).
 */
/**
 * "2.5K assets: pay-api-01, vpn-gw-01, vpn-gw-lyon, +2.5K": the count compact, the first names,
 * the rest counted; a capped list reads "At least 5K assets: ..." (UX r2 B7 on #1995), never a cut length as the total.
 */
export function listSummary(
  names: readonly string[],
  locale: string,
  t_i18n: Translate,
  capped = false,
  noun: "assets" | "software" = "assets",
): string {
  const shown = names.slice(0, LIST_INPUT_NAMES).join(", ");
  const rest = names.length - LIST_INPUT_NAMES;
  const values = { total: formatCount(locale, names.length), count: names.length, names: shown };
  // UX r1 B1 on #2533: the software tried are counted as software, never as assets.
  const head =
    noun === "software"
      ? t_i18n("{total} {count, plural, one {software name} other {software names}}: {names}", values)
      : capped
        ? t_i18n("At least {total} {count, plural, one {asset} other {assets}}: {names}", values)
        : t_i18n("{total} {count, plural, one {asset} other {assets}}: {names}", values);
  return rest > 0 ? `${head}, ${t_i18n("+{count} more", { count: formatCount(locale, rest) })}` : head;
}

/**
 * How many names a list tooltip draws before "+N more": a matched asset list can hold thousands,
 * and a tooltip neither scrolls by keyboard nor leaves the viewport, so the list stays at one screen.
 */
const TIP_LIST_NAMES = 20;

/**
 * The names of a list input, one per line, up to TIP_LIST_NAMES (UX r2 B1 on #2533):
 * a joined string went through the tooltip's 280-character cut and lost the last names.
 */
function NameListTip({ names, testId }: { names: readonly string[]; testId: string }) {
  const { t_i18n, intl } = useFormatter();
  const shown = names.slice(0, TIP_LIST_NAMES);
  const rest = names.length - shown.length;
  return (
    <ul className="flex max-w-xs flex-col break-words" data-testid={testId}>
      {shown.map((name, index) => (
        <li key={`${index}-${name}`}>{name}</li>
      ))}
      {rest > 0 && <li className="text-default-secondary">{t_i18n("+{count} more", { count: formatCount(intl.locale, rest) })}</li>}
    </ul>
  );
}

export function DecisionInputs({ decision, omit = [] }: { decision: CtemDecisionRecord | null | undefined; omit?: readonly string[] }) {
  const { t_i18n, intl } = useFormatter();
  const inputs = decisionInputs(decision, t_i18n).filter((input) => !omit.includes(input.key));
  if (inputs.length === 0) return null;
  return (
    <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 content-caption" data-testid="ctem-decision-inputs">
      {inputs.map((input) => (
        <div key={input.key} className="contents">
          <dt className="text-default-secondary">{input.label}</dt>
          {input.lines ? (
            // UX r1 B1 on #1796: every chain on its own line, wrapped, never cut.
            <dd className="min-w-0 break-words">
              <ul className="flex flex-col" data-testid="ctem-decision-input-lines">
                {input.lines.map((line, index) => (
                  <li key={`${index}-${line}`}>{line}</li>
                ))}
              </ul>
            </dd>
          ) : input.names && input.names.length > LIST_INPUT_NAMES ? (
            // UX r1 B5 on #1995: the count and the first names, every name in the design-system tooltip.
            <dd className="min-w-0" data-testid={`ctem-decision-input-${input.key}`}>
              <Tip content={<NameListTip names={input.names} testId={`ctem-decision-input-tip-${input.key}`} />}>
                <span className={cn("block truncate", TIP_WRAP_FOCUS_RING)} tabIndex={0}>
                  {listSummary(input.names, intl.locale, t_i18n, input.capped, input.noun)}
                </span>
              </Tip>
            </dd>
          ) : (
            <dd className="min-w-0">
              <TruncatedText text={input.value} />
            </dd>
          )}
        </div>
      ))}
    </dl>
  );
}

export function DecisionReason({
  state,
  decision,
  showInputs = false,
  showNextStep = showInputs,
}: {
  /** The state the signal reads as (`signalShownState`): `case_closed` for a signal of a closed case. */
  state: CtemSignalFilterState;
  decision: CtemDecisionRecord | null | undefined;
  /** The loop trace lists the inputs; a row keeps the chip and the sentence. */
  showInputs?: boolean;
  /** The next step under the sentence (with the inputs by default; the trace v2 hero alone, #1979). */
  showNextStep?: boolean;
}) {
  const { t_i18n, intl } = useFormatter();
  const formatDay = (iso: string) => formatDayIntl(intl, iso);
  const next = showNextStep ? nextStepSentence(decision, t_i18n, formatDay) : null;
  return (
    <div className="flex min-w-0 flex-col gap-1" data-testid="ctem-decision-reason">
      <div className="flex min-w-0 items-center gap-2">
        <SignalStateChip state={state} decision={decision} />
        {/* Cut with an ellipsis and named whole by the tooltip in a narrow column (UX r1 B2 on #1272). */}
        <TruncatedText
          text={decisionSentence(decision, t_i18n, formatDay, { locale: intl.locale })}
          full={decisionSentence(decision, t_i18n, formatDay, { locale: intl.locale, exact: true })}
          className="content-compact text-default-secondary"
        />
      </div>
      {next && (
        <p className="content-compact text-default-primary" data-testid="ctem-decision-next-step">
          {next}
        </p>
      )}
      {showInputs && <DecisionInputs decision={decision} />}
    </div>
  );
}
