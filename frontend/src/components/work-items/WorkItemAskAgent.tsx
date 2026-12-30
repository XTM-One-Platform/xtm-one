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
 * Ask the agent (#9437 slice 4, every item since #9879, one rule since #774):
 * an action whose wording the person read on its button is SENT, never left
 * in a composer.
 *
 * - Re-check, It's solved and Do it go to the item's own agent (its owner,
 *   else its creator; an agent built for assignments only included) through
 *   `POST /work-items/{id}/ask`: a note lands on the item, the agent takes it
 *   now, a toast says so and the dialog closes. No chat opens.
 * - Explain opens a chat with that agent, the message sent on arrival, so the
 *   person lands on the answer streaming.
 *
 * Shown on every item that is not done or cancelled.
 */
import { useId, useState } from "react";
import { useNavigate } from "react-router-dom";
import { CheckCheck, CircleHelp, RefreshCw, Send, Wand2 } from "lucide-react";

import { changedDecisionToast, heldAnswerToast, holdsAnswer } from "@/components/decisions/held-answer";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useToast } from "@/components/ui/toast";
import { Tip } from "@/components/ui/tooltip";
import { useAskWorkItem } from "@/hooks/api/useWorkItemApi";
import { useAiActionDisabled, useAiDisabledReason } from "@/hooks/useAiDisabled";
import { useFormatter } from "@/i18n";
import { primeChatDraft } from "@/lib/chat-launch";
import { formatTimeAgo } from "@/lib/relative-time";
import { waitsForAnswer } from "@/lib/work-item-context";
import type { WorkItem, WorkItemAgentRef } from "@/types";

/** The agent a chat about the item opens with: its owner, else its creator, when the reader may open it. */
function askableAgent(item: WorkItem): WorkItemAgentRef | null {
  const candidates = [item.context?.owner_agent, item.context?.created_by_agent];
  return candidates.find((agent): agent is WorkItemAgentRef => !!agent?.accessible && !!agent.id) ?? null;
}

/** The agent a sent action reaches (the server's pick): the owner, else the creator, seen or not. */
export function sendTarget(item: WorkItem): WorkItemAgentRef | null {
  return item.context?.owner_agent ?? item.context?.created_by_agent ?? null;
}

/** Whether Ask the agent is offered: every item but a finished one. */
export function offersAskTheAgent(item: Pick<WorkItem, "status">): boolean {
  return item.status !== "done" && item.status !== "cancelled";
}

/** How long a send stays pending when nothing moved on the item (the server's window). */
const ASK_PENDING_MS = 10 * 60 * 1000;

/** Whether an earlier send still waits for its agent: sent under ten minutes ago and nothing moved since. */
export function askPending(item: Pick<WorkItem, "payload" | "last_activity_at">, now: number = Date.now()): boolean {
  const sent = (item.payload?._ask ?? null) as { at?: string } | null;
  const at = sent?.at ? Date.parse(sent.at) : NaN;
  if (Number.isNaN(at) || now - at > ASK_PENDING_MS) return false;
  const last = item.last_activity_at ? Date.parse(item.last_activity_at) : NaN;
  return Number.isNaN(last) || last <= at + 1000;
}

type AskAgentAction = "explain" | "recheck" | "solved" | "do";
export type SentAskAction = Exclude<AskAgentAction, "explain">;

type Translate = (text: string, values?: Record<string, string | number>) => string;

/**
 * The Explain message the chat sends on arrival, as the person: the item by
 * its title only (#4884, never an internal id where a person reads). The id
 * travels beside it (`primeChatDraft` `workItemId`, `referenced_work_item_ids`).
 */
export function explainPrompt(t_i18n: Translate, item: Pick<WorkItem, "title" | "needs_human" | "status">): string {
  const ref = { title: item.title };
  return waitsForAnswer(item)
    ? t_i18n(
        "Explain in plain words what you need from me on the work item \"{title}\": the decision, the options and what each one changes. Read the item first.",
        ref,
      )
    : t_i18n(
        "Explain in plain words where the work item \"{title}\" stands: what is done, what it waits for and what happens next. Read the item first.",
        ref,
      );
}

/**
 * Why an ask was refused, from the route's detail: "decide" for an item that
 * waits for a decision with options (#4111: the person picks on its card),
 * "already" for a send still pending, "tools" for an agent denied the item's
 * tools and "read_only" for a personal agent on a company-managed item, which
 * only a company-managed agent can take over (#6475), else "other".
 */
