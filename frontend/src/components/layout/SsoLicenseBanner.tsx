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
 * Full-width notice an administrator sees on every page while the license that
 * keeps single sign-on and SCIM on ends within 30 days, when either is in use
 * (`core/sso_helpers.license_end_notice`). There is no grace beyond the
 * license's own: on that date sign-in falls back to passwords and SCIM only
 * deactivates and deletes accounts.
 */
import { Link } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { useMe } from "@/hooks/api/useAuthApi";
import { useSsoLicenseNotice } from "@/hooks/api/useSsoApi";
import { useIsXtmOne } from "@/hooks/usePlatformConfig";
import { useFormatter } from "@/i18n";
import { formatDate } from "@/lib/utils";

export function SsoLicenseBanner() {
  const { t_i18n } = useFormatter();
  const { data: user } = useMe();
  const { data: notice } = useSsoLicenseNotice(user?.role === "admin");
  // The license card: Filigran Experience in XTM One, Settings > Platform in Copilot mode (#3603).
  const licensePath = useIsXtmOne() ? "/filigran-experience" : "/settings/platform";
  if (!notice) return null;

  return (
    <div
      role="alert"
      data-testid="sso-license-banner"
      className="flex items-start gap-3 border-b border-feedback-alert-primary/30 bg-warning-box px-4 py-2.5 content-base text-feedback-warning-primary sm:px-6"
    >
      <Icon name="triangle-alert" size={16} className="mt-0.5 shrink-0" />
      <div className="min-w-0 flex-1 leading-relaxed">
        <span className="font-semibold">{t_i18n("The license ends on {date}.", { date: formatDate(notice.ends_at) })}</span>
        {notice.sso && <span> {t_i18n("Single sign-on then stops: users sign in with a password.")}</span>}
        {notice.scim && <span> {t_i18n("SCIM provisioning then only deactivates and deletes accounts.")}</span>}{" "}
        <Link to={licensePath} className="font-semibold underline underline-offset-2">
          {t_i18n("Renew the license")}
        </Link>
      </div>
    </div>
  );
}
