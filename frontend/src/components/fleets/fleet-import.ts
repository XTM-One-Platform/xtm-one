/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

/**
 * The "Import fleet" dialog's pure parts: what a file may be, how the dry-run
 * plan of `POST /fleets/apply` reads, whether it may be applied, and the toast
 * once it was.
 */
import type { FleetSpecChange, FleetSpecPlan } from "@/hooks/api/useFleetApi";

type Translate = (text: string, values?: Record<string, string | number>) => string;

/** The `spec_text` ceiling of `FleetSpecApply` (characters). */
export const FLEET_SPEC_MAX_CHARS = 2_000_000;

/** The files the chooser offers: an export of this dialog's sibling, or a YAML spec. */
export const FLEET_SPEC_ACCEPT = "application/json,.json,.yaml,.yml,application/yaml,text/yaml";

/** Why a picked file is refused before it is sent, or null. */
export function fleetSpecFileProblem(text: string, t: Translate): string | null {
  if (!text.trim()) return t("The file is empty.");
  if (text.length > FLEET_SPEC_MAX_CHARS) return t("The file is too large to import: 2 MB at most.");
  return null;
}

/** The plan's object kinds, catalog keys. @i18n-keys */
const OBJECT_LABELS = {
  fleet: "Fleet",
  workspace: "Workspace",
  member: "Member",
  agent: "Agent",
  connected: "Connected",
} as const;

/** The plan's actions, catalog keys. @i18n-keys */
const ACTION_LABELS = {
  create: "Create",
  add: "Add",
  update: "Update",
  remove: "Remove",
  unchanged: "Unchanged",
} as const;

/** One line of the plan, its words translated. */
export interface FleetImportRow {
  key: string;
  object: string;
  name: string;
  action: FleetSpecChange["action"];
  actionLabel: string;
  detail: string;
}

/** The plan's lines: what is written first, what stays as it is last. */
export function fleetImportRows(plan: FleetSpecPlan, t: Translate): FleetImportRow[] {
  const order: Record<FleetSpecChange["action"], number> = { create: 0, add: 1, update: 2, remove: 3, unchanged: 4 };
  return plan.changes
    .map((change, index) => ({ change, index }))
    .sort((a, b) => order[a.change.action] - order[b.change.action] || a.index - b.index)
    .map(({ change, index }) => ({
      key: `${index}-${change.object}-${change.name}`,
      object: t((OBJECT_LABELS as Record<string, string>)[change.object] ?? change.object),
      name: change.name,
      action: change.action,
      actionLabel: t(ACTION_LABELS[change.action] ?? change.action),
      detail: change.detail,
    }));
}

/** An unresolved reference blocks the apply unless the person accepts a partial import. */
export function canApplyFleetImport(plan: FleetSpecPlan, allowPartial: boolean): boolean {
  return plan.unresolved.length === 0 || allowPartial;
}

/** The toast once the fleet was imported. */
export function fleetImportSummary(
  plan: FleetSpecPlan,
  t: Translate,
): { title: string; lines: string[]; variant: "success" | "info" } {
  const written = plan.changes.filter((c) => c.action !== "unchanged").length;
  const lines = [
    t("{count, plural, =0 {Nothing needed to change.} one {# change was applied.} other {# changes were applied.}}", { count: written }),
    t("Every imported automation is switched off until you turn it on."),
  ];
  if (plan.unresolved.length > 0) lines.push(t("Left out:"), ...plan.unresolved);
  lines.push(...plan.warnings);
  const attention = plan.unresolved.length > 0 || plan.warnings.length > 0;
  return { title: t("Fleet imported"), lines, variant: attention ? "info" : "success" };
}
