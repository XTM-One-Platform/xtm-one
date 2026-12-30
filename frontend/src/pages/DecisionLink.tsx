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
 * The page an answer link opens - `/decide/:token` (dev-docs/human-gates.md
 * I.4). A card sent from a Microsoft account, an agent account or an email
 * carries one link per option; the link is signed for one recipient and one
 * option. Signed in as that recipient, opening an option link answers in one
 * click (no second confirmation) and the page shows the recorded answer, unless
 * the option needs a typed value (`needs_text`) or a second look (`confirm`):
 * then the page opens that option's panel and sends nothing before Confirm
 * (#5653). A refused answer keeps the card with the reason inline; the
 * "Answer with text" link shows the question and a text field. A second open,
 * or an open after another surface answered, shows the decided state (who,
 * which option, when) and answers nothing. A link sent to someone else, an
 * expired link and a link that is not valid each say so, with nothing to act
 * on. The link to the source sits under every state the reader may act from.
 *
 * An open decision is drawn by the shared `DecisionCard` (one component for
 * every human gate, #842 S3): the question, the context as Markdown, the
 * deadline, the options with the recommended one, and the free text open on
 * the "Answer with text" link. Only the states proper to a link (recording,
 * decided, refused) are drawn here.
 */
import { useEffect, useRef } from "react";
import { Link, useParams } from "react-router-dom";
import { Icon, Spinner } from "@filigran/design-system";

import { answerBlockedNote, answerBlockedRefusal } from "@/components/decisions/answer-blocked";
import { DecisionCard, type DecisionOption, type DecisionView } from "@/components/decisions/DecisionCard";
import { Button } from "@/components/ui/button";
import { unappliedAnswerToast } from "@/components/work-items/WorkItemAskAgent";
import { askOptions } from "@/components/work-items/WorkItemDecisionCard";
import {
  TEXT_LINK_OPTION,
  linkErrorStatus,
  useAnswerDecisionLink,
  useDecisionLink,
  type DecisionLinkView,
} from "@/hooks/api/useDecisionLinkApi";
import { endDatePassedRefusal, heldAnswerToast, heldAnswered } from "@/components/decisions/held-answer";
import { useFormatter } from "@/i18n";
import { formatShortDateTimeIntl } from "@/lib/relative-time";

type Refusal = "elsewhere" | "invalid" | "expired" | "failed";
type Translate = ReturnType<typeof useFormatter>["t_i18n"];

/**
 * The ask's options as the in-app card draws them: `confirm`, `needs_text` worded by `text_label` (#2150, #4794). An
 * option link answers its signed option only, so its card shows that option alone (#5653).
 */
function linkOptions(view: DecisionLinkView, t_i18n: Translate): DecisionOption[] {
  const options = askOptions(view.ask?.options ?? [], t_i18n, view.ask?.text_label);
  if (view.option === TEXT_LINK_OPTION) return options;
  const signed = options.filter((o) => o.key.toLowerCase() === view.option.toLowerCase());
  return signed.length > 0 ? signed : options;
}

/** The signed option of an option link when it cannot be sent in one click: a typed value or a second look (#5653). */
function panelOption(view: DecisionLinkView, t_i18n: Translate): DecisionOption | null {
  if (view.option === TEXT_LINK_OPTION) return null;
  const signed = linkOptions(view, t_i18n).find((o) => o.key.toLowerCase() === view.option.toLowerCase());
  return signed && (signed.needsText || signed.confirm || signed.needsDate) ? signed : null;
}

/** An open link as the shared card reads it. */
function linkDecisionView(view: DecisionLinkView, t_i18n: Translate): DecisionView {
  const ask = view.ask ?? {};
  return {
    question: ask.question?.trim() || t_i18n("An agent waits for your decision."),
    context: ask.context ?? null,
    fullContext: ask.context_full ?? null,
    // The drafted rules the context references, as on the in-app card (#5742).
    artifacts: view.artifacts ?? [],
    options: linkOptions(view, t_i18n),
    recommendation: ask.recommendation ?? null,
    deadline: view.deadline ?? ask.deadline ?? null,
    links: ask.links ?? [],
    freeText: view.option === TEXT_LINK_OPTION ? "open" : "none",
    // An answer the platform holds is shown with why, never the options again (#6580).
    answered: heldAnswered(t_i18n, view.held_answer),
  };
}

/**
 * A refusal the page states as its own state (someone else's, invalid, expired link); any other is said on the card. An
 * answer refused because AI may not run is a 403 too (#7346): the link is the reader's, the card says the reason.
 */
function isLinkRefusal(error: unknown, t_i18n: Translate): boolean {
  if (answerBlockedRefusal(t_i18n, error)) return false;
  const status = linkErrorStatus(error);
  return status === 403 || status === 404 || status === 410;
}

/**
 * Why the answer was refused, in the reader's language (#5653): the server's rule messages are English, so the known ones
 * are translated and any other is shown as sent rather than lost. Pure.
 */
function answerRefusal(error: unknown, t_i18n: Translate): string {
  const message = error instanceof Error ? error.message : "";
  if (message.toLowerCase().includes("needs the value typed in the text field")) {
    return t_i18n("This answer needs the value typed in the text field: type it, then send again.");
  }
  // A link asks no date: the person picks a new one on the decision itself (#7270).
  return answerBlockedRefusal(t_i18n, error) ?? endDatePassedRefusal(t_i18n, error) ?? (message.trim() || t_i18n("Your answer was not recorded. Try again."));
}

function refusalOf(error: unknown): Refusal {
  const status = linkErrorStatus(error);
  if (status === 403) return "elsewhere";
  if (status === 404) return "invalid";
  if (status === 410) return "expired";
  return "failed";
}

/**
 * The frame every state of the page shares: one centred card, the source link under it.
 * `card`: the children are the shared decision card, which draws its own border.
 */
function Frame({ children, sourceLink, card = false }: { children: React.ReactNode; sourceLink?: string | null; card?: boolean }) {
  const { t_i18n } = useFormatter();
  return (
    <main className="flex min-h-dvh items-center justify-center bg-elevation-default px-4 py-8 text-default-primary">
      <div className="w-full max-w-lg space-y-3">
        {card ? (
          <div data-testid="decision-link">{children}</div>
        ) : (
          <section
            className="space-y-3 rounded-sm border border-elevation-subtle bg-elevation-default p-4"
            data-testid="decision-link"
          >
            {children}
          </section>
        )}
        {sourceLink && (
          <div className="flex justify-center">
            <Button asChild variant="link" className="gap-1" data-testid="decision-link-source">
              <Link to={sourceLink}>
                <Icon name="external-link" size={16} className="shrink-0" aria-hidden />
                {t_i18n("Open the source")}
              </Link>
            </Button>
          </div>
        )}
      </div>
    </main>
  );
}

/** The question the decision asked, as a heading. */
function Question({ view }: { view: DecisionLinkView }) {
  const { t_i18n } = useFormatter();
  const question = view.ask?.question?.trim() || t_i18n("An agent waits for your decision.");
  return (
    <h1 className="content-base font-medium text-default-primary" data-testid="decision-link-question">
      {question}
    </h1>
  );
}

/**
 * Who answered, which option, when; `now` when this click recorded it. A keep-waiting option records the answer and
 * leaves the decision open on purpose (#2500): the page says so (#5653).
 */
function Decided({ view, now }: { view: DecisionLinkView; now: boolean }) {
  const { t_i18n, intl } = useFormatter();
  const decided = view.decided;
  const cancelled = decided?.status === "cancelled" || view.status === "cancelled";
  const keepsWaiting = now && view.status === "open";
  // Recorded, held since the case changed (#6580): never told as sent.
  const held = now ? heldAnswerToast(t_i18n, view) : null;
  // Recorded, its agent goes on with it later (AI off, an agent that cannot run): said under the state (#7346).
  const later = now && !held ? unappliedAnswerToast(t_i18n, view) : null;
  const answer = decided?.label || decided?.option || decided?.text?.trim() || (keepsWaiting ? view.option_label : null) || null;
  const when = decided?.answered_at ? formatShortDateTimeIntl(intl, decided.answered_at) : null;
  return (
    <>
      <div className="flex items-center gap-2">
        <Icon
          name={held ? "triangle-alert" : cancelled ? "ban" : "circle-check"}
          size={20}
          className={
            held
              ? "shrink-0 text-feedback-warning-primary"
              : cancelled
                ? "shrink-0 text-default-secondary"
                : "shrink-0 text-feedback-success-primary"
          }
          aria-hidden
        />
        <span className="content-base font-medium" data-testid="decision-link-state" data-state={now ? "answered" : cancelled ? "closed" : "decided"}>
          {held
            ? held.title
            : keepsWaiting
            ? t_i18n("Your answer is recorded; the work item keeps waiting.")
            : now
            ? t_i18n("Your answer is recorded.")
            : cancelled
              ? t_i18n("This decision is closed: nobody needs to answer it any more.")
              : t_i18n("This decision is already answered.")}
        </span>
      </div>
      {(held ?? later) && (
        <p className="content-compact text-default-secondary" data-testid="decision-link-held">
          {(held ?? later)?.description}
        </p>
      )}
      <Question view={view} />
      {!cancelled && answer && (
        <dl className="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1 content-compact" data-testid="decision-link-decided">
          <dt className="text-default-secondary">{t_i18n("Answer given")}</dt>
          <dd className="min-w-0 break-words font-medium">{answer}</dd>
          {decided?.answered_by && (
            <>
              <dt className="text-default-secondary">{t_i18n("Answered by")}</dt>
              <dd className="min-w-0 break-words">{decided.answered_by}</dd>
            </>
          )}
          {when && (
            <>
              <dt className="text-default-secondary">{t_i18n("Answered at")}</dt>
              <dd>{when}</dd>
            </>
          )}
        </dl>
      )}
      {!now && !cancelled && (
        <p className="content-compact text-default-secondary">{t_i18n("Opening the link again changes nothing.")}</p>
      )}
    </>
  );
}

/** A link that answers nothing: sent to someone else, expired, not valid, or unreadable. */
function Refused({ refusal, onRetry }: { refusal: Refusal; onRetry: () => void }) {
  const { t_i18n } = useFormatter();
  const copy: Record<Refusal, { title: string; body: string }> = {
    elsewhere: {
      title: t_i18n("This answer link was sent to someone else."),
      body: t_i18n("Only the person it was sent to can answer with it. Your answer was not recorded."),
    },
    expired: {
      title: t_i18n("This answer link has expired."),
      body: t_i18n("Answer from the platform instead, or ask for the decision to be sent again."),
    },
    invalid: {
      title: t_i18n("This answer link is not valid."),
      body: t_i18n("It may be incomplete or the decision no longer exists. Open the original message again."),
    },
    failed: {
      title: t_i18n("The decision could not be loaded."),
      body: t_i18n("Check your connection and try again."),
    },
  };
  return (
    <>
      <div className="flex items-center gap-2">
        <Icon name="triangle-alert" size={20} className="shrink-0 text-feedback-warning-primary" aria-hidden />
        <h1 className="content-base font-medium" data-testid="decision-link-state" data-state={refusal}>
          {copy[refusal].title}
        </h1>
      </div>
      <p className="content-compact text-default-secondary">{copy[refusal].body}</p>
      {refusal === "failed" && (
        <div>
          <Button variant="outline" size="sm" className="gap-1.5" onClick={onRetry}>
            <Icon name="refresh-cw" size={16} aria-hidden /> {t_i18n("Try again")}
          </Button>
        </div>
      )}
    </>
  );
}

export default function DecisionLink() {
  const { token = "" } = useParams<{ token: string }>();
  const { t_i18n } = useFormatter();
  const link = useDecisionLink(token);
  const answer = useAnswerDecisionLink(token);
  // One answer per page load: React's double effect in development and a
  // refetch never send the option twice (the server is single use anyway).
  const sent = useRef(false);

  const view = link.data;
  // An answer that starts an agent while AI may not run (#7346): the link reads the decision and says why, it never
  // clicks into a refusal.
  const blocked = view?.answer_blocked ?? null;
  const isOptionLink = !!view && view.option !== TEXT_LINK_OPTION;
  // An option that needs a typed value or a second look opens its panel and waits for Confirm (#5653).
  const panel = view ? panelOption(view, t_i18n) : null;
  const shouldAnswer = !!view && view.status === "open" && isOptionLink && !panel && !blocked;

  useEffect(() => {
    if (!shouldAnswer || sent.current) return;
    sent.current = true;
    answer.mutate({});
  }, [shouldAnswer, answer]);

  if (link.isLoading) {
    return (
      <Frame>
        <Spinner size="md" label={t_i18n("Loading...")} />
      </Frame>
    );
  }

  if (link.isError || !view) {
    return (
      <Frame>
        <Refused refusal={refusalOf(link.error)} onRetry={() => void link.refetch()} />
      </Frame>
    );
  }

  // Only the link's own refusals (someone else's, invalid, expired) replace the card; any other refusal of the answer
  // (a value missing, a conflict) is said on the card, which stays answerable (#5653).
  if (answer.isError && isLinkRefusal(answer.error, t_i18n)) {
    return (
      <Frame sourceLink={view.source_link}>
        <Refused
          refusal={refusalOf(answer.error)}
          onRetry={() => {
            answer.reset();
            sent.current = false;
            void link.refetch();
          }}
        />
      </Frame>
    );
  }

  if (answer.data && (answer.data.status !== "open" || answer.data.answered_now)) {
    return (
      <Frame sourceLink={answer.data.source_link}>
        <Decided view={answer.data} now={!!answer.data.answered_now} />
      </Frame>
    );
  }

  if (view.status !== "open") {
    return (
      <Frame sourceLink={view.source_link}>
        <Decided view={view} now={false} />
      </Frame>
    );
  }

  // A one-click link records from the load; a panel option records from its Confirm; an auto-answer refused (a value
  // the server asks for) shows the card again with the reason.
  const recording = (shouldAnswer && !answer.isError) || answer.isPending;
  const option = isOptionLink ? view.option_label || view.option : null;
  const answerError = answer.isError ? answerRefusal(answer.error, t_i18n) : null;

  return (
    <Frame sourceLink={view.source_link} card>
      <DecisionCard
        view={linkDecisionView(view, t_i18n)}
        canAnswer={!blocked}
        readOnlyNote={blocked ? answerBlockedNote(t_i18n, blocked) : undefined}
        pending={recording}
        initialChoice={panel?.key ?? null}
        answerError={answerError}
        onAnswerErrorSeen={() => answer.reset()}
        onAnswer={({ option: picked, text }) => answer.mutate({ option: picked, text })}
        testId="decision-link-card"
      >
        {recording && (
          <div className="flex items-center gap-2" data-testid="decision-link-state" data-state="recording">
            <Spinner size="sm" label={option ? t_i18n("Recording your answer: {option}", { option }) : t_i18n("Recording your answer")} />
            <span className="content-compact text-default-secondary">
              {option ? t_i18n("Recording your answer: {option}", { option }) : t_i18n("Recording your answer")}
            </span>
          </div>
        )}
      </DecisionCard>
    </Frame>
  );
}
