// SPDX-License-Identifier: Apache-2.0

/**
 * The why of a case, by case type (#5128, Sam 12 Dec 2026: "Header is all about the why ...
 * always relevant depending the type of case ... avoiding empty / non relevant").
 *
 * The type is read from data the case already carries: the trigger paths of its signals,
 * its remediation kind, its threat package and its CVE facts. No product-specific case is
 * named. From the type come the one why line under the title and the fact tiles of the
 * header; a fact with no value is never returned, so the page draws no "-" tile.
 *
 * Each fact is said once (UX r4 B1): the why line names what no tile shows (the threat, the
 * control, the CVEs), the tiles carry the figures. The severity is never a fact: the header's
 * priority chip already says it.
 */
import type { CtemCaseDetail, CtemCaseVisibleIssue } from "@/hooks/api/useCtemCasesApi";
import { ctemCaseMaxCvss, isClosedCaseState, isRestrictedIssue } from "@/hooks/api/useCtemCasesApi";
import { cleanHeaderText } from "./case-header-text";
import { BY_PERSON } from "./case-validation";

export type CaseWhyType = "threat" | "vulnerability" | "misconfiguration" | "other";

const THREAT_PATHS = new Set(["relevant_threat", "third_party_event"]);
const VULNERABILITY_PATHS = new Set(["new_vulnerability", "code_flaw", "proven_exploitable"]);
const MISCONFIGURATION_PATHS = new Set(["control_decay", "mitigation_regression", "surface_drift", "blind_spot", "new_exposure", "credential_leak", "stale_asset"]);
const VULNERABILITY_KINDS = new Set(["upgrade", "patch", "version"]);
const MISCONFIGURATION_KINDS = new Set(["config", "configuration", "control"]);

type WhyCase = Pick<
  CtemCaseDetail,
  | "signal_types"
  | "remediation_kind"
  | "threat_package"
  | "kev_count"
  | "max_cvss"
  | "max_cvss_version"
  | "max_epss"
  | "aggregates_restricted"
  | "members_facts_unread"
  | "issues"
  | "asset_count"
  | "primary_asset_count"
  | "scoping"
  | "product_label"
  | "title"
  | "trigger_path"
> &
  Partial<Pick<CtemCaseDetail, "state" | "sla_due_at" | "sla_breached_at" | "sla_provisional" | "validations" | "detection_gaps_open" | "opening_pir">>;

/** The PIR match of a case (#6024): the PIR by name, the entity's PIR score against the PIR's bar, the matched entity. */
export interface CasePirMatch {
  name: string | null;
  score: number;
  bar: number;
  entity: string | null;
}

/**
 * The PIR match a case was opened on (#6024): only a case whose signals carry a PIR read (`opening_pir`,
 * served by the case read) has one. Its figures are the relevance record's PIR score and bar once
 * scored, else the opening read's; its name the decisive PIR's, else the opening one's. Null otherwise.
 */
export function casePirMatch(kase: Pick<WhyCase, "scoping" | "opening_pir">): CasePirMatch | null {
  const opening = kase.opening_pir ?? null;
  if (!opening || typeof opening.score !== "number" || typeof opening.bar !== "number") return null;
  const relevance = kase.scoping?.relevance;
  const name = cleanHeaderText(relevance?.pir?.name ?? opening.name ?? null) || null;
  const entity = cleanHeaderText(opening.entity) || null;
  if (relevance?.pir_score != null && relevance.pir_bar != null) return { name, score: relevance.pir_score, bar: relevance.pir_bar, entity };
  return { name, score: opening.score, bar: opening.bar, entity };
}

/** The visible open issues of a case: the ones whose facts the viewer reads. */
function visibleOpenIssues(kase: Pick<WhyCase, "issues">): CtemCaseVisibleIssue[] {
  return (kase.issues ?? []).flatMap((issue) => (!isRestrictedIssue(issue) && issue.open ? [issue] : []));
}

