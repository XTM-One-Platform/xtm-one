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
 * The words every surface uses for a handover that grants nothing: a
 * deprecated one, which its agent no longer reaches (its owner lost access to
 * the target, or a company-managed agent's target is no longer
 * company-managed) until the target is shared back, or one the target fleet's
 * exposure rule refuses. A target is named only when the reader may open it
 * (the server sends `name: null` otherwise).
 */

type Translate = (id: string, values?: Record<string, string | number>) => string;
type FormatList = (items: string[]) => string;

export interface DeprecatedTarget {
  id: string;
  name: string | null;
  /** `deprecated`: inactive until shared back; `not_exposed`: refused by the target fleet's exposure rule. */
  reason?: "deprecated" | "not_exposed";
  /** Whether the reader's own turns still reach it (the run's filter, no administrator bypass). */
  reached?: boolean;
}

/**
 * The targets the reader's own use of the agent does not reach: `reached`
 * from the server (an administrator is named a target their turns still do
 * not reach), else the unnamed ones.
 */
export function unreachedByReader<T extends DeprecatedTarget>(targets: T[]): T[] {
  return targets.filter((target) => (target.reached === undefined ? target.name === null : !target.reached));
}

/** The named targets in order, then one phrase for those the reader may not open. */
function deprecatedTargetsLabel(targets: DeprecatedTarget[], t_i18n: Translate, formatList: FormatList): string {
  const named = targets.flatMap((target) => (target.name ? [target.name] : []));
  const hidden = targets.length - named.length;
  const parts = hidden > 0
    ? [...named, t_i18n("{count, plural, one {an agent you cannot open} other {# agents you cannot open}}", { count: hidden })]
    : named;
  return formatList(parts);
}

/** The sentence a surface shows when the agent is used: which handovers are inactive, and why. */
export function deprecatedHandoversSentence(targets: DeprecatedTarget[], t_i18n: Translate, formatList: FormatList): string {
  return t_i18n(
    "{count, plural, one {The handover to {targets} is inactive: this agent no longer reaches it.} other {The handovers to {targets} are inactive: this agent no longer reaches them.}}",
    { count: targets.length, targets: deprecatedTargetsLabel(targets, t_i18n, formatList) },
  );
}

/** What ends it, for a reader who may edit the agent. */
export function deprecatedHandoversRemedy(count: number, t_i18n: Translate): string {
  return t_i18n(
    "{count, plural, one {Ask the target's owner to share it back, or remove the handover.} other {Ask the targets' owners to share them back, or remove the handovers.}}",
    { count },
  );
}

/** The sentence for handovers the exposure rule refuses: the target is a home member of a fleet that does not expose it. */
export function refusedHandoversSentence(targets: DeprecatedTarget[], t_i18n: Translate, formatList: FormatList): string {
  return t_i18n(
    "{count, plural, one {The handover to {targets} is refused: the target belongs to another fleet that does not expose it.} other {The handovers to {targets} are refused: their targets belong to other fleets that do not expose them.}}",
    { count: targets.length, targets: deprecatedTargetsLabel(targets, t_i18n, formatList) },
  );
}

/** What ends a refused handover, for a reader who may edit the agent. */
export function refusedHandoversRemedy(count: number, t_i18n: Translate): string {
  return t_i18n(
    "{count, plural, one {Ask the fleet's owner to expose the target, or remove the handover.} other {Ask the fleets' owners to expose the targets, or remove the handovers.}}",
    { count },
  );
}
