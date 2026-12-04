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

/** The identity provider buttons of the sign-in page. */

import type { ReactNode } from "react";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import type { useAuthConfig } from "@/hooks/api/useAuthApi";
import { useFormatter } from "@/i18n";
import { withBasePath } from "@/lib/base-path";
import type { DesktopBrowserLoginProvider } from "@/types";

function MicrosoftIcon({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 21 21" fill="none" xmlns="http://www.w3.org/2000/svg">
      <rect x="1" y="1" width="9" height="9" fill="#F25022" />
      <rect x="11" y="1" width="9" height="9" fill="#7FBA00" />
      <rect x="1" y="11" width="9" height="9" fill="#00A4EF" />
      <rect x="11" y="11" width="9" height="9" fill="#FFB900" />
    </svg>
  );
}

export function SsoSignInButtons({
  authConfig,
  oidcIcon,
  onBrowserLogin,
}: {
  authConfig: NonNullable<ReturnType<typeof useAuthConfig>["data"]>;
  /** The glyph of an OIDC provider other than Microsoft; the design system has no sign-in one. */
  oidcIcon: ReactNode;
  /** Set inside XTM One Desktop, where SSO runs in the system browser. */
  onBrowserLogin?: (provider: DesktopBrowserLoginProvider) => void;
}) {
  const { t_i18n } = useFormatter();
  if (!authConfig.oidc_enabled && !authConfig.saml_enabled) return null;

  // An identity provider inside the desktop app's webview is where corporate
  // sign-ins break (conditional access, passkeys). In a browser, navigate.
  const signIn = (provider: "oidc" | "saml") => {
    if (onBrowserLogin) {
      onBrowserLogin(provider);
      return;
    }
    window.location.href = withBasePath(`/api/auth/${provider}/login`);
  };

  return (
    <div className="space-y-3">
      {authConfig.oidc_enabled && (
        <Button type="button" variant="outline" className="w-full gap-3 h-11 content-base font-medium" onClick={() => signIn("oidc")}>
          {authConfig.oidc_display_name.toLowerCase().includes("microsoft") ? (
            <MicrosoftIcon className="h-5 w-5" />
          ) : (
            oidcIcon
          )}
          {t_i18n("Continue with {provider}", { provider: authConfig.oidc_display_name })}
        </Button>
      )}

      {authConfig.saml_enabled && (
        <Button type="button" variant="outline" className="w-full gap-3 h-11 content-base font-medium" onClick={() => signIn("saml")}>
          <Icon name="shield" size={16} />
          {t_i18n("Continue with {provider}", { provider: authConfig.saml_display_name })}
        </Button>
      )}

      {/* Divider */}
      {authConfig.local_enabled && (
        <div className="relative my-4">
          <div className="absolute inset-0 flex items-center">
            <div className="w-full border-t border-elevation-subtle-soft" />
          </div>
          <div className="relative flex justify-center content-compact">
            <span className="layer-1 bg-elevation-default px-3 text-default-secondary">
              {t_i18n("or continue with email")}
            </span>
          </div>
        </div>
      )}
    </div>
  );
}
