// SPDX-License-Identifier: Apache-2.0

/**
 * What an administrator is asked for when the CTEM scores lack organization
 * context (#6843): per field, what is empty, what it changes and the page that
 * fills it. The server decides which fields are worth asking for
 * (`context_scoring.with_context_scores`: `context.gaps`, and
 * `context_gaps` per stage); this file only words them and links them. The
 * page of a field is `profileFieldHref`'s, the one registry of where a field is
 * edited. An empty software list opens the inventory sources while none feeds it.
 */
import { profileFieldHref } from "@/lib/organization-profile-tabs";
import type { CtemContextState } from "@/types";

import { INVENTORY_PATH } from "./inventory";

/** Where the sources that fill the inventory are connected. */
export const INVENTORY_SOURCES_PATH = `${INVENTORY_PATH}/configuration`;

/** What is empty. @i18n-keys */
const GAP_TITLE = {
  software: "Your inventory has no software yet",
  primary_assets: "No primary asset is declared yet",
  sector: "Your sector is not set",
  regions: "Your regions of operation are not set",
  pir_ids: "No priority intelligence requirement is followed",
} as const;

export type ContextGapField = keyof typeof GAP_TITLE;

/** What it changes. @i18n-keys */
const GAP_EFFECT = {
  software: "Known-exploited vulnerabilities are not matched to what you run, and the scores in your context are lower.",
  primary_assets: "The scores cannot reflect what matters most to your business.",
  sector: "Scoping and Discovery are scored without your industry.",
  regions: "Scoping and Discovery are scored without the countries where you operate.",
  pir_ids: "Discovery and Prioritization are scored without the threats you want to follow.",
} as const satisfies Record<ContextGapField, string>;

/** What its link does. @i18n-keys */
const GAP_ACTION = {
  software: "Add software",
  primary_assets: "Add primary assets",
  sector: "Set your sector",
  regions: "Set your regions",
  pir_ids: "Choose requirements",
} as const satisfies Record<ContextGapField, string>;

/** The link of an empty software list while no source feeds the inventory. @i18n-keys */
const CONNECT_SOURCE = { software: "Connect an inventory source" } as const;

export interface ContextGap {
  field: ContextGapField;
  /** English keys, translated by the caller. */
  title: string;
  effect: string;
  action: string;
  href: string;
}

/** The gaps of *fields*, in their order; a field this build does not know is left out. */
export function contextGaps(fields: readonly string[] | undefined, context: CtemContextState | null | undefined): ContextGap[] {
  return (fields ?? [])
    .filter((field): field is ContextGapField => Object.prototype.hasOwnProperty.call(GAP_TITLE, field))
    .map((field) => {
      const connect = field === "software" && !context?.inventory_fed;
      return {
        field,
        title: GAP_TITLE[field],
        effect: GAP_EFFECT[field],
        action: connect ? CONNECT_SOURCE.software : GAP_ACTION[field],
        href: connect ? INVENTORY_SOURCES_PATH : profileFieldHref(field),
      };
    });
}
