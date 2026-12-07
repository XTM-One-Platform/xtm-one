// SPDX-License-Identifier: Apache-2.0

import { Icon } from "@filigran/design-system";
import type { ReactNode } from "react";

import { Badge } from "@/components/ui/badge";
import { ModelRetirementNote } from "@/components/ui/model-retirement";
import { listedModel } from "@/components/ui/model-select-options";
import { useFormatter } from "@/i18n";
import { providerDisplayName } from "@/lib/utils";
import { EmptyDefaultNote } from "./EmptyDefaultNote";
import type { AvailableModel, EmptyDefaultState, LLMProvider } from "@/types";

/**
 * The Image Generation card's current model: the saved one, else the one
 * generation really runs on (a built-in or AI Gateway default), marked automatic.
 */
export function ImageModelSummary({
  model,
  providerId,
  provider,
  models,
  providerName,
  inUse,
  providers,
  state,
  children,
}: {
  model: string | null | undefined;
  providerId?: string | null;
  /** The saved provider type, for a legacy save without a provider id. */
  provider?: string | null;
  /** The image models listed, to flag a retiring saved one. */
  models?: readonly AvailableModel[];
  /** The saved model's provider, or the first image provider. */
  providerName: string | null;
  inUse: AvailableModel | null | undefined;
  providers: LLMProvider[] | undefined;
  /** Why no model is in use while none is saved (#3778). */
  state?: EmptyDefaultState;
  /** Lines under the provider line, inside the tile (the fallback line), as the other Media cards. */
  children?: ReactNode;
}) {
  const { t_i18n } = useFormatter();
  const automatic = !model && inUse ? inUse : null;
  // No provider is named for a model that does not resolve: it would read as configured.
  const unresolved = !model && !automatic && (state === "not_configured" || state === "unknown");
  const shownProvider = automatic
    ? providerDisplayName(automatic.provider, automatic.provider_id ?? null, providers)
    : unresolved
      ? null
      : providerName;
  return (
    <div className="flex items-center justify-between rounded-sm bg-elevation-default p-3.5">
      <div className="flex items-center gap-3">
        <div className="flex h-8 w-8 items-center justify-center rounded-sm bg-filigran-ia-primary/10">
          <Icon name="image" size={16} aria-hidden className="text-filigran-ia-primary" />
        </div>
        <div>
          <p className="content-base font-medium">
            {model || automatic?.model || t_i18n("No image model selected")}
          </p>
          <span className="content-compact text-default-secondary">
            {shownProvider
              ? t_i18n("Image Provider: {provider}", { provider: shownProvider })
              : t_i18n('Click "Configure" to pick a default image model')}
          </span>
          <ModelRetirementNote model={automatic ?? listedModel(models, model, providerId, provider)} />
          {!model && !automatic ? <EmptyDefaultNote state={state} features={t_i18n("image generation")} /> : null}
          {children}
        </div>
      </div>
      {model ? (
        <Badge variant="success" className="content-caption"><Icon name="check" size={16} aria-hidden className="mr-1" />{t_i18n("Active")}</Badge>
      ) : automatic ? (
        <Badge variant="secondary" className="content-caption">{t_i18n("Automatic")}</Badge>
      ) : null}
    </div>
  );
}
