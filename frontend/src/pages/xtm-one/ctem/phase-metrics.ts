// SPDX-License-Identifier: Apache-2.0

/**
 * The two metric widgets of each CTEM phase page (#4492, Sam, 9 Dec 2026):
 * how well the phase runs, read from the facts the stage already computes
 * (`verticals.py`, one label per fact) and the products connected. No new
 * computation: a widget names its facts by label, says which product feeds
 * them, and when a fact is missing or at zero, says what is missing and where
 * to fix it. Pure, so the page and its test read the same thing.
 */
import type { CtemStageKey } from "@/lib/constants";
import type { CtemFact } from "@/types";
import { profileFieldHref } from "@/lib/organization-profile-tabs";

export type PhaseProduct = "opencti" | "openaev" | "opencrq";

export interface PhaseMetricSpec {
  id: string;
  /** The widget title (a key of {@link PHASE_METRIC_TEXT}). */
  title: string;
  /** The question the widget answers, under the title. */
  question: string;
  /** The product that feeds the facts: missing, the widget asks to connect it. */
  product: PhaseProduct;
  /** The fact labels, in order (`verticals.py`). */
  facts: string[];
  /** The fact whose gap is the action of the widget; its value is the count still to do. */
  gap?: {
    fact: string; text: string; href: string;
    /** The link opens a setup page: administrators only (#6843). */
    setup?: boolean;
  };
  /** Also reads the organization context the ranking uses: the gaps of its stage, for administrators. */
  context?: boolean;
  /** Reads the loop durations of `GET /ctem-cases/measures` and the overdue cases instead of stage facts. */
  loop?: boolean;
}

/** Every text the widgets translate: titles, questions, fact labels, gap texts. @i18n-keys */
const PHASE_METRIC_TEXT = [
  "Attack surface in scope",
  "How much of the attack surface the loop can test",
  "Scope breadth",
  "Attack surface coverage",
  "Endpoints in scope",
  "Asset groups",
  "Attack domains covered",
  "Security platforms",
  "Scope context",
  "What the loop knows about your environment and priorities",
  "Scope completeness",
  "CVEs tracked",
  "Priority intel requirements",
  "Observables",
  "No priority intelligence requirement: choose the ones to follow",
  "Threat-informed coverage",
  "How many of the techniques your threats use are simulated",
  "Threat techniques",
  "Simulated techniques",
  "Untested techniques",
  "Simulate the techniques never tested",
  "Detection and intelligence",
  "How well the threats you track are detected",
  "Detection coverage",
  "Intrusion sets",
  "Threats in PIR scope",
  "Valid indicators",
  "Malware",
  "Exploitability",
  "Which vulnerabilities attackers use today",
  "Known-exploited (KEV)",
  "Critical CVEs",
  "High-EPSS CVEs",
  "Indicator sightings",
  "Total CVEs",
  "Act on the known-exploited vulnerabilities",
  "Prioritization policy",
  "What the ranking reads about your organization",
  "Findings",
  "Defense efficacy",
  "How often your controls stop and see the simulated attacks",
  "Prevention success",
  "Detection success",
  "ATT&CK exercised",
  "Pending expectations",
  "Validation depth",
  "How much the simulations cover, and how fresh they are",
  "Validated techniques",
  "Finished simulations",
  "Drifted simulations",
  "Detection sources",
  "Active collectors",
  "Detection rule coverage",
  "Update the simulations that drifted from their injectors",
  "Case closure",
  "How much of the response work is closed",
  "Incident cases",
  "RFI cases",
  "Open findings",
  "Failed/partial validations",
  "Automation playbooks",
  "Retest the validations that failed or passed in part",
  "Loop speed and SLA",
  "How fast cases move from a signal to a proven fix",
] as const;

/** The keys the widgets read, for the test that keeps the table whole. */
export function phaseMetricTextKeys(): readonly string[] {
  return PHASE_METRIC_TEXT;
}

/** The percentages a day's snapshot records, in words, for the legend of a stage's history. @i18n-keys */
const HISTORY_METRIC_LABEL = {
  scope_completeness_pct: "Scope completeness",
  scope_breadth_pct: "Scope breadth",
  attack_surface_pct: "Attack surface",
  detection_coverage_pct: "Detection coverage",
  threat_informed_coverage_pct: "Threat-informed coverage",
  noncritical_share_pct: "Non-critical share",
  prevention_success_pct: "Prevention success",
  detection_success_pct: "Detection success",
  vulnerability_success_pct: "Vulnerability success",
  human_response_success_pct: "Human response success",
  expectation_pending_pct: "Pending expectations",
  exercised_coverage_pct: "ATT&CK exercised",
  detection_rule_coverage_pct: "Detection rule coverage",
  case_closure_pct: "Case closure",
  playbook_automation_pct: "Playbook automation",
  monitoring_depth_pct: "Monitoring depth",
  attribution_pct: "Attributed channels",
  corroboration_pct: "Corroborated channels",
  discovery_pct: "Discovery",
  containment_pct: "Containment",
  confirmed_pct: "Confirmed",
} as const;

