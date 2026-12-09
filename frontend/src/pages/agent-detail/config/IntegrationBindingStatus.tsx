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

import { Icon } from "@filigran/design-system";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Tip } from "@/components/ui/tooltip";
import { INTEGRATION_PROVIDER_NAMES, INTEGRATION_STATUS } from "@/lib/constants";
import { HEALTH_TEXT, integrationHealth } from "@/lib/integration-health";
import { cn } from "@/lib/utils";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import type { Integration } from "@/types";

/**
 * The state mark at the end of a bound integration's row. The icon is the
 * one the Integrations page uses for the same state, and carries the reason
 * as its tooltip and accessible name: a bare cross said nothing.
 */
export function IntegrationBindingStatusIcon({ integration }: { integration: Integration }) {
  const { t_i18n } = useFormatter();
  const { user, isAdmin } = useAuth();
  const health = integrationHealth(integration, user?.id, isAdmin);
  const cfg = INTEGRATION_STATUS[health.displayed] ?? INTEGRATION_STATUS.disconnected;
  const Icon = cfg.icon;
  const label = health.reason ? `${t_i18n(cfg.label)}. ${t_i18n(HEALTH_TEXT[health.reason])}` : t_i18n(cfg.label);
  return (
    <Tip content={label}>
      <span role="img" aria-label={label} className="shrink-0">
        <Icon className={cn("h-4 w-4", cfg.color)} />
      </span>
    </Tip>
  );
}

/**
 * Under a bound integration's row, when it cannot serve the agent: why, and
 * the way out. An OAuth problem the viewer may resolve gets the sign-in right
 * here (the same flow as the integration's page); the rest points at the
 * integration, or at whoever can authorize it. Renders nothing when healthy.
 */
export function IntegrationBindingIssue({
  integration,
  onAuthorize,
  authorizing = false,
}: {
  integration: Integration;
  onAuthorize: (integrationId: string) => void;
  authorizing?: boolean;
}) {
  const { t_i18n } = useFormatter();
  const { user, isAdmin } = useAuth();
  const health = integrationHealth(integration, user?.id, isAdmin);
  if (!health.reason) return null;

  const cfg = INTEGRATION_STATUS[health.displayed] ?? INTEGRATION_STATUS.disconnected;
  const ownAccount = integration.credential_mode === "per_user" && !!integration.uses_own_credential;
  const reauthorize = health.displayed === "reauthorize" || health.displayed === "error" || (!ownAccount && integration.has_access_token);
  const provider = INTEGRATION_PROVIDER_NAMES[integration.provider] ?? integration.provider;

  let authorizeLabel = reauthorize ? t_i18n("Re-authorize") : t_i18n("Authorize");
  if (ownAccount) authorizeLabel = t_i18n("Connect your account with {provider}", { provider });

  return (
    <div
      data-slot="integration-binding-issue"
      className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-t border-elevation-subtle-soft px-3 py-2"
    >
      <p className={cn("content-caption min-w-0 flex-1", health.displayed === "error" ? "text-feedback-error-primary" : "text-feedback-warning-primary")}>
        {t_i18n(HEALTH_TEXT[health.reason])}
        {health.authorizeHint && <> {t_i18n(HEALTH_TEXT[health.authorizeHint])}</>}
      </p>
      {health.canAuthorize ? (
        <Button
          size="sm"
          variant={cfg.badge === "destructive" ? "default" : "secondary"}
          className="shrink-0 gap-1.5"
          disabled={authorizing}
          onClick={() => onAuthorize(integration.id)}
        >
          <Icon name="external-link" size={16} aria-hidden />
          {authorizeLabel}
        </Button>
      ) : (
        <Button asChild size="sm" variant="ghost" className="shrink-0 gap-1.5">
          <Link to={`/integrations/${integration.id}`}>
            <Icon name="external-link" size={16} aria-hidden />
            {t_i18n("Open the integration")}
          </Link>
        </Button>
      )}
    </div>
  );
}