/**
 * The number of KEV CVEs of a case: the larger of the aggregate and the distinct CVEs of the visible open issues listed
 * in the KEV catalog. One CVE on several devices is several issues and counts once (#6693). The case detail can answer
 * the aggregate null (or 0) while its issues carry `kev`, and the strongest reason, active exploitation, must not be
 * dropped (UX R2 B1, #5284): a KEV issue that names no CVE still counts for one.
 */
function caseKevCount(kase: Pick<WhyCase, "kev_count" | "aggregates_restricted" | "issues">): number {
  if (kase.aggregates_restricted === true) return 0;
  const listed = visibleOpenIssues(kase).filter((issue) => issue.kev === true);
  // A signal's `cve` is the first CVE it names, exploited or not: its `kev_cves` name the exploited ones.
  const cves = new Set(listed.flatMap((issue) => (issue.kev_cves?.length ? issue.kev_cves : [issue.cve ?? ""])).map((cve) => cve.trim().toUpperCase()).filter(Boolean));
  return Math.max(kase.kev_count ?? 0, cves.size, listed.length > 0 ? 1 : 0);
}

/** The highest EPSS of a case (UX R2 B1, #5284): the larger of the aggregate and its visible open issues' scores; null when none is known. */
function caseMaxEpss(kase: Pick<WhyCase, "max_epss" | "aggregates_restricted" | "issues">): number | null {
  if (kase.aggregates_restricted === true) return null;
  const scores = visibleOpenIssues(kase)
    .map((issue) => issue.epss)
    .filter((epss): epss is number => typeof epss === "number");
  if (kase.max_epss != null) scores.push(kase.max_epss);
  return scores.length > 0 ? Math.max(...scores) : null;
}

/** The type of a case: threat first (an actor or campaign is the why), then the CVE facts, then a control. */
export function caseWhyType(kase: WhyCase): CaseWhyType {
  const paths = kase.signal_types ?? [];
  if (paths.some((p) => THREAT_PATHS.has(p)) || kase.threat_package) return "threat";
  if (paths.some((p) => VULNERABILITY_PATHS.has(p)) || VULNERABILITY_KINDS.has(kase.remediation_kind)) return "vulnerability";
  if (caseKevCount(kase) > 0 || kase.max_cvss != null) return "vulnerability";
  if (paths.some((p) => MISCONFIGURATION_PATHS.has(p)) || MISCONFIGURATION_KINDS.has(kase.remediation_kind)) return "misconfiguration";
  return "other";
}

/** One fact of the header: a part of the why line or a tile, never both. `value` is never empty. */
export interface CaseWhyFact {
  key: "relevance" | "pir" | "exposure" | "kev" | "cvss" | "epss" | "assets" | "primary_assets" | "cve" | "subject" | "path";
  value: string | number;
  /** The second number of a fact (the relevance bar, the CVSS version, the CVEs not named), when there is one. */
  extra?: string | number | null;
  /** The names of a list fact (the CVEs), joined by the page in the viewer's language. */
  items?: readonly string[];
}

/** The facts the why line says in words: the trigger path, the subject and the CVEs. Every other fact is a tile. */
const LINE_FACTS: ReadonlySet<CaseWhyFact["key"]> = new Set(["path", "subject", "cve"]);

const sameText = (a: string, b: string): boolean => a.trim().toLowerCase() === b.trim().toLowerCase();

/**
 * The control a misconfiguration case is about (UX r5 B1): the product label when the loop set one,
 * else the subject the first visible open signal names, when it says more than the case title.
 */
function controlSubject(kase: WhyCase): string | null {
  const label = cleanHeaderText(kase.product_label);
  if (label) return label;
  for (const issue of kase.issues ?? []) {
    if (isRestrictedIssue(issue) || !issue.open || issue.source !== "signal") continue;
    const name = cleanHeaderText(issue.name);
    if (name && !sameText(name, kase.title ?? "")) return name;
  }
  return null;
}

