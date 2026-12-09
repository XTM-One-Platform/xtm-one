// SPDX-License-Identifier: Apache-2.0

import { displayedIntegrationStatus, scopesNotGranted } from "@/lib/constants";
import { canAuthorizeIntegration, isPerUserIntegration } from "@/lib/oauth-share";
import type { Integration } from "@/types";

/**
 * The sentences `integrationHealth` can answer with, read by
 * `t_i18n(HEALTH_TEXT[code])`. @i18n-keys
 */
export const HEALTH_TEXT = {
  own_missing: "You have not connected your own account on this integration yet.",
  own_reauthorize: "Your authorization expired or was revoked: connect your account again.",
  own_error: "Your connected account could not be used: connect it again.",
  scopes_not_granted: "Some requested permissions were not granted: authorize again and accept all of them.",
  scopes_changed: "The integration's permissions changed: authorize again to sync.",
  oauth_unauthorized: "The OAuth credentials are set but nobody has authorized the connection yet.",
  not_established: "Configured, but the connection is not established yet.",
  untested: "The connection has not been tested yet.",
  oauth_test_failed: "The last connection test failed: the access token may have expired, authorize again.",
  test_failed: "The last connection test failed: check the integration's credentials.",
  oauth_disconnected: "No account is connected: authorize the integration with OAuth.",
  credentials_missing: "Not connected: the integration's credentials are missing.",
  ask_admin: "Ask an administrator to authorize it.",
  ask_owner: "Ask its owner to authorize it.",
} as const;

type HealthCode = keyof typeof HEALTH_TEXT;

/**
 * Why a bound integration cannot serve its agent as things stand, and what the
 * viewer can do about it from where they are. `displayed` is the
 * status to show, a key of `INTEGRATION_STATUS`; `reason` says what is wrong (read it
 * through `HEALTH_TEXT`), null when nothing is.
 */
export interface IntegrationHealth {
  /** The status to show: the Integrations page's, or the viewer's own account's. */
  displayed: string;
  reason: HealthCode | null;
  /** An OAuth sign-in is what would resolve it. */
  needsOAuth: boolean;
  /** The viewer may start that sign-in (the backend's `start_oauth` rule). */
  canAuthorize: boolean;
  /** Who to turn to when `needsOAuth` and the viewer may not authorize; null otherwise. */
  authorizeHint: HealthCode | null;
}

const HEALTHY: IntegrationHealth = { displayed: "connected", reason: null, needsOAuth: false, canAuthorize: false, authorizeHint: null };

type HealthInput = Pick<
  Integration,
  | "auth_type" | "status" | "scopes" | "required_scopes" | "has_access_token" | "missing_scopes" | "connection_test_status"
  | "is_company_managed" | "user_id" | "can_authorize" | "credential_mode" | "uses_own_credential" | "my_credential"
>;

/**
 * Read an integration's state the way the agent's tool configuration needs
 * it: the same displayed status as the Integrations page, except that on an
 * integration whose people each connect their own account, the viewer's own
 * account decides (the integration's own token is not what their chats use).
 */
export function integrationHealth(
  integration: HealthInput,
  userId: string | null | undefined,
  isAdmin: boolean,
): IntegrationHealth {
  const oauth = integration.auth_type === "oauth";
  // A person acting with their own account signs in for themselves, which the
  // backend allows for anyone the integration is shared with.
  const ownAccount = isPerUserIntegration(integration) && !!integration.uses_own_credential;

  let status: string;
  let reason: HealthCode;
  if (ownAccount) {
    const credential = integration.my_credential ?? null;
    if (!credential) {
      status = "disconnected";
      reason = "own_missing";
    } else if (credential.status === "reauthorize") {
      status = "reauthorize";
      reason = "own_reauthorize";
    } else if (credential.status === "error") {
      status = "error";
      reason = "own_error";
    } else {
      return HEALTHY;
    }
  } else {
    status = displayedIntegrationStatus(integration);
    switch (status) {
      case "connected":
        return HEALTHY;
      case "reauthorize":
        reason = scopesNotGranted(integration).length > 0 ? "scopes_not_granted" : "scopes_changed";
        break;
      case "configured":
        reason = oauth ? "oauth_unauthorized" : "not_established";
        break;
      case "untested":
        reason = "untested";
        break;
      case "error":
        reason = oauth ? "oauth_test_failed" : "test_failed";
        break;
      default:
        status = "disconnected";
        reason = oauth ? "oauth_disconnected" : "credentials_missing";
    }
  }

  const needsOAuth = oauth && (status === "reauthorize" || status === "configured" || status === "disconnected" || status === "error");
  const canAuthorize = needsOAuth && (ownAccount || canAuthorizeIntegration(integration, userId, isAdmin));
  return {
    displayed: status,
    reason,
    needsOAuth,
    canAuthorize,
    authorizeHint: needsOAuth && !canAuthorize
      ? (integration.is_company_managed ? "ask_admin" : "ask_owner")
      : null,
  };
}
