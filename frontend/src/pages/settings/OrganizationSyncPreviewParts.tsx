// SPDX-License-Identifier: Apache-2.0

/**
 * The reasons a sync pairing takes no outbound (#1982 S4), shown by the Edit dialog. The row-level
 * previews these parts also drew are gone (#3923).
 */

/**
 * The reasons GET /syncs/directions gives for a pairing without outbound (backend DIRECTIONS of
 * organization_context_outbound.py), listed so the catalogs translate them; an unknown one shows as sent.
 * @i18n-keys
 */
const OUTBOUND_REASONS = {
  openaev_asset_groups: "Planned: OpenAEV asset group writes are not wired for syncs yet.",
  opencti_pirs: "Planned: OpenCTI PIR writes are not wired for syncs yet.",
  opencti_assets: "OpenCTI Systems are owned by its connectors.",
  openaev_software: "OpenAEV software inventory is read from its agents.",
  other: "This pairing reads only.",
} as const;

const KNOWN_REASONS: readonly string[] = Object.values(OUTBOUND_REASONS);

export const reasonLabel = (t_i18n: (key: string) => string, reason: string): string => (KNOWN_REASONS.includes(reason) ? t_i18n(reason) : reason);
