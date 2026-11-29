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
 * Settings > AI and models > Media: the fallback model of one generation kind
 * (image, video, speech, music). It serves a generation, once, when the model
 * it ran on fails (provider error, quota, model no longer served); "None"
 * keeps today's error. The default model of the kind is never offered: the
 * backend refuses it at save too.
 */
import { ModelSelect } from "@/components/ui/model-select";
import { useFormatter } from "@/i18n";
import { modelChoiceValue, parseModelChoice, providerDisplayName } from "@/lib/utils";
import type { AvailableModel, LLMProvider } from "@/types";

const NONE = "__none__";

/** The offerings a fallback may be: every model of the kind but the default one (same provider config). */
function fallbackOptions(models: readonly AvailableModel[], defaultChoice: string): AvailableModel[] {
  const { model, providerId } = parseModelChoice(defaultChoice);
  if (!model) return [...models];
  return models.filter((m) => !(m.model === model && (providerId === null || (m.provider_id ?? null) === providerId)));
}

/** The fallback kept when the default becomes *nextDefault*: "" when the new default is that very model. */
export function keptFallback(nextDefault: string, fallback: string): string {
  if (!fallback) return "";
  const { model, providerId } = parseModelChoice(nextDefault);
  const picked = parseModelChoice(fallback);
  const same = !!model && picked.model === model && (providerId === null || picked.providerId === null || picked.providerId === providerId);
  return same ? "" : fallback;
}

/** The provider fields of a fallback choice, written beside its model: `{model, providerId}`, empty on "None". */
export function fallbackChoice(models: readonly AvailableModel[], value: string): { model: string; providerId: string | null } {
  const { model, providerId } = parseModelChoice(value || "");
  if (!model) return { model: "", providerId: null };
  const matched = models.find((m) => m.model === model && (m.provider_id ?? null) === providerId) ?? models.find((m) => m.model === model);
  return { model, providerId: providerId ?? matched?.provider_id ?? null };
}

export function MediaFallbackField({
  id,
  models,
  providers,
  defaultChoice,
  value,
  onValueChange,
}: {
  id: string;
  models: readonly AvailableModel[];
  providers: LLMProvider[] | undefined;
  /** The default model picked in the same form (a `modelChoiceValue`), left out of the list. */
  defaultChoice: string;
  /** The fallback picked, a `modelChoiceValue`; "" for none. */
  value: string;
  onValueChange: (value: string) => void;
}) {
  const { t_i18n } = useFormatter();
  const options = fallbackOptions(models, defaultChoice);
  return (
    <div className="space-y-2">
      <label htmlFor={id} className="content-base font-medium text-default-primary">
        {t_i18n("Fallback model")}
      </label>
      <p id={`${id}-hint`} className="content-compact text-default-secondary">
        {t_i18n("Serves a generation once when its model fails (provider error, quota, model no longer served). None keeps the error.")}
      </p>
      <ModelSelect
        id={id}
        aria-label={t_i18n("Fallback model")}
        aria-describedby={`${id}-hint`}
        models={options}
        providers={providers}
        pinned={[{ value: NONE, label: t_i18n("None") }]}
        value={value || NONE}
        onValueChange={(v) => onValueChange(v === NONE ? "" : v)}
      />
    </div>
  );
}

/** The fallback line of a section's summary card; nothing when none is set. */
export function MediaFallbackSummary({
  model,
  providerId,
  providers,
  models,
}: {
  model: string | null | undefined;
  providerId: string | null | undefined;
  providers: LLMProvider[] | undefined;
  models: readonly AvailableModel[];
}) {
  const { t_i18n } = useFormatter();
  if (!model) return null;
  const provider = providerDisplayName(
    models.find((m) => m.model === model && (m.provider_id ?? null) === (providerId ?? null))?.provider ?? "",
    providerId ?? null,
    providers,
  );
  return (
    <p className="content-compact text-default-secondary" data-testid="settings.media-fallback-summary">
      {provider
        ? t_i18n("Fallback: {model} ({provider})", { model, provider })
        : t_i18n("Fallback: {model}", { model })}
    </p>
  );
}

/** The saved fallback as a picker value. */
export function savedFallback(model: string | null | undefined, providerId: string | null | undefined): string {
  return modelChoiceValue(model, providerId);
}