/** Why a misconfiguration case is there when nothing else says it (#6700): its trigger path, and what changed on the attack surface. */
export type CaseMisconfigurationWhy =
  | "control_decay"
  | "mitigation_regression"
  | "new_exposure"
  | "blind_spot"
  | "credential_leak"
  | "stale_asset"
  | "surface_drift"
  | NonNullable<CtemCaseVisibleIssue["surface_change"]>;

/**
 * What a misconfiguration case was opened on. One path, attack-surface drift, carries several facts (a new asset, a new
 * port, a TLS change): the one its signals record, the open ones first, else the path alone. Null for any other case.
 */
export function caseMisconfigurationWhy(kase: WhyCase): CaseMisconfigurationWhy | null {
  if (caseWhyType(kase) !== "misconfiguration") return null;
  const path = misconfigurationPath(kase) as CaseMisconfigurationWhy | null;
  if (path !== "surface_drift") return path;
  const changes = (kase.issues ?? []).flatMap((issue) => (!isRestrictedIssue(issue) && issue.surface_change ? [{ open: issue.open, change: issue.surface_change }] : []));
  return (changes.find((c) => c.open) ?? changes[0])?.change ?? path;
}

/** The trigger path a misconfiguration case was opened on (UX r5 B1): the first known one of its signals, else the case's own. */
function misconfigurationPath(kase: WhyCase): string | null {
  const paths = kase.signal_types ?? [];
  return paths.find((p) => MISCONFIGURATION_PATHS.has(p)) ?? (kase.trigger_path && MISCONFIGURATION_PATHS.has(kase.trigger_path) ? kase.trigger_path : null);
}

function firstCves(kase: WhyCase, max = 2): { shown: string[]; more: number } {
  const all = [
    ...new Set(
      (kase.issues ?? [])
        .filter((issue) => !isRestrictedIssue(issue) && issue.open)
        .map((issue) => (!isRestrictedIssue(issue) ? (issue.cve ?? "") : ""))
        .filter((cve) => cve.length > 0),
    ),
  ];
  return { shown: all.slice(0, max), more: Math.max(0, all.length - max) };
}

/**
 * The facts of a case by its type, in the order the why line says them; a fact with no value
 * (no score, 0 KEV, no asset, an unread or restricted aggregate) is left out.
 */
export function caseWhyFacts(kase: WhyCase): { type: CaseWhyType; facts: CaseWhyFact[] } {
  const type = caseWhyType(kase);
  const facts: CaseWhyFact[] = [];
  const restricted = kase.aggregates_restricted === true;
  const assets = !restricted && (kase.asset_count ?? 0) > 0 ? (kase.asset_count as number) : null;
  const primary = !restricted && (kase.primary_asset_count ?? 0) > 0 ? (kase.primary_asset_count as number) : null;
  if (type === "threat") {
    // The threat by its name, never the package's internal title or the case id it carries (#5284).
    const name = kase.threat_package && !kase.threat_package.restricted ? threatName(kase.threat_package.name) : "";
    if (name) facts.push({ key: "subject", value: name });
    const scoping = kase.scoping;
    if (scoping?.score != null) facts.push({ key: "relevance", value: scoping.score, extra: scoping.bar });
    // The PIR match the case was opened on, before and after scoping (#6024): score / bar.
    const pir = casePirMatch(kase);
    if (pir) facts.push({ key: "pir", value: pir.score, extra: pir.bar });
    if (scoping) facts.push({ key: "exposure", value: scoping.verdict });
    if (assets != null) facts.push({ key: "assets", value: assets });
    if (primary != null) facts.push({ key: "primary_assets", value: primary });
    return { type, facts };
  }
  if (type === "vulnerability") {
    const cves = firstCves(kase);
    if (cves.shown.length > 0) facts.push({ key: "cve", value: cves.shown[0], items: cves.shown, extra: cves.more || null });
    else {
      // No visible CVE: the product the fix is about, cleaned of any id (#5284), when it says more than the title.
      const label = cleanHeaderText(kase.product_label);
      if (label && !sameText(label, kase.title ?? "")) facts.push({ key: "subject", value: label });
    }
    const kev = caseKevCount(kase);
    if (kev > 0) facts.push({ key: "kev", value: kev });
    const cvss = ctemCaseMaxCvss(kase);
    if (cvss.value != null) facts.push({ key: "cvss", value: cvss.value, extra: kase.max_cvss_version ?? null });
    const epss = caseMaxEpss(kase);
    if (epss != null && epss > 0) facts.push({ key: "epss", value: epss });
    if (assets != null) facts.push({ key: "assets", value: assets });
    if (primary != null) facts.push({ key: "primary_assets", value: primary });
    return { type, facts };
  }
  if (type === "misconfiguration") {
    // The why in words even with no product label (UX r5 B1): the trigger path, then the control.
    const path = misconfigurationPath(kase);
    if (path) facts.push({ key: "path", value: path });
    const subject = controlSubject(kase);
    if (subject) facts.push({ key: "subject", value: subject });
  } else {
    const label = cleanHeaderText(kase.product_label);
    if (label && !sameText(label, kase.title ?? "")) facts.push({ key: "subject", value: label });
  }
  if (assets != null) facts.push({ key: "assets", value: assets });
  if (primary != null) facts.push({ key: "primary_assets", value: primary });
  return { type, facts };
}

