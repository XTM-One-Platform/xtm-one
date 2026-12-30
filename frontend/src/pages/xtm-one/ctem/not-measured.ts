// SPDX-License-Identifier: Apache-2.0

/**
 * A stage that rests on OpenAEV simulations and has no result to score yet
 * (#7354): "Not measured", never a 0. The server names the reason
 * (`stage.not_measured`, `scoring.SIMULATION_GAP`); this module says it in
 * words, with the one action that ends it. A stage like this still shows the
 * facts it has: it is never drawn as a sample.
 */
import type { CtemNotMeasured, CtemPosture, CtemStage } from "@/types";
import { ctemDeepLink } from "@/lib/constants";
import { safeExternalUrl } from "@/lib/utils";

interface NotMeasuredCopy {
  /** The state, in place of the score. */
  label: string;
  /** Why there is no score, one sentence. */
  reason: string;
  /** The link that opens the simulations of OpenAEV. */
  action: string;
}

/** @i18n-keys */
const COPY = {
  no_simulation: {
    label: "Not measured",
    reason: "No simulation has finished yet. Run a first one in OpenAEV to score this stage.",
    action: "Run a first simulation",
  },
  no_result: {
    label: "Not measured",
    reason: "Simulations have finished, but none has a prevention or detection result yet. The score appears with the first result.",
    action: "Open the simulations",
  },
  no_recent_result: {
    label: "No result in this period",
    reason: "No simulation has finished in the last 90 days. Run one in OpenAEV to score this stage again.",
    action: "Run a simulation",
  },
  unread: {
    label: "Not measured",
    reason: "OpenAEV did not answer when its simulations were read. They are read again at the next refresh.",
    action: "Open the simulations",
  },
} as const;
const COPY_BY_REASON: Readonly<Record<CtemNotMeasured, NotMeasuredCopy>> = COPY;

/** The words of a reason; one this version does not know reads as not measured, with no result yet. */
export function notMeasuredCopy(reason: string): NotMeasuredCopy {
  return (COPY_BY_REASON as Readonly<Record<string, NotMeasuredCopy | undefined>>)[reason] ?? COPY.no_result;
}

/** The stage has something real to show: collected data, or a stage that only lacks a simulation result. */
export function stageHasData(stage: Pick<CtemStage, "covered" | "not_measured"> | null | undefined): boolean {
  return Boolean(stage && (stage.covered || stage.not_measured));
}

/** The simulations list of the connected OpenAEV; undefined without an address. */
export function simulationsHref(posture: Pick<CtemPosture, "products"> | null | undefined, vertical: string): string | undefined {
  return safeExternalUrl(ctemDeepLink(posture?.products?.openaev?.url, vertical, "validation", "openaev")?.url);
}
