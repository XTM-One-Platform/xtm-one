// SPDX-License-Identifier: Apache-2.0

import { Icon } from "@filigran/design-system";

import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import type { EmptyDefaultState } from "@/types";

/**
 * Why a card with no saved default has no model in use (#3778): the AI Gateway
 * marks none for the type, or its listing could not be read. Nothing otherwise.
 * *fallback* says it of the card's fallback line, not of its main model.
 */
export function EmptyDefaultNote({
  state,
  features,
  fallback = false,
}: {
  state: EmptyDefaultState | undefined;
  features: string;
  fallback?: boolean;
}) {
  const { t_i18n } = useFormatter();
  if (state === "not_configured") {
    return (
      <p
        role="status"
        // Most installs set no fallback: only a missing main model is a warning.
        className={cn(
          "mt-1 flex items-start gap-1.5 content-compact",
          fallback ? "text-default-secondary" : "text-feedback-warning-primary",
        )}
        data-testid="settings.empty-default-not-configured"
      >
        <Icon name={fallback ? "info" : "triangle-alert"} size={16} aria-hidden className="mt-0.5 shrink-0" />
        {fallback
          ? t_i18n(
              "Fallback not configured: the AI Gateway marks no fallback model for this type and none is picked here. Unavailable until an admin picks one: {features}.",
              { features },
            )
          : t_i18n(
              "Not configured: the AI Gateway marks no default model for this type and none is picked here. Unavailable until an admin picks one: {features}.",
              { features },
            )}
      </p>
    );
  }
  if (state === "unknown") {
    return (
      <p
        className="mt-1 flex items-start gap-1.5 content-compact text-default-secondary"
        data-testid="settings.empty-default-unknown"
      >
        <Icon name="info" size={16} aria-hidden className="mt-0.5 shrink-0" />
        {fallback
          ? t_i18n(
              "Fallback unknown: the AI Gateway's model list could not be read, so whether a fallback is in use is not known.",
            )
          : t_i18n("Unknown: the AI Gateway's model list could not be read, so whether a model is in use is not known.")}
      </p>
    );
  }
  return null;
}