export function askRefusal(message: string): "decide" | "already" | "tools" | "read_only" | "other" {
  if (message.includes("is denied the tools")) return "tools";
  if (message.includes("may only read this company-managed item")) return "read_only";
  if (message.includes("pick an option") || message.includes("pick one on its card")) return "decide";
  return message.includes("already sent") ? "already" : "other";
}

/**
 * Whether *item* waits for a decision with options (#4111): the backend's
 * `decision_options` test. It's solved is refused there and Do it answers the
 * recommended option, so the row says so before any click.
 */
export function waitsForDecision(item: Pick<WorkItem, "needs_human" | "ask">): boolean {
  return !!item.needs_human && (item.ask?.options ?? []).some((o) => !!o?.key);
}

/** The option Do it answers on a decision, else null (no recommendation: Do it is refused). */
export function recommendedOption(item: Pick<WorkItem, "needs_human" | "ask">): { key: string; label: string } | null {
  if (!waitsForDecision(item)) return null;
  const key = item.ask?.recommendation;
  const option = key ? item.ask?.options?.find((o) => o.key === key) : undefined;
  return option ? { key: option.key, label: option.label || option.key } : null;
}

type AskToast = { title: string; description: string; variant: "success" | "warning" };

/** Why an answer waits, by `answer_warning` code, read by `t_i18n(UNAPPLIED_ANSWER_REASONS[code])`. @i18n-keys */
const UNAPPLIED_ANSWER_REASONS = {
  owner_disabled: "{agent} is disabled. Your answer is applied once it is enabled or the work item goes to another agent.",
  owner_deactivated:
    "The account that owns {agent} is deactivated. Your answer is applied once it is reactivated or the work item goes to another agent.",
  owner_tools_denied:
    "{agent} is not allowed to use the work item tools. Your answer is applied once it is or the work item goes to another agent.",
  owner_read_only:
    "{agent} may only read this work item. Your answer is applied once the work item goes to a company-managed agent.",
  // The choice is on the case already; only the agent's next steps wait (#7346).
  ai_off: "Once AI is available on this platform, {agent} goes on with your answer.",
} as const;

/**
 * The toast of a send that left. Do it on a decision answers its recommended
 * option (#4111): named in the title, and never "applies it" when the owner
 * agent cannot run (#3127, #5996, #6475: `UNAPPLIED_ANSWER_REASONS`, by
 * name, the decision card's own warning). `unappliedAnswerToast` is that
 * warning, or null when the platform applies the answer; an answer the
 * platform holds since the case changed (#6580) says why instead.
 */
export function unappliedAnswerToast(
  t_i18n: Translate,
  item: { answer_warning?: string; answer_warning_agent?: string; answer_warning_count?: number } | null | undefined,
): AskToast | null {
  const held = heldAnswerToast(t_i18n, item);
  if (held) return held;
  // Only an owner that cannot run leaves an answer waiting (#5996): any other answer is applied by the platform.
  const warning = item?.answer_warning;
  if (!warning || !(warning in UNAPPLIED_ANSWER_REASONS)) return null;
  const agent = item?.answer_warning_agent || t_i18n("the owner agent");
  return {
    title: warning === "ai_off" ? t_i18n("Answer recorded") : t_i18n("Answer recorded, not applied yet"),
    description: t_i18n(UNAPPLIED_ANSWER_REASONS[warning as keyof typeof UNAPPLIED_ANSWER_REASONS], { agent }),
    variant: warning === "ai_off" ? "success" : "warning",
  };
}

export function sentToast(
  t_i18n: Translate,
  sent: { via: string; agent: { name: string }; item?: Parameters<typeof unappliedAnswerToast>[1] },
  option: string | null,
): AskToast {
  if (sent.via !== "answer") {
    return {
      title: t_i18n("Sent to {agent}", { agent: sent.agent.name }),
      description: t_i18n("It takes the work item now and records the outcome on it."),
      variant: "success",
    };
  }
  const waiting = unappliedAnswerToast(t_i18n, sent.item);
  if (waiting) return waiting;
  return {
    title: option ? t_i18n("Answered: {option}", { option }) : t_i18n("Answered with the recommended option"),
    description: t_i18n("{agent} now applies it and records the outcome on the work item.", { agent: sent.agent.name }),
    variant: "success",
  };
}

/**
 * The item's actions as one rule (#774). `explain` opens the agent's chat
 * with the message sent; `send` posts the action to the item's agent and
 * toasts. *onDone* runs once the action left (the dialog closes).
 * The ask route and the chat are AI gated: with AI off both are refused, so
 * `aiOff` disables every control that starts one and `aiReason` says why.
 */
