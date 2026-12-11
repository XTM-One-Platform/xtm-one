// SPDX-License-Identifier: Apache-2.0

/**
 * The case page's "Chat" button (#4629): shown when a fleet owns the case,
 * enabled when the reader can chat with that fleet's orchestrator, else
 * disabled with the reason. Pure, so the rule is tested apart from the page.
 */
import type { CtemCaseChatReason, CtemCaseChatTarget } from "@/hooks/api/useCtemCasesApi";

/** The reason a disabled Chat button shows, by backend reason (i18n keys). */
export const CASE_CHAT_REASON: Record<CtemCaseChatReason, string> = {
  no_owner: "No fleet runs this case",
  no_orchestrator: "The fleet running this case has no orchestrator to chat with",
  agent_unavailable: "You cannot chat with the agent running this case",
  chat_disabled: "The agent running this case is built for automations, not chat",
};

type Translate = (text: string, values?: Record<string, string>) => string;

/**
 * The first message the case chat sends for the reader on arrival (#4773),
 * shown on the button's tooltip before the click, as Explain on a work item.
 * It names the case by its title alone: the person reads it, and the
 * conversation is bound to the case, whose id the [CTEM case] turn block
 * gives the agent (Design standards s.5, no internal id where a person reads).
 */
export function caseChatPrompt(t_i18n: Translate, kase: { title: string }): string {
  return t_i18n(
    "Explain in plain words where the case \"{title}\" stands: what is done, what it waits for and what I can do now. Read the case first.",
    { title: kase.title },
  );
}

/** The reason a disabled Chat button shows when AI is off on the platform. */
export const CASE_CHAT_AI_OFF = "AI is turned off on this platform";

export interface CaseChatButtonState {
  /** Draw the button at all: a fleet owns the case. */
  show: boolean;
  enabled: boolean;
  /** The i18n key of the tooltip: who the chat opens with, or why it cannot. */
  reason: string | null;
}

/**
 * The button for a case: hidden when no fleet owns it (the person-owned case
 * has nobody to chat with), disabled with its reason when the reader cannot
 * chat with the orchestrator or AI is off, enabled otherwise.
 */
export function caseChatButton(
  owner: { active?: boolean; fleet_id?: string | null } | null | undefined,
  target: CtemCaseChatTarget | undefined,
  aiEnabled: boolean,
): CaseChatButtonState {
  if (!owner?.active || !owner.fleet_id) return { show: false, enabled: false, reason: null };
  if (!aiEnabled) return { show: true, enabled: false, reason: CASE_CHAT_AI_OFF };
  if (!target) return { show: true, enabled: false, reason: null };
  if (!target.available) {
    if (target.reason === "no_owner") return { show: false, enabled: false, reason: null };
    return { show: true, enabled: false, reason: CASE_CHAT_REASON[target.reason ?? "agent_unavailable"] };
  }
  return { show: true, enabled: true, reason: null };
}