/** A threat package's name as the threat: "CTEM threat package - APT28 against Filigran (case <id>)" reads "APT28 against Filigran". */
function threatName(value: string | null | undefined): string {
  return cleanHeaderText(value);
}

/**
 * Why now, in reasons a CISO reads in three seconds (#5284, Sam 13 Dec 2026: "this is not very
 * understandable the why now ... we have to do better"): exploited in the wild, likely to be exploited,
 * exposure proven (by scoping, a version read or another check, #6581), an attack not detected or not stopped in a
 * validation (scope addition 4, Sam 13 Dec 2026: "everything is low... I need to understand"),
 * relevant to us, on primary assets, past or close to its SLA. Read from the case facts only, in
 * this order; empty when the case carries none of them.
 */
export type CaseWhyNowReason =
  | "exploited"
  | "likely_exploited"
  | "exposure_proven"
  | "exposure_read"
  | "exposure_active"
  | "exposure_checked"
  | "not_detected"
  | "not_stopped"
  | "still_exposed"
  | "relevant"
  | "relevant_score"
  | "relevant_pir"
  | "pir_match"
  | "relevant_exploited"
  | "primary_assets"
  | "sla_breached"
  | "sla_soon";

const DAY_MS = 24 * 3600 * 1000;
/** An exploitation probability from which the case reads "likely to be exploited" (EPSS 10%). */
const EPSS_LIKELY = 0.1;
/** An SLA due within this many days reads "SLA close". */
const SLA_SOON_DAYS = 3;