export function useAskTheAgent(onDone?: () => void) {
  const { t_i18n } = useFormatter();
  const navigate = useNavigate();
  const { toast } = useToast();
  const ask = useAskWorkItem();
  const aiOff = useAiActionDisabled();
  const aiReason = useAiDisabledReason();

  const explain = (item: WorkItem): boolean => {
    if (aiOff) return false;
    const agent = askableAgent(item);
    if (!agent?.id) return false;
    primeChatDraft(explainPrompt(t_i18n, item), { agentId: agent.id, autoSend: true, workItemId: item.id });
    onDone?.();
    navigate("/chat");
    return true;
  };

  const send = async (item: WorkItem, action: SentAskAction, text?: string): Promise<boolean> => {
    if (aiOff) return false;
    try {
      const sent = await ask.mutateAsync({
        id: item.id,
        action,
        text: text?.trim() || undefined,
        ask_revision: item.ask?.revision,
      });
      toast(sentToast(t_i18n, sent, recommendedOption(item)?.label ?? null));
      onDone?.();
      return true;
    } catch (e) {
      // The backend detail is untranslated: log it, show a translated hint.
      console.error("work item ask failed", e);
      const changed = changedDecisionToast(t_i18n, e);
      if (changed) {
        toast(changed);
        return false;
      }
      const refusal = askRefusal(e instanceof Error ? e.message : "");
      const already = refusal === "already";
      const decide = refusal === "decide";
      toast({
        title: decide ? t_i18n("Pick an option on the card") : already ? t_i18n("Already sent") : t_i18n("Not sent"),
        description: decide
          ? t_i18n("This work item waits for your decision: choose one of its options on the decision card.")
          : already
            ? t_i18n("The agent has not picked up the last request yet. Wait for its note on the work item.")
            : refusal === "tools"
              ? t_i18n("Its agent is not allowed to change this work item. Allow the work item tools for it, or hand the item to another agent.")
              : refusal === "read_only"
                ? t_i18n("Its agent may only read this work item. Hand the item to a company-managed agent.")
                : t_i18n("Reload the work item and try again. A disabled agent must be enabled first."),
        // Steering to the card or to waiting is no failure (UX #4114 A1).
        variant: decide || already ? "warning" : "error",
      });
      return false;
    }
  };

  return { explain, send, isPending: ask.isPending, aiOff, aiReason };
}

