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
 * The decision a work item waits for, at the top of its detail (#9437,
 * slice 3b): the question, one button per option (the recommended one
 * filled and marked), what each option does, the deadline, and a free-text
 * answer. Answering records the answer on the item, clears "waiting for
 * you" and hands the item back to its owner agent (`POST /answer`).
 *
 * The card is written for a person (#776): the headline is the ask's
 * question, never the agent's `blocked_reason`; the ask's `context` lines
 * follow it; the deadline is shown in the reader's time zone. The
 * `blocked_reason` (ids, keys, timestamps an agent wrote for itself) is kept
 * under a collapsed "Technical details". A legacy item (no structured `ask`)
 * is headed by its title and takes a free-text answer only.
 *
 * #834: the ask's sources (`ask.links`: the Jira ticket, the pull request,
 * the document) are buttons under the question; the context is Markdown
 * (links clickable, one paragraph per line); the recommended option comes
 * first. An item whose ask is missing or incomplete shows the server's
 * `card_fallback` (the first lines of its brief and the links found in it)
 * and says the card is incomplete, never the bare title alone.
 *
 * Ask the agent (slice 4, `WorkItemAskAgent`) closes the card; the detail
 * dialog shows it on every other unfinished item too (#9879). A sent answer
 * or ask closes the dialog (*onAnswered*, #774).
 *
 * #842 S3: the layout is the shared `DecisionCard` (one component for every
 * human gate); this file maps a work item to its view and sends the answer.
 *
 * #2150: an option the agent marked `confirm` (a terminal one: cancel, close)
 * opens the card's confirm panel before it is sent, so one misclick never
 * hands the item back to its agent with the wrong answer.
 *
 * #2370: an item about a CTEM case leads the card with "Open the case";
 * a card already shown inside that case (*inCase*) never carries it.
 *
 * #2500: an answer with a keep-waiting option of the current ask leaves the
 * item waiting on purpose; the card then says "Answered: <option> by <who>,
 * <when>" and what it still waits for, the options folded behind "Change the
 * answer", and the toast says the answer is recorded, not handed back.
 */
import { useState } from "react";

import { ChatMarkdown } from "@/components/chat/ChatMarkdown";
import { type AnswerBlocked, answerBlockedNote, answerBlockedRefusal } from "@/components/decisions/answer-blocked";
import {
  DecisionCard,
  type DecisionAnswer,
  type DecisionAnswered,
  type DecisionOption,
  type DecisionView,
} from "@/components/decisions/DecisionCard";
import { changedDecisionToast, endDatePassed, heldAnswered, isHeldAnswer } from "@/components/decisions/held-answer";
import { useToast } from "@/components/ui/toast";
import { useAiDisabledGroup } from "@/hooks/useAiDisabledGroup";
import { useOpenAcceptedRisk } from "@/hooks/useOpenAcceptedRisk";
import { formatEndDay } from "@/lib/accepted-risk-end-day";
import { WorkItemAskAgent, unappliedAnswerToast } from "@/components/work-items/WorkItemAskAgent";
import { WorkItemCaseLink, itemCases, linksWithoutCase, noCasePirLink } from "@/components/work-items/WorkItemCaseLink";
import { useAnswerWorkItem } from "@/hooks/api/useWorkItemApi";
import { useFormatter } from "@/i18n";
import {
  NO_END_DATE,
  acceptanceDayPassed,
  acceptanceEndOfDay,
  acceptanceMaxDay,
  acceptsRisk,
  isRemediationDecision,
  remediationCaseId,
  utcDayIn,
} from "@/pages/xtm-one/ctem/case-acceptance";
import type { WorkItem, WorkItemAskOption } from "@/types";

type Translate = ReturnType<typeof useFormatter>["t_i18n"];

/**
 * The ask's options as tiles: one marked `confirm` asks for a second click (#2150); one marked `needs_text` opens
 * a required text field, worded by the ask's `text_label` or from the option (#4794). Pure.
 */
export function askOptions(
  options: readonly WorkItemAskOption[],
  t_i18n: Translate,
  textLabel?: string | null,
  correlationKey?: string | null,
): DecisionOption[] {
  const remediation = isRemediationDecision(correlationKey);
  return options.map(({ confirm, needs_text: needsText, ...option }) => {
    // Accepting the risk on a remediation decision records it on the case (#5174): a reason and a review date.
    if (remediation && acceptsRisk(option.key, option.label)) return acceptRiskOption(option, t_i18n);
    const { accepted_until: until, ...shown } = option;
    // On another card of a case the click sends the option's own end date, unless it has passed: a new one is asked (#7270).
    const lapsed = (correlationKey ?? "").startsWith("ctem:") && acceptanceDayPassed(until);
    return {
      ...shown,
      ...(lapsed ? { needsDate: acceptDateField(until, t_i18n) } : {}),
      ...(confirm
        ? {
            confirm: t_i18n("The agent acts on this answer as soon as it is sent, and it cannot be changed afterwards."),
            warning: true,
          }
        : {}),
      ...(needsText
        ? { needsText: textLabel?.trim() || t_i18n("Type the value for “{option}” (required)", { option: option.label }) }
        : {}),
    };
  });
}

/**
 * The accept option of a CTEM remediation decision (#5174): it records the accepted risk on the case, so its panel
 * asks a reason and the end date. The date opens on the one the option carries, with no latest day, and is not asked
 * when the option says there is none (#7270).
 */
function acceptRiskOption(option: Omit<WorkItemAskOption, "confirm" | "needs_text">, t_i18n: Translate): DecisionOption {
  const { accepted_until: until, ...shown } = option;
  return {
    ...shown,
    needsText: t_i18n("Reason"),
    ...(until === NO_END_DATE
      ? { confirm: t_i18n("It never ends by itself: a person ends it.") }
      : { needsDate: acceptDateField(until, t_i18n) }),
  };
}

/** The end date field of an accept option: its own day, today + 90 when it carries none, empty when its day has passed. */
function acceptDateField(until: string | null | undefined, t_i18n: Translate): DecisionOption["needsDate"] {
  const passed = acceptanceDayPassed(until);
  const tomorrow = utcDayIn(1);
  return {
    label: t_i18n("Expires on"),
    helper: t_i18n("The case returns to New on that day."),
    // Said only until a new day is picked (#7270, UX r1 B2).
    ...(passed ? { emptyHelper: t_i18n("The end date on this decision has passed. Pick a new one.") } : {}),
    min: until && !passed && until < tomorrow ? until : tomorrow,
    initial: passed ? "" : until || acceptanceMaxDay(),
  };
}

/**
 * Why the server refused an accept-risk answer, translated, from its rule message (ctem_cases.check_transition and
 * gate_answer.check_acceptance, #5174, UX r1 B2); null for any other failure, which keeps the generic toast. Pure.
 */
export function acceptanceRefusal(message: string | null | undefined, t_i18n: Translate): string | null {
  const text = (message ?? "").toLowerCase();
  if (endDatePassed(message)) return t_i18n("The end date on this decision has passed. Pick a new one.");
  if (/the expiry date is at most \d+ days away/.test(text)) return t_i18n("The expiry date is past the latest day allowed. Pick an earlier day.");
  if (text.includes("the expiry date must be in the future")) return t_i18n("The expiry date must be after today.");
  if (text.includes("needs a review date") || text.includes("needs an expiry date")) return t_i18n("Pick the expiry date.");
  if (text.includes("needs a reason")) return t_i18n("Type the reason.");
  if (text.includes("needs an owner")) return t_i18n("The case needs an owner before its risk is accepted.");
  return null;
}

/** The option of the current ask *key* names when it keeps its item waiting (#1719); null otherwise. Pure. */
export function keepsWaitingOption(item: Pick<WorkItem, "ask">, key: string | null | undefined): WorkItemAskOption | null {
  if (!key) return null;
  const folded = key.toLowerCase();
  return item.ask?.options?.find((o) => o.keeps_waiting === true && o.key.toLowerCase() === folded) ?? null;
}

/**
 * The answer a keep-waiting option recorded on an item still waiting (#2500); null when none.
 * Read from `payload.answer` (option, label, answered_by, answered_at) as `answer_work_item` stores it. An answer the
 * platform holds (`not_applied`, #6580) reads the same way, with why it is not applied. Pure.
 */
export function keptAnswer(item: WorkItem, t_i18n: Translate): DecisionAnswered | null {
  if (!item.needs_human) return null;
  const answer = (item.payload as { answer?: unknown } | null)?.answer;
  if (!answer || typeof answer !== "object") return null;
  const { option, label, answered_by: by, answered_at: at, not_applied: reason, text } = answer as Record<string, unknown>;
  if (typeof reason === "string" && isHeldAnswer(reason) && typeof at === "string" && at) {
    const joined = (item.payload as { joined_signals?: unknown } | null)?.joined_signals;
    return heldAnswered(t_i18n, {
      reason,
      label: [label, text].find((v): v is string => typeof v === "string" && !!v) ?? null,
      answered_by: typeof by === "string" && by ? by : null,
      answered_at: at,
      joined: Array.isArray(joined) ? joined.length : 0,
      ai_off: item.context?.ai_off,
    });
  }
  const kept = typeof option === "string" ? keepsWaitingOption(item, option) : null;
  if (!kept || typeof at !== "string" || !at) return null;
  const blockers =
    (item.blocked_on?.length ?? 0) + (item.blocked_on_refs ?? []).filter((ref) => !ref.state).length;
  const agent = item.context?.owner_agent;
  const agentName = agent?.accessible && agent.name ? agent.name : null;
  const waiting =
    blockers > 0
      ? t_i18n("Still waiting for {count, plural, one {# other step} other {# other steps}} to finish.", { count: blockers })
      : agentName
        ? t_i18n("Still waiting: {agent} asks again when there is something new to decide.", { agent: agentName })
        : t_i18n("Still waiting: its agent asks again when there is something new to decide.");
  return {
    label: typeof label === "string" && label ? label : kept.label,
    by: typeof by === "string" && by ? by : null,
    at,
    waiting,
  };
}

/** A work item as the shared card reads it; *inCase*: shown inside its own case, no case link. Pure: tests read it. */
export function workItemDecisionView(item: WorkItem, t_i18n: Translate, { inCase = false }: { inCase?: boolean } = {}): DecisionView {
  const ask = item.ask ?? null;
  const title = item.title?.trim();
  const fallback = item.card_fallback ?? null;
  const brief = fallback?.brief?.trim() ?? "";
  const technical = item.blocked_reason?.trim() ?? "";
  const asker = item.context?.owner_agent;
  const cardLinks = linksWithoutCase(ask?.links?.length ? ask.links : (fallback?.links ?? []), itemCases(item)).map((link) =>
    link.kind === "opencti_draft" ? { ...link, label: t_i18n("Open the draft") } : link,
  );
  // A draft that serves no case adds its PIR to the same row, once (UX round 1 on #5644, B2).
  const pirLink = itemCases(item).length ? null : noCasePirLink(item, t_i18n("Open the PIR"));
  if (pirLink && !cardLinks.some((link) => link.url === pirLink.url)) cardLinks.push(pirLink);
  return {
    question:
      ask?.question?.trim() ||
      (title ? t_i18n("Decision needed: {title}", { title }) : t_i18n("An agent waits for your decision on this work item.")),
    // One Markdown document, as written (#5742).
    context: ask?.context ?? null,
    // The whole context when the card's cap cut it (#2800).
    fullContext: ask?.context_full ?? null,
    // The drafted rules it approves, shown as artifacts (#5742).
    artifacts: item.decision_artifacts ?? [],
    options: askOptions(ask?.options ?? [], t_i18n, ask?.text_label, item.correlation_key),
    recommendation: ask?.recommendation ?? null,
    deadline: ask?.deadline ?? null,
    // Every case the item serves leads the card (#2370, #5627); an agent link to one of them is not shown twice.
    // The platform's draft link is worded in the reader's language (#5627).
    links: cardLinks,
    lead: (itemCases(item).length || item.ctem_no_case) && !inCase ? <WorkItemCaseLink item={item} pirInLinks /> : undefined,
    asker: asker?.accessible && asker.name ? asker.name : null,
    answered: keptAnswer(item, t_i18n),
    technical: technical ? <p className="whitespace-pre-wrap break-words">{technical}</p> : undefined,
    notice: fallback ? (
      <div className="space-y-1" data-testid="work-item-decision-fallback">
        {!ask?.question && brief && (
          <ChatMarkdown content={brief} className="chat-markdown content-compact text-default-secondary" remoteImages={false} />
        )}
        <p className="content-compact font-medium text-default-primary" data-testid="work-item-decision-incomplete">
          {t_i18n("This card is incomplete: its agent is asked to rewrite it.")}
        </p>
      </div>
    ) : undefined,
  };
}

export function WorkItemDecisionCard({
  item,
  canAnswer,
  onAnswered,
  onAnswerSent,
  readOnlyNote,
  inCase = false,
}: {
  item: WorkItem;
  canAnswer: boolean;
  /** The card is shown inside the CTEM case it is about: no "Open the case" lead (#2370). */
  inCase?: boolean;
  /** Shown when the person cannot answer; defaults to the company-managed note. */
  readOnlyNote?: string;
  /** Runs once the answer or an ask left: the detail dialog closes. */
  onAnswered?: () => void;
  /** Runs once an answer that hands the item back left, with the option sent and its label (the CTEM case page shows it being applied, #2746). */
  onAnswerSent?: (sent: { option: string | null; label: string | null }) => void;
}) {
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const openAcceptedRisk = useOpenAcceptedRisk();
  const answer = useAnswerWorkItem();
  // The answer would start an agent while AI may not run (#7346). A list row carries no `answer_blocked`: there, only a
  // reader whose group has no AI is refused on a case decision, whose own item always has an agent.
  const group = useAiDisabledGroup();
  const blocked: AnswerBlocked | null =
    item.answer_blocked ?? (group !== null && item.owner_agent_id ? { code: "ai_disabled", scope: "group" } : null);
  // Remounts the card after a sent answer, so the typed words are cleared.
  const [round, setRound] = useState(0);
  // Why the server refused the last answer, shown in the option's panel (#5174, UX r1 B2).
  const [answerError, setAnswerError] = useState<string | null>(null);
  // The answer on its way, from the click (#5434): the card shows it in one line, never the option list.
  const [sending, setSending] = useState<{ label: string | null } | null>(null);

  const send = async ({ option, text, date }: DecisionAnswer) => {
    if (blocked || (!option && !text)) return;
    setAnswerError(null);
    const label = (option && item.ask?.options?.find((o) => o.key === option)?.label) || null;
    setSending({ label: option ? (label ?? option) : null });
    try {
      // An accepted risk's review date goes as the end of that day in UTC, as the case page sends it (#5174).
      const acceptedUntil = date ? acceptanceEndOfDay(date) : undefined;
      const answered = await answer.mutateAsync({
        id: item.id,
        option,
        text,
        accepted_until: acceptedUntil,
        ask_revision: item.ask?.revision,
      });
      setRound((n) => n + 1);
      // A keep-waiting option hands nothing back: the item keeps waiting with the answer on it (#2500).
      const keeps = !!keepsWaitingOption(item, option);
      // An answer the platform holds (#6580) hands nothing back either: the card stays, with the answer and why.
      const held = isHeldAnswer(answered?.answer_warning);
      // Only an owner agent that cannot run leaves the answer waiting, named (#3127, #5996); any other
      // answer is applied by the platform, a run of the owner when nothing else takes it: "sent".
      const unapplied = keeps ? null : unappliedAnswerToast(t_i18n, answered);
      // Reopened to its agent, the item is not accepted yet: the agent applies the answer.
      const accepted = !keeps && answered?.status !== "open";
      const chosen = item.ask?.options?.find((o) => o.key === option);
      const noEnd = accepted && chosen?.accepted_until === NO_END_DATE && isRemediationDecision(item.correlation_key);
      toast(
        unapplied
          ? unapplied
          : {
              title: keeps ? t_i18n("Answer recorded") : t_i18n("Answer sent"),
              description: keeps
                ? t_i18n("Your answer is recorded; the work item keeps waiting.")
                : accepted && acceptedUntil
                  ? t_i18n("The risk is accepted until {date}.", { date: formatEndDay(intl, acceptedUntil) })
                  : noEnd
                    ? t_i18n("The risk is accepted with no end date.")
                    : t_i18n("The work item is back with its agent, with your answer."),
              // An acceptance is found again in the ledger (#6744).
              action:
                (accepted && acceptedUntil) || noEnd
                  ? { label: t_i18n("Open the accepted risk"), onClick: () => openAcceptedRisk(remediationCaseId(item.correlation_key)) }
                  : undefined,
              variant: "success",
            },
      );
      // The card stays on a kept or held answer, so the person sees it recorded.
      if (keeps || held) {
        setSending(null);
      } else {
        onAnswerSent?.({ option: option ?? null, label });
        onAnswered?.();
      }
    } catch (e) {
      // The backend detail is untranslated: log it, show a translated hint.
      console.error("work item answer failed", e);
      // Refused or failed: the options come back with the error, the decision is never lost.
      setSending(null);
      // A refused acceptance says why in the panel, where the person fixes it; never only the generic toast.
      const message = e instanceof Error ? e.message : String(e);
      const refusal =
        answerBlockedRefusal(t_i18n, e) ?? (date || endDatePassed(message) ? acceptanceRefusal(message, t_i18n) : null);
      if (refusal) {
        setAnswerError(refusal);
        return;
      }
      toast(
        changedDecisionToast(t_i18n, e) ?? {
          title: t_i18n("Failed to send the answer"),
          description: t_i18n("Try again, or reload the item if it changed."),
          variant: "error",
        },
      );
    }
  };

  return (
    <DecisionCard
      key={round}
      view={workItemDecisionView(item, t_i18n, { inCase })}
      canAnswer={canAnswer && !blocked}
      pending={answer.isPending}
      onAnswer={(a) => void send(a)}
      answerError={answerError}
      onAnswerErrorSeen={() => setAnswerError(null)}
      sending={sending}
      readOnlyNote={
        canAnswer && blocked
          ? answerBlockedNote(t_i18n, blocked)
          : (readOnlyNote ?? t_i18n("Only an administrator can answer a company-managed work item."))
      }
      testId="work-item-decision"
    >
      {/* An answer on its way leaves nothing else to send (#5434, UX r1 B1): Ask the agent comes back with the options. */}
      {!sending && <WorkItemAskAgent item={item} onDone={onAnswered} />}
    </DecisionCard>
  );
}
