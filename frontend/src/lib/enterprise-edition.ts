// SPDX-License-Identifier: Apache-2.0

/**
 * What the Enterprise Edition card of Administration > Filigran Experience
 * says, derived from the answers the platform already serves: `edition` and
 * `agentic_source` and the `xtm_license` facts of `GET /platform/config`,
 * `has_db_license` and `has_env_license` of `GET /settings/platform`.
 *
 * The card never guesses. Community Edition is the backend's `edition`
 * ("community"), never the absence of an uploaded license: a platform with no
 * license of its own that is connected to an Enterprise Edition platform is
 * `edition: "enterprise"` with `agentic_source: "ee_platform"`, and reads as
 * Enterprise Edition, on the included allowance. A fact the backend does not
 * serve (why a stored license was refused) is not invented.
 *
 * `ee_platform` is the same state as `useOnIncludedAllowance`
 * (`hooks/useEnterpriseUpsell.ts`: licensed, `agentic_source === "ee_platform"`,
 * XTM One); a test pins that the two read the same source.
 *
 * Pure, and free of the `@/` alias and of Vite globals so `yarn test:unit`
 * (Node, no DOM) can import it.
 */

/** The license facts of `xtm_license` this state reads. */
interface LicenseFacts {
  valid: boolean;
  expired: boolean;
  expiration_prevention: boolean;
  extra_expiration: boolean;
  extra_expiration_days: number;
  license_source: "env_var" | "database" | "none";
}

/**
 * The products that register with XTM One: the backend's `PRODUCT_PLATFORM_IDENTIFIERS`
 * (`backend/app/api/v1/platform.py`) without `opengrc`, which registration rewrites to
 * `opencrq` and a migration already did to the stored rows, so it is never served any
 * more. `openbas` stays: it is tolerated, not renamed, at registration. XTM Hub is not
 * one of them: it is where XTM One registers, so it never reads as a connected platform,
 * whatever else the registrations list holds. A test compares this set with the backend's.
 */
export const CONNECTED_PRODUCT_IDENTIFIERS: ReadonlySet<string> = new Set(["opencti", "openaev", "openbas", "opencrq"]);

interface RegistrationFacts {
  id: string;
  platform_identifier: string;
  platform_title: string;
  healthy: boolean;
  /** `"active"` while registered; an `"unregistered"` row is kept but is no longer connected. */
  status: string;
}

export interface ConnectedPlatform {
  id: string;
  title: string;
  /** Its heartbeat is recent. */
  healthy: boolean;
}

/** The platforms connected to XTM One (active registrations of a product), XTM Hub left out, in the order the registrations come. */
export function connectedPlatforms(registrations: readonly RegistrationFacts[] | undefined): ConnectedPlatform[] {
  return (registrations ?? [])
    .filter((r) => r.status === "active" && CONNECTED_PRODUCT_IDENTIFIERS.has(r.platform_identifier))
    .map((r) => ({ id: r.id, title: r.platform_title, healthy: r.healthy }));
}

type EnterpriseEditionKind =
  /** Copilot mode: editions are an XTM One concept, there is no card. */
  | "none"
  /** The backend says Community Edition. */
  | "community"
  /** Enterprise Edition through a valid Filigran license (environment variable or database). */
  | "enterprise_license"
  /** Enterprise Edition inherited from a connected Enterprise Edition platform, no license of its own. */
  | "ee_platform";

/**
 * The state of the license in force. `not_active` when none is in force
 * (Community Edition, with or without a stored license that was refused) or
 * when the one in force is expired beyond its grace period.
 */
type EnterpriseEditionHealth = "active" | "expiring" | "grace" | "not_active";

export type EnterpriseEditionSource = "env_var" | "database" | "ee_platform";

export interface EnterpriseEditionInput {
  edition: "enterprise" | "community" | "";
  license: LicenseFacts | null;
  agenticSource: string;
  /** A license is stored in the database (`has_db_license`). */
  hasDbLicense: boolean;
  /** `ENTERPRISE_LICENSE` is set (`has_env_license`). */
  hasEnvLicense: boolean;
}

export interface EnterpriseEditionState {
  kind: EnterpriseEditionKind;
  health: EnterpriseEditionHealth;
  /** Where the Enterprise Edition comes from, `null` when the backend does not say. */
  source: EnterpriseEditionSource | null;
  /** A license is stored in the database and is not in force: refused, expired or for another platform. */
  storedButInactive: boolean;
  /** `ENTERPRISE_LICENSE` is set and failed validation. */
  envFailed: boolean;
  /** Days left of the grace period, 0 outside it. */
  graceDays: number;
}

function healthOf(license: LicenseFacts): EnterpriseEditionHealth {
  if (license.expired) return license.extra_expiration ? "grace" : "not_active";
  return license.expiration_prevention ? "expiring" : "active";
}

export function enterpriseEditionState({
  edition,
  license,
  agenticSource,
  hasDbLicense,
  hasEnvLicense,
}: EnterpriseEditionInput): EnterpriseEditionState {
  const valid = license?.valid === true;
  const storedButInactive = hasDbLicense && !valid;
  const envFailed = hasEnvLicense && !valid;
  const base = { storedButInactive, envFailed, graceDays: 0 };

  if (edition === "") return { ...base, kind: "none", health: "not_active", source: null };
  if (edition === "community") return { ...base, kind: "community", health: "not_active", source: null };

  if (license && valid) {
    const health = healthOf(license);
    return {
      ...base,
      kind: "enterprise_license",
      health,
      source: license.license_source === "none" ? null : license.license_source,
      graceDays: health === "grace" ? Math.max(0, license.extra_expiration_days) : 0,
    };
  }
  if (agenticSource === "ee_platform") {
    return { ...base, kind: "ee_platform", health: "active", source: "ee_platform" };
  }
  // The backend says Enterprise Edition and names neither a license nor a platform behind it:
  // shown as the edition it reports, with nothing else claimed.
  return { ...base, kind: "enterprise_license", health: "active", source: null };
}