/** A recorded percentage in words; one this version does not know reads as its name. */
export function historyMetricLabel(key: string, t: (key: string) => string): string {
  const label = (HISTORY_METRIC_LABEL as Readonly<Record<string, string>>)[key];
  if (label) return t(label);
  const words = key.replace(/_pct$/, "").replace(/_/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** The two widgets of each phase, cyber vertical. */
export const PHASE_METRICS: Record<CtemStageKey, [PhaseMetricSpec, PhaseMetricSpec]> = {
  scoping: [
    {
      id: "surface",
      title: "Attack surface in scope",
      question: "How much of the attack surface the loop can test",
      product: "openaev",
      facts: ["Scope breadth", "Attack surface coverage", "Endpoints in scope", "Asset groups", "Attack domains covered", "Security platforms"],
    },
    {
      id: "context",
      title: "Scope context",
      question: "What the loop knows about your environment and priorities",
      product: "opencti",
      facts: ["Scope completeness", "CVEs tracked", "Priority intel requirements", "Observables"],
      gap: { fact: "Priority intel requirements", text: "No priority intelligence requirement: choose the ones to follow", href: profileFieldHref("pir_ids"), setup: true },
    },
  ],
  discovery: [
    {
      id: "threat-coverage",
      title: "Threat-informed coverage",
      question: "How many of the techniques your threats use are simulated",
      product: "openaev",
      facts: ["Threat-informed coverage", "Threat techniques", "Simulated techniques", "Untested techniques"],
      gap: { fact: "Untested techniques", text: "Simulate the techniques never tested", href: "/ctem/validation" },
    },
    {
      id: "intel",
      title: "Detection and intelligence",
      question: "How well the threats you track are detected",
      product: "opencti",
      facts: ["Detection coverage", "Intrusion sets", "Threats in PIR scope", "Valid indicators", "Malware"],
    },
  ],
  prioritization: [
    {
      id: "exploitability",
      title: "Exploitability",
      question: "Which vulnerabilities attackers use today",
      product: "opencti",
      facts: ["Known-exploited (KEV)", "Critical CVEs", "High-EPSS CVEs", "Indicator sightings", "Total CVEs"],
      gap: { fact: "Known-exploited (KEV)", text: "Act on the known-exploited vulnerabilities", href: "/ctem/cases" },
    },
    {
      id: "policy",
      title: "Prioritization policy",
      question: "What the ranking reads about your organization",
      product: "opencti",
      facts: ["Priority intel requirements", "Findings"],
      context: true,
    },
  ],
  validation: [
    {
      id: "efficacy",
      title: "Defense efficacy",
      question: "How often your controls stop and see the simulated attacks",
      product: "openaev",
      facts: ["Prevention success", "Detection success", "ATT&CK exercised", "Pending expectations"],
    },
    {
      id: "depth",
      title: "Validation depth",
      question: "How much the simulations cover, and how fresh they are",
      product: "openaev",
      facts: ["Validated techniques", "Finished simulations", "Drifted simulations", "Detection sources", "Active collectors", "Detection rule coverage"],
      gap: { fact: "Drifted simulations", text: "Update the simulations that drifted from their injectors", href: "/ctem/validation" },
    },
  ],
  remediation: [
    {
      id: "closure",
      title: "Case closure",
      question: "How much of the response work is closed",
      product: "opencti",
      facts: ["Case closure", "Incident cases", "RFI cases", "Open findings", "Failed/partial validations", "Automation playbooks"],
      gap: { fact: "Failed/partial validations", text: "Retest the validations that failed or passed in part", href: "/ctem/cases" },
    },
    {
      id: "speed",
      title: "Loop speed and SLA",
      question: "How fast cases move from a signal to a proven fix",
      product: "opencti",
      facts: [],
      loop: true,
    },
  ],
};

export interface PhaseMetricRow {
  label: string;
  value: number | null;
  unit: string;
  /** A percentage: drawn as a bar. */
  share: boolean;
}

/** The rows of a widget from the stage facts: a fact the stage did not compute reads null, never 0. */
export function phaseMetricRows(spec: PhaseMetricSpec, facts: readonly CtemFact[]): PhaseMetricRow[] {
  const byLabel = new Map(facts.map((f) => [f.label, f]));
  return spec.facts.map((label) => {
    const fact = byLabel.get(label);
    const raw = fact?.value;
    const value = typeof raw === "number" && Number.isFinite(raw) ? raw : null;
    return { label, value, unit: fact?.unit ?? "", share: (fact?.unit ?? "") === "%" };
  });
}

/**
 * The action of a widget: connect its product, else its gap when the gap fact is above zero (or at zero for a PIR
 * count). A gap filled on a setup page is an action for an administrator only.
 */
export function phaseMetricAction(
  spec: PhaseMetricSpec,
  rows: readonly PhaseMetricRow[],
  connected: Record<PhaseProduct, boolean>,
  isAdmin: boolean,
): { kind: "connect"; product: PhaseProduct } | { kind: "gap"; count: number | null; text: string; href: string } | null {
  if (!connected[spec.product]) return { kind: "connect", product: spec.product };
  if (!spec.gap || (spec.gap.setup && !isAdmin)) return null;
  const value = rows.find((r) => r.label === spec.gap!.fact)?.value ?? null;
  // A count of requirements is missing at zero; every other gap fact is work to do above zero.
  const isRequirement = spec.gap.fact === "Priority intel requirements";
  if (isRequirement ? value === 0 : value != null && value > 0) {
    return { kind: "gap", count: isRequirement ? null : value, text: spec.gap.text, href: spec.gap.href };
  }
  return null;
}
