// SPDX-License-Identifier: Apache-2.0

/**
 * The icons of the CTEM case page (#1679 point 5): one shared map so a person,
 * an agent, a wait, an outcome, a state, a result, a mode, every section header
 * and every history event kind carry the same design-system icon everywhere,
 * plus the small actor and fact chips the decision record, the validation runs
 * and the History draw. Icons are decorative (aria-hidden): the label beside
 * them carries the meaning.
 */
import type * as React from "react";
import { Link as RouterLink } from "react-router-dom";
import { Icon, type IconName } from "@filigran/design-system";
import { BadgeFocusTrigger } from "@/components/ui/badge";
import { type HotTone, ToneBadge } from "@/components/ui/tone-badge";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useFormatter } from "@/i18n";
import { AUTONOMY_ICON, AUTONOMY_LABEL, AUTONOMY_TONE, type AutonomyClass } from "@/lib/ctem-case-audit";
import { cn } from "@/lib/utils";

/** The icon of each case card header, by section. */
export const CASE_SECTION_ICON = {
  issues: "list-checks",
  history: "history",
  mobilization: "send",
  affected_assets: "server",
  analyst_review: "user",
  attack_path: "route",
  exploitation: "zap",
  opened_by: "signpost",
  remediation_decision: "scale",
  running_versions: "layers",
  treatment_plan: "wrench",
  risk: "chart-column",
  data_context: "database",
  crypto: "key-round",
  validation: "shield-check",
  detection_rules: "file-text",
  decisions: "list-checks",
  findings: "bug",
} as const satisfies Record<string, IconName>;

/** The icon of each kind of fact a decision or an event carries. */
export const CASE_FACT_ICON = {
  person: "user",
  group: "users",
  agent: "bot",
  system: "settings",
  wait: "clock",
  deadline: "calendar",
  asked: "send",
  decided: "circle-check",
  then: "arrow-right",
  comment: "quote",
  channel: "message-square",
  decision: "external-link",
  decisionInPlace: "maximize-2",
  state: "flag",
  meaning: "info",
  next: "signpost",
  safe: "shield-check",
  unsafe: "triangle-alert",
  order: "list-ordered",
} as const satisfies Record<string, IconName>;

/** The icon of each kind of case history event (`cases_store` kinds), a plain dot when unknown. */
const CASE_EVENT_ICON: Readonly<Record<string, IconName>> = {
  created: "circle-plus",
  issue_added: "plus",
  issue_closed: "circle-check",
  retargeted: "refresh-cw",
  state: "flag",
  owner: "user",
  due: "calendar",
  sla: "calendar",
  note: "sticky-note",
  split: "copy",
  merged: "layers-2",
  merge: "layers-2",
  signal: "radar",
  validation: "shield-check",
  sla_breached: "triangle-alert",
  deadline_risk: "alarm-clock",
  exploitation: "zap",
  attack_path: "route",
  source_event: "custom/openaev",
  ticket: "tag",
  retest_requested: "rotate-ccw",
  loop_requested: "refresh-cw",
  // What a check a person asked for read (#7377).
  case_check: "search",
  // An accepted case's reason edited (#6126, UX round 1 on #6132, B3).
  accepted_reason: "pencil",
  fixed_version: "package-check",
  signals_set_aside: "eye-off",
  gate: "badge-check",
  treatment_plan: "wrench",
  risk: "chart-column",
  data_context: "database",
  threat_package: "package-check",
  applied_change: "send",
  evidence_request: "file-search",
  scenario: "custom/openaev",
  run: "bot",
};

/**
 * The icon of a history event by its kind (`run` for a fleet run); a gate that ended with no
 * answer (`cancelled`, #4777) takes the ban icon of its record, never the check of a passed gate.
 */
export function caseEventIcon(kind: string, outcome?: string | null): IconName {
  if (kind === "gate" && outcome === "cancelled") return "ban";
  // A re-test of any validation platform (#6849), never the OpenAEV emblem of the other source events.
  if (kind === "source_event" && outcome === "validation_run_finished") return CASE_EVENT_ICON.validation;
  return CASE_EVENT_ICON[kind] ?? "circle";
}

