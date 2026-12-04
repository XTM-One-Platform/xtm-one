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
 * The signed-in person's own last successful sign-ins, on Profile > Profile, so
 * they can spot one they did not make. Enterprise Edition; hidden when the
 * administrator shows none.
 */
import { Icon } from "@filigran/design-system";

import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { useLoginHistory } from "@/hooks/api/useLoginHistoryApi";
import { useAgenticAIEnabled } from "@/hooks/usePlatformConfig";
import { useFormatter } from "@/i18n";
import { displayTimeZone } from "@/lib/display-time-zone";
import type { LoginHistory } from "@/types";

/** @i18n-keys */
const METHOD_LABELS = {
  local: "Password",
  oidc: "SSO (OpenID Connect)",
  saml: "SSO (SAML)",
  desktop: "XTM One Desktop",
  mcp_oauth: "Password (MCP authorization)",
} as const satisfies Record<LoginHistory["entries"][number]["method"], string>;

export function LoginHistoryCard() {
  const { t_i18n, intl } = useFormatter();
  const licensed = useAgenticAIEnabled();
  const { data, isError } = useLoginHistory(licensed);

  if (!licensed || data?.limit === 0 || (!data && !isError)) return null;

  return (
    <Card data-testid="profile.login-history">
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 content-base">
          <Icon name="clock" size={16} className="text-default-secondary" />
          {t_i18n("Recent sign-ins")}
        </CardTitle>
        <CardDescription className="content-compact">
          {t_i18n("Your last successful sign-ins. If you do not recognize one, contact your administrator.")}
        </CardDescription>
      </CardHeader>
      <CardContent className="pt-0">
        {!data ? (
          <p className="content-compact text-feedback-error-primary">{t_i18n("Your sign-in history could not be loaded.")}</p>
        ) : data.entries.length === 0 ? (
          <p className="content-compact text-default-secondary">{t_i18n("No sign-in recorded yet.")}</p>
        ) : (
          <ul className="divide-y divide-[var(--border-elevation-subtle)] rounded-sm bg-elevation-default">
            {data.entries.map((entry) => (
              <li key={entry.id} className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 content-compact">
                <time dateTime={entry.signed_in_at} className="text-default-primary">{intl.formatDate(entry.signed_in_at, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", timeZone: displayTimeZone() })}</time>
                <span className="text-default-secondary">{t_i18n(METHOD_LABELS[entry.method])}</span>
              </li>
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
