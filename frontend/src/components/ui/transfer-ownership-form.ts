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

/**
 * The words of an ownership transfer (`POST /agents/{id}/transfer`,
 * `POST /fleets/{id}/transfer`, and the evaluation, dataset and training job
 * transfers of the Evaluation module): why one was refused, and what the toast
 * says once it went through. Pure, so a unit test reads it without a DOM.
 */

/** What is being given away. */
export type TransferEntity = "agent" | "fleet" | "evaluation" | "dataset" | "training_job";

type Translate = (text: string, values?: Record<string, string | number>) => string;

/** Catalog keys. @i18n-keys */
const REFUSED = {
  agent: "You are not allowed to transfer this agent.",
  fleet: "You are not allowed to transfer this fleet.",
  evaluation: "You are not allowed to transfer this evaluation.",
  dataset: "You are not allowed to transfer this dataset.",
  training_job: "You are not allowed to transfer this training job.",
} as const;

/** Catalog keys. @i18n-keys */
const NOT_TRANSFERRED = {
  agent: "The agent was not transferred.",
  fleet: "The fleet was not transferred.",
  evaluation: "The evaluation was not transferred.",
  dataset: "The dataset was not transferred.",
  training_job: "The training job was not transferred.",
} as const;

/** A refused transfer, as the dialog's `RefusalAlert` shows it. */
export interface TransferRefusal {
  message: string;
  detail: string | null;
  /** The detail is the reason itself: shown unfolded. */
  detailOpen?: boolean;
}

/** One sentence per refusal status, the server's words kept as the detail. */
export function describeTransferRefusal(
  error: unknown,
  entity: TransferEntity,
  t: Translate,
): TransferRefusal {
  const raw = error instanceof Error ? error.message : "";
  const status = (error as { status?: number } | null)?.status;
  if (status === 403) return { message: t(REFUSED[entity]), detail: raw || null };
  if (status === 404) return { message: t("That person was not found."), detail: raw || null };
  if (status === 400) return { message: t("That person's account is deactivated."), detail: raw || null };
  // A validation refusal: the server says why that person cannot take it over
  // (not an administrator, or blind to what it uses), so the reason shows unfolded.
  if (status === 422) return { message: t("That person cannot own it."), detail: raw || null, detailOpen: !!raw };
  return { message: t(NOT_TRANSFERRED[entity]), detail: raw || null };
}

/** The toast after an agent transfer. */
export function agentTransferSummary(
  result: { transferred: boolean; owner_name: string | null; keep_access: boolean },
  agentName: string,
  t: Translate,
): { title: string; lines: string[]; variant: "success" | "info" } {
  const owner = result.owner_name ?? t("The new owner");
  if (!result.transferred) {
    return { title: t("Nothing changed"), lines: [t("{owner} already owns \"{name}\".", { owner, name: agentName })], variant: "info" };
  }
  const lines = [t("{owner} now owns \"{name}\". Its automations follow it.", { owner, name: agentName })];
  lines.push(result.keep_access ? t("You keep edit access.") : t("You no longer have access unless it is shared with you."));
  return { title: t("Agent transferred"), lines, variant: "success" };
}

/** The toast after an evaluation, dataset or training job transfer: who owns it now, and the former owner's access. */
export function ownerTransferSummary(
  result: { transferred: boolean; owner_name: string | null; keep_access: boolean },
  name: string,
  t: Translate,
): { title: string; lines: string[]; variant: "success" | "info" } {
  const owner = result.owner_name ?? t("The new owner");
  if (!result.transferred) {
    return { title: t("Nothing changed"), lines: [t("{owner} already owns \"{name}\".", { owner, name })], variant: "info" };
  }
  const lines = [t("{owner} now owns \"{name}\".", { owner, name })];
  lines.push(result.keep_access ? t("You keep edit access.") : t("It leaves your lists unless it is shared with you."));
  return { title: t("Ownership transferred"), lines, variant: "success" };
}

/** The toast after a fleet transfer: who owns it, which agents moved, which stayed, what to fix. */
export function fleetTransferSummary(
  result: {
    transferred: boolean;
    fleet: { name: string; owner_name?: string | null };
    agents_transferred: string[];
    agents_kept: string[];
    warnings: string[];
  },
  keepAccess: boolean,
  t: Translate,
): { title: string; lines: string[]; variant: "success" | "info" } {
  const owner = result.fleet.owner_name ?? t("The new owner");
  const name = result.fleet.name;
  if (!result.transferred) {
    return { title: t("Nothing changed"), lines: [t("{owner} already owns \"{name}\".", { owner, name })], variant: "info" };
  }
  const lines = [
    t("{owner} now owns \"{name}\".", { owner, name }),
    t("{count, plural, =0 {No agent moved with it.} one {# agent moved with it.} other {# agents moved with it.}}", {
      count: result.agents_transferred.length,
    }),
  ];
  if (result.agents_kept.length > 0) {
    lines.push(t("These members stay with their owner: {names}.", { names: result.agents_kept.join(", ") }));
  }
  lines.push(keepAccess ? t("You keep edit access.") : t("You no longer have access unless it is shared with you."));
  lines.push(...result.warnings);
  const attention = result.agents_kept.length > 0 || result.warnings.length > 0;
  return { title: t("Fleet transferred"), lines, variant: attention ? "info" : "success" };
}
