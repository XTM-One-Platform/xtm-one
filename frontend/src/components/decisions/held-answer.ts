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
 * An answer the platform recorded and holds (#6580): the case changed after the card was filed, so the answer is
 * not applied. The server names why (`answer_warning`, `payload.answer.not_applied`); the toast and the card say it.
 */
import type { DecisionAnswered } from "@/components/decisions/DecisionCard";
import type { useFormatter } from "@/i18n";

type Translate = ReturnType<typeof useFormatter>["t_i18n"];

/** Why an answer is held: signals joined the case, its version moved, or its words ask for another scope. */
export type HeldAnswerReason = "stale_evidence" | "stale_target" | "rescope_requested";

/** The held answer of a decision, as the inbox and the answer link serve it (`decision_retarget.held_answer`). */
export interface HeldAnswer {
  reason: HeldAnswerReason;
  label: string | null;
  answered_by: string | null;
  answered_at: string;
  /** How many signals joined the case after the card was filed. */
  joined: number;
  /** No agent may run on this platform now, so nothing settles the answer but the person (#7417). */
  ai_off?: boolean;
}

/** What the answer routes say about an answer they hold. */
export interface AnswerOutcome {
  answer_warning?: string;
  answer_warning_count?: number;
  /** The owner agent, by name, when the answer waits for it (`unappliedAnswerToast`). */
  answer_warning_agent?: string;
  /** The answer is held and no agent may run to settle it (#7417). */
  answer_warning_ai_off?: boolean;
}

/** Whether a warning code names a held answer: the decision still waits, with the answer on it. Pure. */
export function isHeldAnswer(warning: string | null | undefined): warning is HeldAnswerReason {
  return warning === "stale_evidence" || warning === "stale_target" || warning === "rescope_requested";
}

/**
 * Whether a work item holds an answer that needs nothing more from the person: every line around its card says so
 * instead of asking for an answer. A close that asks for another scope still waits for them. Pure.
 */
export function holdsAnswer(item: { payload?: unknown } | null | undefined): boolean {
  const reason = (item?.payload as { answer?: { not_applied?: unknown } | null } | null | undefined)?.answer?.not_applied;
  return reason === "stale_evidence" || reason === "stale_target";
}

/** Why the answer is held and what comes next: the re-check, or the person while no agent may run (*aiOff*). Pure. */
function heldAnswerText(t_i18n: Translate, reason: HeldAnswerReason, joined = 0, aiOff = false): string {
  if (reason === "stale_evidence") {
    if (aiOff) {
      return t_i18n(
        "{count, plural, one {# new signal} other {# new signals}} joined the case after this card was filed, so this answer is not applied. No agent can check the case again while AI is not available on this platform. To finish it yourself, open the case and choose Dismiss as not relevant or another action.",
        { count: Math.max(joined, 1) },
      );
    }
    return t_i18n(
      "{count, plural, one {# new signal} other {# new signals}} joined the case after this card was filed, so this answer is not applied. The case is being checked again.",
      { count: Math.max(joined, 1) },
    );
  }
  if (reason === "stale_target") {
    if (aiOff) {
      return t_i18n(
        "The version to install changed after this card was filed, so this answer is not applied. No agent can check the case again while AI is not available on this platform. To finish it yourself, open the case and choose Dismiss as not relevant or another action.",
      );
    }
    return t_i18n("The version to install changed after this card was filed, so this answer is not applied.");
  }
  return t_i18n("The case is not closed: your words ask for another scope. Pick the new scope, or send the same answer again to confirm it.");
}

/** The toast of a held answer, never the success one; null when the answer is not held. Pure. */
export function heldAnswerToast(
  t_i18n: Translate,
  outcome: AnswerOutcome | null | undefined,
): { title: string; description: string; variant: "warning" } | null {
  const warning = outcome?.answer_warning;
  if (!isHeldAnswer(warning)) return null;
  return {
    title: t_i18n("Answer recorded, not applied yet"),
    description: heldAnswerText(t_i18n, warning, outcome?.answer_warning_count, outcome?.answer_warning_ai_off),
    variant: "warning",
  };
}

/**
 * The toast of an answer refused because more was added to the decision after the person read it (#7131,
 * `WorkItemCardChangedError`): the card is read again, so they look at it before a second click. Null for
 * any other failure. Pure.
 */
export function changedDecisionToast(
  t_i18n: Translate,
  error: unknown,
): { title: string; description: string; variant: "warning" } | null {
  if (!(error instanceof Error) || !error.message.includes("decision changed since you read it")) return null;
  return {
    title: t_i18n("This decision changed"),
    description: t_i18n("More was added to it since you opened it, so your answer was not sent. Read the card again, then answer."),
    variant: "warning",
  };
}

/** Whether the server refused an accept because the end date it carries has passed (gate_answer.ACCEPT_DATE_PASSED, #7270). Pure. */
export function endDatePassed(message: string | null | undefined): boolean {
  return /the end date on this decision, [\d-]+, has passed/i.test(message ?? "");
}

/**
 * That refusal on a card with no date field (the inbox, the fleet, an answer link): sending again never works, so it
 * sends the person to the link beside the card, "Open the source", which asks the new date. Null for any other failure. Pure.
 */
export function endDatePassedRefusal(t_i18n: Translate, error: unknown): string | null {
  if (!(error instanceof Error) || !endDatePassed(error.message)) return null;
  return t_i18n("The end date on this decision has passed, so nothing was accepted. Open the source and pick a new end date.");
}

/** A held answer as the shared card shows it, in place of the options; null when none. Pure. */
export function heldAnswered(t_i18n: Translate, held: HeldAnswer | null | undefined): DecisionAnswered | null {
  // A close whose words ask for another scope waits for the person: its options stay on the card.
  if (!held || held.reason === "rescope_requested") return null;
  return {
    label: held.label ?? t_i18n("Your answer"),
    by: held.answered_by,
    at: held.answered_at,
    waiting: heldAnswerText(t_i18n, held.reason, held.joined, held.ai_off),
    held: true,
  };
}
