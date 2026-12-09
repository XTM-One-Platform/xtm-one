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
 * The words every surface uses for a deprecated handover: one its agent no
 * longer reaches (its owner lost access to the target, or a company-managed
 * agent's target is no longer company-managed). It grants nothing until the
 * target is shared back. A target is named only when the reader may open it
 * (the server sends `name: null` otherwise).
 */

type Translate = (id: string, values?: Record<string, string | number>) => string;
type FormatList = (items: string[]) => string;

export interface DeprecatedTarget {
  id: string;
  name: string | null;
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