export function caseWhyNowReasons(kase: WhyCase, now: number): CaseWhyNowReason[] {
  const reasons: CaseWhyNowReason[] = [];
  if (caseKevCount(kase) > 0) reasons.push("exploited");
  else if ((caseMaxEpss(kase) ?? 0) >= EPSS_LIKELY) reasons.push("likely_exploited");
  const scoping = kase.scoping;
  // A conclusive failed check: "exposure" proved the weakness, "validation" is a simulated attack (detection or
  // behaviour test) that went through (useCtemCasesApi evidence_type, #1500). An exposure is a version read only
  // when it carries the versions it read, an active check only when its source says so (#6581).
  const failed = (kase.validations ?? []).filter((v) => v.result === "failed" && v.conclusive !== false);
  const proofs = failed.filter((v) => (v.evidence_type ?? "").toLowerCase() === "exposure");
  if (scoping?.verdict === "proven affected") reasons.push("exposure_proven");
  else if (proofs.some((v) => (v.running_versions ?? []).length > 0)) reasons.push("exposure_read");
  else if (proofs.some((v) => v.source_mode === "active")) reasons.push("exposure_active");
  else if (proofs.length > 0) reasons.push("exposure_checked");
  if (caseUndetectedCount(kase) > 0) reasons.push("not_detected");
  else if (failed.some((v) => isAttackSimulation(v))) reasons.push("not_stopped");
  // A person said so on the case page: no simulation ran (#7345).
  if (failed.some((v) => v.provider === BY_PERSON && !proofs.includes(v))) reasons.push("still_exposed");
  // The rule that qualified the threat (#5355), never the tile's figures again: the PIR, the exploited
  // and exposed floor, or the score with its decisive factor; "relevant" alone on a record without a rule.
  const rule = scoping?.relevance?.rule;
  // #6024: the PIR match names the PIR, the score against its bar and the entity, before and after scoping;
  // it says what the PIR rule would, so it stands for it.
  const pir = casePirMatch(kase) != null;
  if (pir) reasons.push("pir_match");
  if (rule === "pir_bar") {
    if (!pir) reasons.push("relevant_pir");
  } else if (rule === "exploited_exposed") {
    if (!reasons.includes("exploited") || !reasons.includes("exposure_proven")) reasons.push("relevant_exploited");
  } else if (rule === "score_bar" && scoping?.relevance?.decisive) reasons.push("relevant_score");
  else if (scoping?.score != null && scoping.bar != null && scoping.score >= scoping.bar) reasons.push("relevant");
  if (kase.aggregates_restricted !== true && (kase.primary_asset_count ?? 0) > 0) reasons.push("primary_assets");
  // #6263: a closed case (resolved, accepted risk, mitigated and watching) has no SLA to meet: no SLA reason.
  if (!kase.sla_provisional && kase.sla_due_at && !isClosedCaseState(kase.state)) {
    const due = Date.parse(kase.sla_due_at);
    if (kase.sla_breached_at || (Number.isFinite(due) && due < now)) reasons.push("sla_breached");
    else if (Number.isFinite(due) && due - now <= SLA_SOON_DAYS * DAY_MS) reasons.push("sla_soon");
  }
  return reasons;
}

/** A simulated attack: a detection or behaviour test, or an OpenAEV run that did not say its evidence type. */
function isAttackSimulation(v: { evidence_type?: string; provider: string }): boolean {
  if (v.provider === BY_PERSON) return false;
  const evidence = (v.evidence_type ?? "").toLowerCase();
  return evidence === "validation" || (!evidence && v.provider.toLowerCase() === "openaev");
}

/** The attack techniques a validation ran undetected, with no answer yet (#5284 scope addition 4); 0 when none or unread. */
export function caseUndetectedCount(kase: Pick<WhyCase, "detection_gaps_open">): number {
  return Math.max(0, kase.detection_gaps_open ?? 0);
}

/**
 * Whether a case with no why-now reason has nothing matched yet: no asset, no relevance score, no
 * validation, no PIR match. Its why-now then says so in one honest line (scope addition 4) instead of the type's sentence.
 */
export function caseNothingMatched(kase: WhyCase): boolean {
  const restricted = kase.aggregates_restricted === true;
  // #6024: a case opened on a PIR match has matched: the PIR names why, never "relevance is not scored".
  if (casePirMatch(kase) != null) return false;
  return !restricted && (kase.asset_count ?? 0) === 0 && kase.scoping?.score == null && (kase.validations ?? []).length === 0;
}

/** The facts the why line says: the trigger path, the subject and the CVEs, never a tile. */
export function caseWhyLineFacts(facts: readonly CaseWhyFact[]): CaseWhyFact[] {
  return facts.filter((fact) => LINE_FACTS.has(fact.key));
}

/** The facts the header draws as tiles: every figure, never one the why line says. */
export function caseWhyTiles(facts: readonly CaseWhyFact[]): CaseWhyFact[] {
  return facts.filter((fact) => !LINE_FACTS.has(fact.key));
}
