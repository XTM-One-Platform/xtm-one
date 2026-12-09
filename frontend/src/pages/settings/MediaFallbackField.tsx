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
 * backend refuses it at save too, with a coded 422 this field words inline
 * (`mediaFallbackRefusal`) instead of the global toast.
 */
import { ModelRetirementNote } from "@/components/ui/model-retirement";
import { ModelSelect } from "@/components/ui/model-select";
import { listedModel } from "@/components/ui/model-select-options";
import { SettingsField, settingsFieldHintId } from "@/components/ui/settings-form";
import { useFormatter } from "@/i18n";
import { mediaFallbackRefusalOf } from "@/lib/media-fallback-refusal";
import { modelChoiceValue, parseModelChoice, providerDisplayName } from "@/lib/utils";
import { EmptyDefaultNote } from "./EmptyDefaultNote";
import type { AvailableModel, EmptyDefaultState, LLMProvider } from "@/types";

const NONE = "__none__";

/** The media kinds whose fallback the backend checks at save (`media_fallback_settings.REFUSAL_CODES`). */
export type MediaFallbackKind = "image" | "speech" | "music";

/** The refusal of *kind*'s fallback in the reader's language, or `undefined` when the error is not one. */
export function mediaFallbackRefusal(
  error: unknown,
  kind: MediaFallbackKind,
  t_i18n: (key: string, values?: Record<string, string>) => string,
): string | undefined {
  const refusal = mediaFallbackRefusalOf(error);
  if (!refusal || refusal.kind !== kind) return undefined;
  const model = refusal.model ?? "";
  switch (refusal.code) {
    case "fallback_is_default":
      return t_i18n("{model} is already the default model: pick another fallback, or None.", { model });
    case "fallback_not_listed":
      return t_i18n("{model} is no longer offered by its provider: pick one the list offers.", { model });
    case "fallback_list_failed":
      return t_i18n("The models of {provider} could not be read to check this fallback: try again, or pick another.", {
        provider: refusal.provider ?? "",
      });
    default:
      return t_i18n("The provider of this fallback is no longer configured: pick another fallback model.");
  }
}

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
  error,
}: {
  id: string;
  models: readonly AvailableModel[];
  providers: LLMProvider[] | undefined;
  /** The default model picked in the same form (a `modelChoiceValue`), left out of the list. */
  defaultChoice: string;
  /** The fallback picked, a `modelChoiceValue`; "" for none. */
  value: string;
  onValueChange: (value: string) => void;
  /** The save refusal of this fallback, worded (`mediaFallbackRefusal`): shown instead of the helper. */
  error?: string;
}) {
  const { t_i18n } = useFormatter();
  const options = fallbackOptions(models, defaultChoice);
  return (
    <SettingsField
      id={id}
      label={t_i18n("Fallback Model")}
      helper={t_i18n("Serves a generation once when its model fails (provider error, quota, model no longer served). None keeps the error.")}
      error={error}
    >
      <ModelSelect
        id={id}
        aria-label={t_i18n("Fallback Model")}
        aria-describedby={settingsFieldHintId(id)}
        aria-invalid={error ? true : undefined}
        models={options}
        providers={providers}
        pinned={[{ value: NONE, label: t_i18n("None") }]}
        value={value || NONE}
        onValueChange={(v) => onValueChange(v === NONE ? "" : v)}
      />
    </SettingsField>
  );
}

/** The fallback line of a section's summary card; nothing when none is set or marked. */
export function MediaFallbackSummary({
  model: saved,
  providerId: savedProviderId,
  providers,
  models,
  inUse,
  state,
  features = "",
}: {
  model: string | null | undefined;
  providerId: string | null | undefined;
  providers: LLMProvider[] | undefined;
  models: readonly AvailableModel[];
  /** The AI Gateway's marked fallback, named while none is saved (#3627). */
  inUse?: AvailableModel | null;
  /** Why none is in use while none is saved (#3778), and what then goes without one. */
  state?: EmptyDefaultState;
  features?: string;
}) {
  const { t_i18n } = useFormatter();
  const model = saved || inUse?.model;
  if (!model) return <EmptyDefaultNote state={state} features={features} fallback />;
  const providerId = saved ? savedProviderId : inUse?.provider_id;
  // One entry names the provider and carries the retirement.
  const entry = saved ? listedModel(models, saved, savedProviderId) : inUse;
  const provider = providerDisplayName(entry?.provider ?? "", providerId ?? null, providers);
  return (
    <>
      <p className="content-compact text-default-secondary" data-testid="settings.media-fallback-summary">
        {provider
          ? t_i18n("Fallback: {model} ({provider})", { model, provider })
          : t_i18n("Fallback: {model}", { model })}
      </p>
      <ModelRetirementNote model={entry} fallback />
    </>
  );
}

/** The saved fallback as a picker value. */
export function savedFallback(model: string | null | undefined, providerId: string | null | undefined): string {
  return modelChoiceValue(model, providerId);
}
