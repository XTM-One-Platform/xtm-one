// SPDX-License-Identifier: Apache-2.0

import type { useFormatter } from "@/i18n";

type Translate = ReturnType<typeof useFormatter>["t_i18n"];

/** What the reader is told for the `error` code the OAuth callback redirected with. */
export function oauthErrorDescription(error: string | null, t_i18n: Translate): string {
  if (error === "authorization_denied") {
    return t_i18n("Access was declined or cancelled at the provider. If your organization requires an administrator to approve this application, ask them to grant consent, then authorize again.");
  }
  return t_i18n("The authorization could not be completed. Check the OAuth configuration, then try again.");
}