export function WorkItemAskAgent({
  item,
  bordered = true,
  onDone,
}: {
  item: WorkItem;
  bordered?: boolean;
  /** Runs once an action left: the detail dialog closes. */
  onDone?: () => void;
}) {
  const { t_i18n, intl } = useFormatter();
  const { explain, send, isPending, aiOff, aiReason } = useAskTheAgent(onDone);
  const [solving, setSolving] = useState(false);
  const [changed, setChanged] = useState("");
  const chatAgent = askableAgent(item);
  const target = sendTarget(item);
  const agentName = target?.name || t_i18n("its agent");
  const pending = askPending(item);
  const labelId = useId();
  const changedId = useId();
  const disabled = pending || isPending || aiOff;
  // A decision with options (#4111): It's solved is always refused there and
  // Do it answers the recommended option, refused without one. A control the
  // server always refuses is disabled with a tip that says why.
  const deciding = waitsForDecision(item);
  const recommended = recommendedOption(item);
  // An answer the platform holds (#6580): Do it would only send the recommended option on top of it.
  const held = deciding && holdsAnswer(item);
  const pickOnCard = held
    ? t_i18n("Your answer is already recorded. To send another one, use Change the answer on the card.")
    : t_i18n("This work item waits for your decision: choose one of its options on the decision card.");
  const refusedHere: Partial<Record<SentAskAction, boolean>> = deciding ? { solved: true, do: held || !recommended } : {};

  const sent: { key: SentAskAction; icon: typeof RefreshCw; label: string; tip: string }[] = [
    {
      key: "recheck",
      icon: RefreshCw,
      label: t_i18n("Re-check"),
      tip: t_i18n("The agent checks live whether the wait is over, and closes the item if it is."),
    },
    {
      key: "solved",
      icon: CheckCheck,
      label: t_i18n("It's solved"),
      tip: t_i18n("You tell the agent the problem is gone: it verifies, then closes the item or says what is missing."),
    },
    {
      key: "do",
      icon: Wand2,
      label: t_i18n("Do it"),
      tip: recommended
        ? t_i18n("Answers the decision with the recommended option ({option}); the agent then applies it.", {
            option: recommended.label,
          })
        : t_i18n("The agent acts on the item now and records what it did."),
    },
  ];

  return (
    <div className={bordered ? "space-y-1.5 border-t border-accent/20 pt-3" : "space-y-1.5"} data-testid="work-item-ask-agent">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span id={labelId} className="content-compact font-medium text-default-primary">
          {t_i18n("Ask the agent")}
        </span>
        {item.last_activity_at && (
          <span className="content-compact ml-auto text-default-secondary" data-testid="work-item-ask-freshness">
            {t_i18n("Last activity {time}", { time: formatTimeAgo(intl, item.last_activity_at) })}
          </span>
        )}
      </div>
      {target ? (
        <>
          <div role="group" aria-labelledby={labelId} className="flex flex-wrap gap-2">
            {chatAgent && (
              <Tip
                content={aiReason ?? t_i18n("Opens a chat with {agent} and asks where the item stands.", { agent: chatAgent.name ?? "" })}
                wrap={aiOff}
              >
                <Button
                  size="sm"
                  variant="outline"
                  className="gap-1"
                  disabled={aiOff}
                  onClick={() => explain(item)}
                  data-testid="work-item-ask-agent-explain"
                >
                  <CircleHelp className="h-3.5 w-3.5" aria-hidden /> {t_i18n("Explain")}
                </Button>
              </Tip>
            )}
            {sent.map(({ key, icon: Icon, label, tip }) => (
              <Tip
                key={key}
                content={aiReason ?? (refusedHere[key] ? pickOnCard : tip)}
                wrap={aiOff || !!refusedHere[key]}
              >
                <Button
                  size="sm"
                  variant="outline"
                  className="gap-1"
                  disabled={disabled || !!refusedHere[key]}
                  aria-expanded={key === "solved" ? solving : undefined}
                  onClick={() => (key === "solved" ? setSolving((open) => !open) : void send(item, key))}
                  data-testid={`work-item-ask-agent-${key}`}
                >
                  <Icon className="h-3.5 w-3.5" aria-hidden /> {label}
                </Button>
              </Tip>
            ))}
          </div>
          {solving && !disabled && !refusedHere.solved && (
            <div className="space-y-1.5" data-testid="work-item-ask-solved-form">
              <Label htmlFor={changedId} className="text-default-secondary">
                {t_i18n("What changed (optional)")}
              </Label>
              <div className="flex items-start gap-2">
                <div className="min-w-0 flex-1">
                  <Input
                    id={changedId}
                    aria-label={t_i18n("What changed (optional)")}
                    value={changed}
                    maxLength={500}
                    onChange={(e) => setChanged(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") void send(item, "solved", changed);
                    }}
                  />
                </div>
                <Button
                  className="gap-1"
                  disabled={aiOff}
                  onClick={() => void send(item, "solved", changed)}
                  data-testid="work-item-ask-solved-send"
                >
                  <Send className="h-3.5 w-3.5" aria-hidden /> {t_i18n("Send")}
                </Button>
              </div>
            </div>
          )}
          {/* With AI off every action above is disabled: the line says why and points at none. A read-only card has said it (#7346). */}
          {!(aiReason && item.answer_blocked) && (
          <p className="content-compact text-default-secondary" data-testid="work-item-ask-effect">
            {pending
              ? t_i18n("Already sent, waiting for {agent}.", { agent: agentName })
              : aiReason
                ? aiReason
              : held
                ? t_i18n("Your answer is recorded, not applied yet: nothing more to send. Re-check is sent to {agent}.", { agent: agentName })
                : deciding
                ? recommended
                  ? t_i18n(
                      "This work item waits for your decision: pick an option on the card, or Do it to take the recommended one. Re-check is sent to {agent}.",
                      { agent: agentName },
                    )
                  : t_i18n("This work item waits for your decision: pick an option on the card. Re-check is sent to {agent}.", {
                      agent: agentName,
                    })
                : t_i18n("Re-check, It's solved and Do it are sent to {agent}, which records the outcome on the item.", {
                  agent: agentName,
                })}
          </p>
          )}
          {!chatAgent && (
            <p className="content-compact text-default-secondary">
              {t_i18n("You cannot open the agent behind this work item, so Explain is not offered.")}
            </p>
          )}
        </>
      ) : (
        <p className="content-compact text-default-secondary">
          {t_i18n("No agent owns or created this work item, so there is no agent to ask.")}
        </p>
      )}
    </div>
  );
}