/** The icon of an actor by its type, the system icon when unknown. */
export function actorIcon(type: string | null | undefined): IconName {
  if (type === "person" || type === "user") return CASE_FACT_ICON.person;
  if (type === "agent") return CASE_FACT_ICON.agent;
  if (type === "group" || type === "company" || type === "admins") return CASE_FACT_ICON.group;
  return CASE_FACT_ICON.system;
}

/** A decorative icon at the case page size. */
export function CaseIcon({ name, className }: { name: IconName; className?: string }) {
  return <Icon name={name} size={16} aria-hidden className={cn("shrink-0", className)} />;
}

/** A card title with its section icon before the label. */
export function CaseCardTitleText({ icon, children }: { icon: IconName; children: React.ReactNode }) {
  return (
    <span className="inline-flex min-w-0 items-center gap-2">
      <CaseIcon name={icon} className="text-default-secondary" />
      <span className="min-w-0">{children}</span>
    </span>
  );
}

/**
 * An empty state of the case page (#1679, point 5): the section's icon before the
 * sentence that says what will appear, never a bare line of text.
 */
export function CaseEmptyLine({ icon, testId, children }: { icon: IconName; testId?: string; children: React.ReactNode }) {
  return (
    <p className="flex items-center gap-2 content-base text-default-secondary" data-testid={testId}>
      <CaseIcon name={icon} />
      <span className="min-w-0">{children}</span>
    </p>
  );
}

/**
 * A fact as a chip with its icon: a person, an agent, a wait, a mode. An agent
 * reads in the info tone (never the green link colour), a person and a plain
 * fact in the neutral tone; `to` makes the whole chip a link. `tip` explains the
 * chip in the design-system tooltip on a focusable chip, so it opens from the
 * keyboard too (never a native title: UX round 1 on #1708, B4). A label cut by
 * its field is named whole by the shared TruncatedText tooltip, on hover and on
 * focus of the chip's link (UX round 3 on #1708, B6); a chip with a `tip` keeps
 * the tip for its explanation.
 */
export function CaseFactChip({
  icon,
  tone = "neutral",
  to,
  tip,
  testId,
  children,
}: {
  icon: IconName;
  tone?: HotTone;
  to?: string;
  tip?: string;
  testId?: string;
  children: React.ReactNode;
}) {
  const chip = (
    <ToneBadge tone={tone} icon={<CaseIcon name={icon} />} data-testid={testId} className="max-w-full">
      {typeof children === "string" && !tip ? (
        <TruncatedText text={children} />
      ) : (
        <span className="min-w-0 truncate">{children}</span>
      )}
    </ToneBadge>
  );
  if (tip && !to) {
    return (
      <Tip content={tip} side="top">
        <BadgeFocusTrigger aria-label={typeof children === "string" ? `${children}. ${tip}` : tip} className="max-w-full">
          {chip}
        </BadgeFocusTrigger>
      </Tip>
    );
  }
  if (!to) return chip;
  return (
    <RouterLink to={to} className="inline-flex max-w-full rounded-sm focus-visible:outline-2 focus-visible:outline-offset-2">
      {chip}
    </RouterLink>
  );
}

/**
 * The autonomy class of a History row as a chip with its icon, the hairline chip of
 * every other fact (#1679: one chip style per strip, advisory A1 of #1708). `count`
 * follows the label in a phase header.
 */
export function CaseAutonomyChip({ autonomy, count, testId }: { autonomy: AutonomyClass; count?: string; testId?: string }) {
  const { t_i18n } = useFormatter();
  const label = t_i18n(AUTONOMY_LABEL[autonomy]);
  return (
    <CaseFactChip icon={AUTONOMY_ICON[autonomy]} tone={AUTONOMY_TONE[autonomy]} testId={testId}>
      {count === undefined ? label : `${label} ${count}`}
    </CaseFactChip>
  );
}
