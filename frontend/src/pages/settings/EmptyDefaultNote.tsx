// SPDX-License-Identifier: Apache-2.0

import { Icon } from "@filigran/design-system";

import { useFormatter } from "@/i18n";
import type { EmptyDefaultState } from "@/types";

/**
 * Why a card with no saved default has no model in use (#3778): the AI Gateway
 * marks none for the type, or its listing could not be read. Nothing otherwise.
 */
export function EmptyDefaultNote({ state, features }: { state: EmptyDefaultState | undefined; features: string }) {
  const { t_i18n } = useFormatter();
  if (state === "not_configured") {
    return (
      <p
        role="status"
        className="mt-1 flex items-start gap-1.5 content-compact text-feedback-warning-primary"
        data-testid="settings.empty-default-not-configured"
      >
        <Icon name="triangle-alert" size={16} aria-hidden className="mt-0.5 shrink-0" />
        {t_i18n(
          "Not configured: the AI Gateway marks no default model for this type, so {features} stay unavailable until an admin picks a model.",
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
        {t_i18n("Unknown: the AI Gateway's model list could not be read, so whether a model is in use is not known.")}
      </p>
    );
  }
  return null;
}
