// SPDX-License-Identifier: Apache-2.0

import { Icon } from "@filigran/design-system";
import { createElement, useCallback, useMemo } from "react";

import type { SelectOption } from "@/components/ui/searchable-select";
import { useFormatter } from "@/i18n";
import { PROVIDER_DISPLAY_NAMES } from "@/lib/constants";
import { modelChoiceValue, modelOptionLabel, parseModelChoice, providerDisplayName } from "@/lib/utils";
import type { AvailableModel, LLMProvider } from "@/types";

type Translate = (id: string, values?: Record<string, string | number>) => string;
type FormatDate = (iso: string) => string;

/** When a retiring model stops being served, and what replaces it, as far as its provider says. */
export function retirementDescription(
  m: AvailableModel,
  t_i18n: Translate,
  formatDate: FormatDate,
  fallback = false,
): string {
  const date = m.retires_at ? formatDate(m.retires_at) : null;
  const replacement = m.replacement;
  if (fallback) {
    if (date && replacement) return t_i18n("Fallback retires on {date}, replaced by {replacement}", { date, replacement });
    if (date) return t_i18n("Fallback retires on {date}", { date });
    if (replacement) return t_i18n("Fallback being retired, replaced by {replacement}", { replacement });
    return t_i18n("Fallback being retired by its provider");
  }
  if (date && replacement) return t_i18n("Retires on {date}, replaced by {replacement}", { date, replacement });
  if (date) return t_i18n("Retires on {date}", { date });
  if (replacement) return t_i18n("Being retired, replaced by {replacement}", { replacement });
  return t_i18n("Being retired by its provider");
}

/** A retirement date in the gateway's UTC day: read locally, a western zone shows the day before. */
export function useRetirementDate(): FormatDate {
  const { intl } = useFormatter();
  return useCallback((iso: string) => intl.formatDate(new Date(iso), { dateStyle: "medium", timeZone: "UTC" }), [intl]);
}

/** A retiring model warns in its row (when, and for what) and in the field once picked (when). */
function retirementOption(
  m: AvailableModel,
  selectedLabel: string,
  t_i18n: Translate,
  formatDate: FormatDate,
): Pick<SelectOption, "description" | "icon" | "selectedLabel"> {
  if (!m.deprecated) return { selectedLabel };
  const date = m.retires_at ? formatDate(m.retires_at) : null;
  const description = retirementDescription(m, t_i18n, formatDate);
  return {
    description,
    icon: createElement(Icon, {
      name: "triangle-alert",
      size: 16,
      className: "shrink-0 text-feedback-warning-primary",
      "aria-label": description,
    }),
    selectedLabel: date
      ? t_i18n("{model}, retires on {date}", { model: selectedLabel, date })
      : t_i18n("{model}, being retired", { model: selectedLabel }),
  };
}

/**
 * The options of a model picker, for `SearchableSelect`.
 *
 * A model id can be advertised by several provider configs, so each offering
 * sits under its config's header with the bare id as its row, and the field
 * names both once picked (`gpt-4o (OpenAI)`): the row is short, the choice is
 * never ambiguous. Typing a provider's name finds its models.
 *
 * An older saved value pins no provider and so matches no offering; it
 * is offered as its own entry rather than snapped to an arbitrary provider,
 * which is the guess the provider pin exists to remove.
 */
export function modelSelectOptions(
  options: readonly AvailableModel[],
  providers: LLMProvider[] | null | undefined,
  value: string | null | undefined,
  t_i18n: Translate,
  formatDate: FormatDate = (iso) => iso.slice(0, 10),
): SelectOption[] {
  const offerings: SelectOption[] = options.map((m) => ({
    value: modelChoiceValue(m.model, m.provider_id),
    label: m.model,
    ...retirementOption(m, modelOptionLabel(m, providers), t_i18n, formatDate),
    group: providerDisplayName(m.provider, m.provider_id, providers),
    keywords: [m.provider, PROVIDER_DISPLAY_NAMES[m.provider]],
  }));
  if (!value || offerings.some((offering) => offering.value === value)) return offerings;

  const { model, providerId } = parseModelChoice(value);
  if (!model) return offerings;
  const stored = providerId ? providers?.find((p) => p.id === providerId) : undefined;
  const saved: SelectOption = stored
    ? {
        value,
        label: model,
        selectedLabel: modelOptionLabel({ model, provider: stored.provider, provider_id: stored.id }, providers),
        group: providerDisplayName(stored.provider, stored.id, providers),
      }
    : { value, label: providerId ? model : t_i18n("{model}: provider not pinned", { model }) };
  return [saved, ...offerings];
}

/** `modelSelectOptions`, memoised and translated. */
export function useModelSelectOptions(
  options: readonly AvailableModel[] | null | undefined,
  providers: LLMProvider[] | null | undefined,
  value: string | null | undefined,
): SelectOption[] {
  const { t_i18n } = useFormatter();
  const formatDate = useRetirementDate();
  return useMemo(
    () => modelSelectOptions(options ?? [], providers, value, t_i18n, formatDate),
    [options, providers, value, t_i18n, formatDate],
  );
}

/**
 * A saved model's entry in its provider's listing, which carries the retirement
 * the pickers show (#3219, #3766). A legacy save has no provider id: then the
 * saved provider type's entry, else one listed without an id, and none when
 * several match, since which one serves is not known here.
 */
export function listedModel(
  models: readonly AvailableModel[] | undefined,
  model: string | null | undefined,
  providerId: string | null | undefined,
  provider?: string | null,
): AvailableModel | null {
  if (!model || !models) return null;
  const same = (m: AvailableModel) =>
    providerId ? m.provider_id === providerId : provider ? m.provider === provider : !m.provider_id;
  const matches = models.filter((m) => m.model === model && same(m));
  return providerId || matches.length === 1 ? (matches[0] ?? null) : null;
}
