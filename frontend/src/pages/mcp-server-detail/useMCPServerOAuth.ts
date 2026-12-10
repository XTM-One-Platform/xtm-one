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

import { useToast } from "@/components/ui/toast";
import { useAuthorizeMCPServer } from "@/hooks/api/useMCPServerApi";
import { useFormatter } from "@/i18n";
import { safeHttpUrl } from "@/lib/safe-url";

/**
 * Start an MCP server's OAuth sign-in: this window leaves for the provider's
 * consent screen, which the callback returns from. The URL is followed only as
 * the http(s) address it must be, never a `javascript:` or `data:` value,
 * whatever the response carries.
 */
export function useMCPServerOAuth(): { start: (serverId: string) => void; isPending: boolean } {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const authorize = useAuthorizeMCPServer();
  const fail = (description?: string) =>
    toast({ title: t_i18n("OAuth failed"), description: description || t_i18n("Could not start authorization flow."), variant: "error" });

  const start = (serverId: string) => {
    authorize.mutate(serverId, {
      onSuccess: (data) => {
        if (!data.authorize_url) return;
        const url = safeHttpUrl(data.authorize_url);
        if (url) window.location.assign(url);
        else fail();
      },
      onError: (err) => fail(err.message),
    });
  };

  return { start, isPending: authorize.isPending };
}
