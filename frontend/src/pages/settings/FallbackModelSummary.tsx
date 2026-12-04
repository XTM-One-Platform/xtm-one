// SPDX-License-Identifier: Apache-2.0

import type { ReactNode } from "react";

import { Badge } from "@/components/ui/badge";
import { ModelRetirementNote } from "@/components/ui/model-retirement";
import { listedModel } from "@/components/ui/model-select-options";
import { useFormatter } from "@/i18n";
import { providerDisplayName } from "@/lib/utils";
import { EmptyDefaultNote } from "./EmptyDefaultNote";
import type { AvailableModel, EmptyDefaultState, LLMProvider } from "@/types";

/**
 * The Fallback Model card's current model: the saved one, else the one the
 * AI Gateway marks (#2596), marked automatic.
 */
export function FallbackModelSummary({
  model,
  providerId,
  models,
  savedProvider,
  inUse,
  providers,
  icon,
  state,
}: {
  model: string | null | undefined;
  providerId?: string | null;
  /** The chat models listed, to flag a retiring saved one. */
  models?: readonly AvailableModel[];
  /** The saved model's provider label. */
  savedProvider: string | null;
  inUse: AvailableModel | null | undefined;
  providers: LLMProvider[] | undefined;
  icon: ReactNode;
  /** Why no model is in use while none is saved (#3778). */
  state?: EmptyDefaultState;
}) {
  const { t_i18n } = useFormatter();
  const automatic = !model && inUse ? inUse : null;
  const unresolved = !model && !automatic && (state === "not_configured" || state === "unknown");
  const provider = automatic
    ? providerDisplayName(automatic.provider, automatic.provider_id ?? null, providers)
    : savedProvider;
  return (
    <div className="flex items-center justify-between rounded-sm bg-elevation-default p-3.5">
      <div className="flex items-center gap-3">
        <div className="flex h-8 w-8 items-center justify-center rounded-sm bg-feedback-success-primary/10">{icon}</div>
        <div>
          <p className="content-base font-medium">{model || automatic?.model || (unresolved ? t_i18n("No fallback model") : t_i18n("Provider defaults"))}</p>
          {unresolved ? (
            <EmptyDefaultNote state={state} features={t_i18n("chat failover")} fallback />
          ) : (
            <span className="content-compact text-default-secondary">
              {provider
                ? t_i18n("Tried first on failover: {provider}", { provider })
                : t_i18n("Failover uses other configured providers' own default models")}
            </span>
          )}
          <ModelRetirementNote model={automatic ?? listedModel(models, model, providerId)} />
        </div>
      </div>
      {automatic ? <Badge variant="secondary" className="content-caption">{t_i18n("Automatic")}</Badge> : null}
    </div>
  );
}
