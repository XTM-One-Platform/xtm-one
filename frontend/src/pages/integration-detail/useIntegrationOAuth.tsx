// SPDX-License-Identifier: Apache-2.0

import { useState, type ReactNode } from "react";
import { useToast } from "@/components/ui/toast";
import { useAuthorizeIntegration } from "@/hooks/api/useIntegrationApi";
import { useFormatter } from "@/i18n";
import { safeHttpUrl } from "@/lib/safe-url";
import type { DeviceAuthorization } from "@/types";
import { DeviceAuthorizationDialog } from "./DeviceAuthorizationDialog";

/**
 * Start an integration's OAuth sign-in from any page: the provider's consent
 * screen (this window leaves for it; the callback returns to the integration's
 * page) or, for an API that signs in with a code, the dialog showing it.
 * Render `dialog` once in the page; call `start(integrationId)` from the button
 * (`{ withCode: true }` for a provider whose own app signs people in with a code:
 * its failures are titled as a sign-in, not as OAuth).
 */
export function useIntegrationOAuth(): {
  start: (integrationId: string, options?: { withCode?: boolean }) => void;
  /** The integration whose sign-in is being started, if any. */
  pendingId: string | null;
  dialog: ReactNode;
} {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const authorize = useAuthorizeIntegration();
  const [device, setDevice] = useState<{ integrationId: string; flow: DeviceAuthorization | null }>({ integrationId: "", flow: null });

  const start = (integrationId: string, options?: { withCode?: boolean }) => {
    const failedTitle = options?.withCode ? t_i18n("Sign-in failed") : t_i18n("OAuth failed");
    authorize.mutate(integrationId, {
      onSuccess: (data) => {
        if (data.device_authorization) {
          setDevice({ integrationId, flow: data.device_authorization });
        } else if (data.authorize_url) {
          // Followed only as the web address it must be: never a `javascript:`
          // or `data:` value, whatever the response carries.
          const url = safeHttpUrl(data.authorize_url);
          if (url) window.location.assign(url);
          else toast({ title: failedTitle, description: t_i18n("Could not start authorization flow."), variant: "error" });
        }
      },
      onError: (err) => {
        toast({ title: failedTitle, description: err.message || t_i18n("Could not start authorization flow."), variant: "error" });
      },
    });
  };

  return {
    start,
    pendingId: authorize.isPending ? (authorize.variables ?? null) : null,
    dialog: <DeviceAuthorizationDialog integrationId={device.integrationId} flow={device.flow} onClose={() => setDevice((d) => ({ ...d, flow: null }))} />,
  };
}
