// SPDX-License-Identifier: Apache-2.0

/**
 * The signals configuration page's rules (#4640, distribution S1b of #4639): its routes, the status dot of the
 * Signals header button, and the words of the Sources tab. Pure, so they are unit-tested.
 *
 * The page replaces the signal sources page (#1519): `/ctem/signals/configuration/<tab>` with three tabs, Sources
 * (one row per integration and its intake switch, #4642), Paths (the trigger paths and the sources each one routes,
 * the former page) and Destinations (OpenCRQ, OpenCTI and OpenAEV, off by default, their state read live, #4787). The former `/ctem/signals/sources` link opens the Paths tab with its query kept.
 */
import type { HotTone } from "@/components/ui/tone-badge";
import type { CtemSignalPath, ExposureIntakeIntegration } from "@/hooks/api/useCtemSignalsApi";
import { pathStatus, sourceState, connectedProviders } from "./signal-sources";

const SIGNALS_CONFIGURATION_PATH = "/ctem/signals/configuration";

export const CONFIGURATION_TABS = ["overview", "sources", "paths", "destinations"] as const;
export type ConfigurationTab = (typeof CONFIGURATION_TABS)[number];

/** The link to one tab of the configuration page, its query kept (`?path=...` on Paths). */
export function configurationHref(tab: ConfigurationTab = "overview", search = ""): string {
  const query = search && !search.startsWith("?") ? `?${search}` : search;
  return `${SIGNALS_CONFIGURATION_PATH}/${tab}${query === "?" ? "" : query}`;
}

/** The page of one trigger path (#4686 slice 3a): its integrations, added and removed there. */
export function signalPathHref(pathId: string): string {
  return `${SIGNALS_CONFIGURATION_PATH}/paths/${encodeURIComponent(pathId)}`;
}

/** The page of one added source (#4686 slice 3b), keyed `provider:integration_id` as its Sources row. */
export function signalSourceHref(sourceKey: string): string {
  return `${SIGNALS_CONFIGURATION_PATH}/sources/${encodeURIComponent(sourceKey)}`;
}

/** The tab a URL segment names; anything else reads as the Overview, the first tab (#4686 slice 3c). */
export function readConfigurationTab(segment: string | undefined): ConfigurationTab {
  return CONFIGURATION_TABS.find((t) => t === segment) ?? "overview";
}

/**
 * The status dot of the Configuration button: `error` (red) when a trigger path or an integration of a finding
 * source reads Error, `attention` (amber) when a webhook listener waits for its secret, else `none` (no dot). A
 * destination failing turns it amber once the destinations ship (S2 to S4).
 */
export type ConfigurationStatus = "error" | "attention" | "none";

export function configurationStatus(
  paths: readonly CtemSignalPath[],
  intake: readonly Pick<ExposureIntakeIntegration, "status" | "enabled">[] = [],
): ConfigurationStatus {
  if (paths.some((p) => pathStatus(p) === "error")) return "error";
  if (intake.some((i) => i.enabled && i.status === "error")) return "error";
  const connected = connectedProviders(paths);
  if (paths.some((p) => (p.sources ?? []).some((s) => sourceState(s, connected) === "waiting"))) return "attention";
  return "none";
}

/** The state of an integration on the Sources tab: what its switch and its own status say. */
export type IntakeRowState = "on" | "off" | "error" | "not_connected";

export function intakeRowState(row: Pick<ExposureIntakeIntegration, "status" | "enabled">): IntakeRowState {
  if (!row.enabled) return "off";
  if (row.status === "error") return "error";
  if (row.status && row.status !== "connected") return "not_connected";
  return "on";
}

/** The modules a finding can be pushed to (#4639), in the order of the Destinations tab. */
export const DESTINATION_MODULES = ["opencrq", "opencti", "openaev"] as const;
export type DestinationModule = (typeof DESTINATION_MODULES)[number];

/** The badge of each destination state, read live (#4787). @i18n-keys */
export const DESTINATION_STATE_LABEL = {
  not_connected: "Not connected",
  unreachable: "Unreachable",
  not_supported: "Not supported",
  off: "Off",
  on: "On",
  paused: "Paused",
} as const;

/**
 * The tone of each destination state on a chip (#5284, Sam 13 Dec 2026: "on" or "off" should be
 * colour, green or grey): On green, Off and Not supported grey, Paused yellow, a broken link red.
 */
export const DESTINATION_STATE_TONE: Record<keyof typeof DESTINATION_STATE_LABEL, HotTone> = {
  not_connected: "neutral",
  unreachable: "red",
  not_supported: "neutral",
  off: "neutral",
  on: "green",
  paused: "yellow",
};

/** What each destination receives (#4639 S2 to S4). @i18n-keys */
export const DESTINATION_PURPOSE = {
  opencrq: "Findings and assets for the risk quantification of each scenario.",
  opencti: "Vulnerabilities and observables on the assets of your inventory.",
  openaev: "Findings to validate, as simulation targets on the affected assets.",
} as const satisfies Record<DestinationModule, string>;
