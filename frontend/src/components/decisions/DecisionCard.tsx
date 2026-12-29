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
 * One card for every human gate (#842, S3; dev-docs/human-gates.md section 3
 * and J.1). A source-neutral `DecisionView` (question, context, options,
 * recommendation, deadline, links, who asks, where from) renders the same
 * way whether a work item, a run's question, a tool approval or an
 * irreversible consent asks it:
 *
 * - the question as the heading, who asks and the sources under it, the
 *   context as Markdown;
 * - every option a full-width tile of the same width, the label on line 1 and
 *   its effect on line 2, the recommended one accented with a pill;
 * - an option that needs a second look (Approve always, a consent, a reject
 *   that asks why) opens a confirm panel under the tiles before it is sent;
 * - free text folded behind "Answer differently" when there are options, open
 *   when there are none;
 * - what only agents read under a folded "Technical details".
 *
 * The card holds no transport: the caller maps its source to a view and sends
 * the answer (`onAnswer`) through the endpoint it already uses.
 */
import { useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { Icon, Spinner, Textarea } from "@filigran/design-system";

import { ChatMarkdown } from "@/components/chat/ChatMarkdown";
import { DecisionArtifacts } from "@/components/decisions/DecisionArtifacts";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DateFilterInput } from "@/components/ui/date-filter-input";
import { DisclosureSummary } from "@/components/ui/disclosure";
import { Label } from "@/components/ui/label";
import { SettingsField, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useFormatter } from "@/i18n";
import { formatShortDateTimeIntl } from "@/lib/relative-time";
import { cn } from "@/lib/utils";
import type { DecisionArtifact } from "@/types";

/** One choice of a decision: `key` is what the answer sends. */
export interface DecisionOption {
  key: string;
  label: string;
  effect?: string | null;
  /** A second look before it is sent: the text of the confirm panel. */
  confirm?: string;
  /** The confirm panel takes an optional reason (a reject: the agent reads why). */
  asksReason?: boolean;
  /** The confirm panel reads as a warning (an irreversible action, a standing grant). */
  warning?: boolean;
  /**
   * The option is answered by a value the person types (#4794): the label of the required text field its panel
   * opens; the option is never sent without the value.
   */
  needsText?: string;
  /**
   * The option also needs a day the person picks (#5174, an accepted risk's review date): its panel opens a
   * required date field; the option is never sent without it.
   */
  needsDate?: DecisionDateField;
}

/** A required day of an option's panel, `yyyy-mm-dd` bounds and the day it opens on. */
interface DecisionDateField {
  label: string;
  helper?: string;
  /** Said instead of `helper` while the field holds no day (#7270). */
  emptyHelper?: string;
  min?: string;
  max?: string;
  initial: string;
}

/** A decision as a person reads it, whatever asks it. */
export interface DecisionView {
  question: string;
  /** The question is Markdown (a run's `request_human_input`): rendered, never shown raw. */
  questionMarkdown?: boolean;
  /**
   * The context for the reader, one Markdown document (#5742): a string is rendered as written (fenced code,
   * lists and indentation kept); lines given as a list are joined as paragraphs.
   */
  context?: string | readonly string[] | null;
  /** The whole context when the card's cap cut it (`ask.context_full`, #2800): folded under "Full context", one Markdown document. */
  fullContext?: string | null;
  /** The drafted rules the decision approves, each shown as an artifact under the context (#5742). */
  artifacts?: readonly DecisionArtifact[] | null;
  options: readonly DecisionOption[];
  /** The key of the recommended option. */
  recommendation?: string | null;
  /** ISO-8601: shown in the reader's time zone. */
  deadline?: string | null;
  links?: readonly { label: string; url: string }[];
  /** Who asks, named only when the reader may see it. */
  asker?: string | null;
  /**
   * Free text: "auto" folds it behind the options when there are some; "open" shows it unfolded
   * under them (a page opened to write an answer); "none" offers none.
   */
  freeText?: "auto" | "open" | "none";
  freeTextLabel?: string;
  /** Under a folded "Technical details": what only agents read. */
  technical?: ReactNode;
  /** Under the context, before the options (an incomplete card says so here). */
  notice?: ReactNode;
  /** The primary way to the object the decision is about, under the question, before the sources (#2370). */
  lead?: ReactNode;
  /**
   * An answer is recorded and the decision stays open on purpose (a work item's keep-waiting option, #2500):
   * the card says what was answered, by whom and when, and what it still waits for; the options fold
   * behind "Change the answer".
   */
  answered?: DecisionAnswered | null;
}

/** A recorded answer that keeps its decision open (#2500). */
export interface DecisionAnswered {
  label: string;
  /** Who answered, named as the server stored it; null when unknown. */
  by?: string | null;
  /** ISO-8601: shown in the reader's time zone. */
  at: string;
  /** The platform holds the answer (#6580): recorded, not applied; `waiting` says why. */
  held?: boolean;
  /** What the decision still waits for, one sentence. */
  waiting: string;
}

// The card marks the recommended option itself, from `recommendation` (J.1): a
// label or an effect that carries the mark too shows a second recommendation
// beside the pill (#2799, #2895). The pattern of `without_recommended_mark`
// (backend/app/services/decision_ask.py): the word in parentheses or brackets,
// opening the text, or closing it after a separator. The word in a sentence
// ("the vendor's recommended patch") is not a mark.
const MARK_WORD = String.raw`(?:recommended|recommand[ée]e?s?)`;
const NOT_WORD = String.raw`[^\p{L}\p{N}_]`;
const RECOMMENDED_MARK = new RegExp(
  String.raw`[(\[]\s*${MARK_WORD}\s*[)\]]` +
    String.raw`|^${NOT_WORD}*${MARK_WORD}(?![\p{L}\p{N}_])${NOT_WORD}*` +
    String.raw`|[-\u2013\u2014:,;|/]\s*${MARK_WORD}${NOT_WORD}*$`,
  "giu",
);

/**
 * A context as one Markdown document (#5742), "" when empty. Pure: tests read it.
 *
 * A string is kept as written: no trim or blank-line drop, so a fenced code block, a list and
 * indentation reach the renderer whole. Two plain prose lines stay two paragraphs, as the card showed
 * them before (an ask's "2 to 4 plain lines"): only outside a fence, and never before a list item, an
 * indented, quoted, table or heading line. Lines given as a list (a tool approval's names) are joined
 * as paragraphs, as before.
 */
export function contextMarkdown(context: string | readonly string[] | null | undefined): string {
  if (context == null) return "";
  if (typeof context === "string") return context.trim() ? proseParagraphs(context.replace(/^\s*\n|\s+$/g, "")) : "";
  return context
    .map((line) => line.trim())
    .filter(Boolean)
    .join("\n\n");
}

const FENCE = /^\s{0,3}(```|~~~)/;
// A line that continues a Markdown block: a list item, indentation, a quote, a table row, a heading.
const BLOCK_LINE = /^(\s+\S|\s*([-*+]|\d+[.)])\s|\s*[>|#])/;

function proseParagraphs(text: string): string {
  const lines = text.split("\n");
  const out: string[] = [];
  let inFence = false;
  lines.forEach((line, index) => {
    out.push(line);
    if (FENCE.test(line)) inFence = !inFence;
    const next = lines[index + 1];
    if (inFence || next === undefined || !line.trim() || !next.trim()) return;
    if (FENCE.test(next) || BLOCK_LINE.test(line) || BLOCK_LINE.test(next)) return;
    out.push("");
  });
  return out.join("\n");
}

/**
 * *text* without its "recommended" markers: an ask stored before the write
 * guard of #2799 still carries them (#2895). A text that is nothing but the
 * mark is kept as written. Pure.
 */
export function withoutRecommendedMark(text: string | null | undefined): string {
  const raw = (text ?? "").trim();
  const cleaned = raw.replace(RECOMMENDED_MARK, " ");
  if (cleaned === raw) return raw;
  return cleaned.split(/\s+/).filter(Boolean).join(" ") || raw;
}

/** The effect as the card shows it: without a "recommended" mark, the tile carries its own pill (#842, J.1). */
export function effectText(effect: string | null | undefined): string {
  return withoutRecommendedMark(effect);
}

/** The option as the card shows it: label and effect without a "recommended" mark (#2895). Pure. */
function shownOption(option: DecisionOption): DecisionOption {
  return { ...option, label: withoutRecommendedMark(option.label) };
}

/**
 * The options in display order: the recommended one first, the others in the
 * order the source gave them.
 */
export function orderedOptions(options: readonly DecisionOption[], recommended?: string | null): DecisionOption[] {
  return [...options].sort((a, b) => Number(b.key === recommended) - Number(a.key === recommended));
}

/**
 * One option as a full-width tile (J.1): the label on line 1, its effect under
 * it, the whole tile one button. The effect is clamped to 3 lines; "Show more"
 * shows only when the clamp actually cuts the text (measured on the rendered
 * span and followed on resize), under the tile, outside the button.
 */
function DecisionTile({
  option,
  recommended,
  disabled,
  selected,
  testId,
  onPick,
}: {
  option: DecisionOption;
  recommended: boolean;
  disabled: boolean;
  selected: boolean;
  testId: string;
  onPick: () => void;
}) {
  const { t_i18n } = useFormatter();
  const [open, setOpen] = useState(false);
  const [cut, setCut] = useState(false);
  const effect = effectText(option.effect);
  const effectId = useId();
  const effectRef = useRef<HTMLSpanElement>(null);
  // Measured while clamped only: once open, the span is whole and the last
  // measure keeps "Show less" in place.
  useLayoutEffect(() => {
    const span = effectRef.current;
    if (!span || open) return;
    const measure = () => setCut(span.scrollHeight > span.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(span);
    return () => observer.disconnect();
  }, [effect, open]);
  const clamped = cut && !open;
  return (
    <li
      className="min-w-0"
      data-testid={`${testId}-tile`}
      data-option={option.key}
      data-recommended={recommended ? "true" : undefined}
    >
      <button
        type="button"
        disabled={disabled}
        onClick={onPick}
        aria-describedby={effect ? effectId : undefined}
        aria-pressed={option.confirm || option.asksReason ? selected : undefined}
        data-testid={`${testId}-option`}
        className={cn(
          "flex w-full flex-col items-stretch gap-1 rounded-sm border px-3 py-2 text-left transition-colors",
          "focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-focus",
          "disabled:cursor-not-allowed disabled:opacity-60",
          recommended || selected
            ? "border-accent bg-accent/10 enabled:hover:bg-accent/15"
            : "border-elevation-subtle bg-elevation-default enabled:hover:bg-elevation-hover",
        )}
      >
        <span className="flex min-w-0 items-start gap-2">
          <span className="min-w-0 flex-1 break-words content-base font-semibold text-default-primary" data-testid={`${testId}-option-label`}>
            {option.label}
          </span>
          {recommended && (
            <Badge variant="outline" className="content-caption shrink-0 gap-1 border-accent text-accent" data-testid={`${testId}-recommended`}>
              <Icon name="sparkles" size={16} aria-hidden />
              {t_i18n("Recommended")}
            </Badge>
          )}
        </span>
        {effect && (
          <span
            id={effectId}
            ref={effectRef}
            className={cn("block break-words content-compact text-default-secondary", !open && "line-clamp-3")}
            data-testid={`${testId}-effect`}
            data-clamped={clamped ? "true" : undefined}
          >
            {effect}
          </span>
        )}
      </button>
      {(cut || open) && (
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          className="mt-1 rounded-sm px-1 content-compact text-accent hover:underline focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-focus"
        >
          {open ? t_i18n("Show less") : t_i18n("Show more")}
        </button>
      )}
    </li>
  );
}

export interface DecisionAnswer {
  option?: string;
  text?: string;
  /** The day an option's date field holds, `yyyy-mm-dd` (#5174). */
  date?: string;
}

export function DecisionCard({
  view,
  canAnswer,
  pending = false,
  onAnswer,
  readOnlyNote,
  testId = "decision",
  children,
  textActions,
  answerError = null,
  onAnswerErrorSeen,
  sending = null,
  initialChoice = null,
}: {
  view: DecisionView;
  canAnswer: boolean;
  /** An answer is on its way: every control is disabled. */
  pending?: boolean;
  onAnswer: (answer: DecisionAnswer) => void;
  /** Shown instead of the free text when the reader may not answer. */
  readOnlyNote?: string;
  /** The test id prefix of every part (a source keeps its own: work-item-decision). */
  testId?: string;
  /** What the source adds at the foot of the card (Ask the agent). */
  children?: ReactNode;
  /** Secondary actions in the free text's action row, before "Send answer" (Discard). */
  textActions?: ReactNode;
  /**
   * Why the last answer was refused, translated by the source (#5174, UX r1 B2): shown in the option's panel until
   * the person changes a value, so a retry is never blind.
   */
  answerError?: string | null;
  /** The person changed a value after the refusal: the source clears `answerError`. */
  onAnswerErrorSeen?: () => void;
  /**
   * An answer is on its way (#5434): from the click, the options and the free text give way to one line naming the
   * answer sent (`label`, null for a free-text answer). The source clears it on a refusal, so the options come back.
   */
  sending?: { label: string | null } | null;
  /**
   * The option whose panel is open from the start (#5653): an answer link signed for an option that needs a typed value
   * or a second look opens on that option's panel, never posts it bare.
   */
  initialChoice?: string | null;
}) {
  const { t_i18n, intl } = useFormatter();
  const [text, setText] = useState("");
  const [chosen, setChosen] = useState<string | null>(initialChoice);
  const [reason, setReason] = useState("");
  const [day, setDay] = useState("");
  const textId = useId();
  const options = orderedOptions(view.options.map(shownOption), view.recommendation);
  const confirming = options.find((o) => o.key === chosen) ?? null;
  const disabled = !canAnswer || pending;
  const dateField = confirming?.needsDate;
  // A day typed past the field's bounds is refused here, before the send, never only by the server (#5174, UX r1 B2).
  const dayOutOfRange = !!dateField && !!day && ((!!dateField.min && day < dateField.min) || (!!dateField.max && day > dateField.max));
  const shownDay = (value: string) => intl.formatDate(`${value}T00:00:00Z`, { year: "numeric", month: "short", day: "numeric", timeZone: "UTC" });
  const dayError =
    dayOutOfRange && dateField
      ? dateField.max
        ? t_i18n("Pick a day from {first} to {last}.", {
            first: dateField.min ? shownDay(dateField.min) : shownDay(day),
            last: shownDay(dateField.max),
          })
        : t_i18n("The expiry date must be after today.")
      : null;
  const dayHelper = dayError ? undefined : (!day && dateField?.emptyHelper) || dateField?.helper;
  const editValue = <T,>(set: (value: T) => void) => (value: T) => {
    set(value);
    if (answerError) onAnswerErrorSeen?.();
  };
  const freeTextMode = view.freeText ?? "auto";
  const textLabel = view.freeTextLabel ?? (options.length > 0 ? t_i18n("Or answer in your own words") : t_i18n("Your answer"));
  const context = contextMarkdown(view.context);
  const fullContext = contextMarkdown(view.fullContext);
  const [fullContextOpen, setFullContextOpen] = useState(false);
  const links = view.links ?? [];

  const pick = (option: DecisionOption) => {
    if (option.confirm || option.asksReason || option.needsText || option.needsDate) {
      setChosen((current) => (current === option.key ? null : option.key));
      // Words already typed under "Answer differently" are the value of an option that needs one (#4794).
      setReason(option.needsText ? text.trim() : "");
      setDay(option.needsDate?.initial ?? "");
      return;
    }
    // Words typed under "Answer differently" go with the option.
    onAnswer({ option: option.key, text: text.trim() || undefined });
  };

  const sendText = () => {
    const words = text.trim();
    if (!words) return;
    onAnswer({ text: words });
    setText("");
  };

  const freeText = (
    <div className="space-y-1.5">
      <Label htmlFor={textId} className="text-default-secondary">
        {textLabel}
      </Label>
      <Textarea id={textId} aria-label={textLabel} value={text} rows={2} onChange={(e) => setText(e.target.value)} />
      <div className="flex items-center justify-end gap-2">
        {textActions}
        <Button variant={options.length > 0 ? "outline" : "default"} className="gap-1" disabled={!text.trim() || pending} onClick={sendText}>
          <Icon name="send" size={16} aria-hidden /> {t_i18n("Send answer")}
        </Button>
      </div>
    </div>
  );

  const controls = (
    <>
      {options.length > 0 && (
        <ul className="grid grid-cols-1 gap-2" data-testid={`${testId}-options`}>
          {options.map((option) => (
            <DecisionTile
              key={option.key}
              option={option}
              recommended={!!view.recommendation && option.key === view.recommendation}
              selected={chosen === option.key}
              disabled={disabled}
              testId={testId}
              onPick={() => pick(option)}
            />
          ))}
        </ul>
      )}

      {confirming && (
        <div
          className={cn(
            "space-y-2 rounded-sm border p-3",
            confirming.warning ? "border-feedback-warning-primary/40 bg-feedback-warning-primary/5" : "border-elevation-subtle bg-elevation-default",
          )}
          data-testid={`${testId}-confirm`}
          data-option={confirming.key}
        >
          {confirming.confirm && (
            <p className={cn("flex items-start gap-1.5 content-compact", confirming.warning ? "text-feedback-warning-tertiary" : "text-default-secondary")}>
              {confirming.warning && <Icon name="triangle-alert" size={16} className="mt-0.5 shrink-0" aria-hidden />}
              {confirming.confirm}
            </p>
          )}
          {/* The required fields of a panel are the shared form field, as the case page's Accept risk dialog draws them:
              the required mark, the label colour and the helper type match (#5174, UX r1 B1). */}
          {confirming.needsText && (
            <SettingsField id={`${textId}-value`} label={confirming.needsText} required>
              <Textarea
                id={`${textId}-value`}
                aria-labelledby={settingsFieldLabelId(`${textId}-value`)}
                aria-required
                required
                data-testid={`${testId}-needs-text`}
                value={reason}
                rows={2}
                onChange={(e) => editValue(setReason)(e.target.value)}
              />
            </SettingsField>
          )}
          {dateField && (
            <div data-testid={`${testId}-needs-date`}>
              <SettingsField id={`${textId}-date`} label={dateField.label} helper={dayHelper} required>
                <DateFilterInput
                  id={`${textId}-date`}
                  aria-labelledby={settingsFieldLabelId(`${textId}-date`)}
                  aria-describedby={dayHelper ? settingsFieldHintId(`${textId}-date`) : undefined}
                  min={dateField.min}
                  max={dateField.max}
                  value={day}
                  error={dayError ?? undefined}
                  onChange={editValue(setDay)}
                />
              </SettingsField>
            </div>
          )}
          {answerError && (
            <p className="content-compact text-feedback-error-tertiary" role="alert" data-testid={`${testId}-refusal`}>
              {answerError}
            </p>
          )}
          {confirming.asksReason && !confirming.needsText && (
            <div className="space-y-1.5">
              <Label htmlFor={`${textId}-reason`} className="text-default-secondary">
                {t_i18n("Why not? (optional: the agent sees this and can adapt)")}
              </Label>
              <Textarea
                id={`${textId}-reason`}
                aria-label={t_i18n("Why not? (optional: the agent sees this and can adapt)")}
                value={reason} rows={2} onChange={(e) => setReason(e.target.value)} />
            </div>
          )}
          {/* A long option label never pushes Back out of the card: the row wraps and the Send label truncates with its tooltip (UX r1 B1 of #4826). */}
          <div className="flex min-w-0 flex-wrap items-center justify-end gap-2">
            <Button variant="ghost" size="sm" className="h-9 shrink-0" disabled={pending} onClick={() => setChosen(null)}>
              {t_i18n("Back")}
            </Button>
            <Button
              size="sm"
              // The design-system Button wraps its children in an inline-flex span: without min-w-0 on it the
              // label never truncates and overflows the button (lab, UX r2 self-check of #4826).
              className="h-9 min-w-0 max-w-full [&>span]:min-w-0 [&>span]:max-w-full"
              disabled={disabled || (!!confirming.needsText && !reason.trim()) || (!!confirming.needsDate && (!day || dayOutOfRange))}
              data-testid={`${testId}-confirm-send`}
              onClick={() =>
                onAnswer({ option: confirming.key, text: reason.trim() || undefined, date: confirming.needsDate ? day : undefined })
              }
            >
              <TruncatedText text={t_i18n("Confirm: {option}", { option: confirming.label })} />
            </Button>
          </div>
        </div>
      )}

      {/* A refusal with no option panel open (a free answer) is said above the text, never lost (#5653). */}
      {answerError && !confirming && (
        <p className="content-compact text-feedback-error-tertiary" role="alert" data-testid={`${testId}-refusal`}>
          {answerError}
        </p>
      )}

      {canAnswer &&
        (freeTextMode === "none" ? null : options.length > 0 && freeTextMode === "auto" ? (
          // With options, free text is the exception: folded behind one line (J.1).
          <details data-testid={`${testId}-free-text`}>
            <DisclosureSummary>{t_i18n("Answer differently")}</DisclosureSummary>
            <div className="pt-2">{freeText}</div>
          </details>
        ) : (
          freeText
        ))}
    </>
  );

  // A card shown read only never says "your decision" (UX r1 B2 of #1497); an answered card waits on, not for you (#2500).
  const header = view.answered
    ? view.answered.held
      ? t_i18n("Answer recorded, not applied yet")
      : t_i18n("Answer recorded")
    : canAnswer
      ? t_i18n("Waiting for your decision")
      : t_i18n("Waiting for a decision");

  return (
    <section
      className="space-y-3 rounded-sm border border-accent/40 bg-accent/5 p-3"
      aria-labelledby={`${textId}-question`}
      data-testid={testId}
      onClick={(e) => e.stopPropagation()}
    >
      <div className="flex flex-wrap items-center gap-2">
        <Icon name="message-square" size={16} className="shrink-0 text-accent" aria-hidden />
        <span className="content-caption font-medium uppercase tracking-wider text-default-secondary">
          {header}
        </span>
        {view.deadline && (
          <Badge variant="secondary" className="content-caption ml-auto gap-1" data-testid={`${testId}-deadline`}>
            <Icon name="calendar" size={16} aria-hidden />
            {t_i18n("Answer by {date}", { date: formatShortDateTimeIntl(intl, view.deadline) })}
          </Badge>
        )}
      </div>
      {view.questionMarkdown ? (
        <div id={`${textId}-question`} className="content-base font-medium text-default-primary break-words" data-testid={`${testId}-question`}>
          <ChatMarkdown content={view.question} className="chat-markdown" remoteImages={false} />
        </div>
      ) : (
        <p id={`${textId}-question`} className="content-base font-medium text-default-primary whitespace-pre-wrap break-words" data-testid={`${testId}-question`}>
          {view.question}
        </p>
      )}
      {view.asker && (
        <p className="content-caption text-default-secondary" data-testid={`${testId}-asker`}>
          {t_i18n("Asked by {agent}", { agent: view.asker })}
        </p>
      )}
      {view.lead}
      {links.length > 0 && (
        <ul className="flex flex-wrap gap-2" aria-label={t_i18n("Sources")} data-testid={`${testId}-links`}>
          {links.map((link) => (
            <li key={link.url}>
              <Button asChild size="sm" variant="outline" className="gap-1">
                <a href={link.url} target="_blank" rel="noopener noreferrer" data-testid={`${testId}-link`}>
                  <Icon name="external-link" size={16} className="shrink-0" aria-hidden />
                  {link.label}
                </a>
              </Button>
            </li>
          ))}
        </ul>
      )}
      {context && !(fullContext && fullContextOpen) && (
        // The open fold holds the whole text: the capped copy steps aside so nothing shows twice (#2800).
        <div data-testid={`${testId}-context`}>
          <ChatMarkdown content={context} className="chat-markdown content-compact text-default-secondary" remoteImages={false} />
        </div>
      )}
      {fullContext && (
        // The card's cap cut the context: the whole text is one click away, never lost (#2800).
        <details
          data-testid={`${testId}-full-context`}
          open={fullContextOpen}
          onToggle={(e) => setFullContextOpen(e.currentTarget.open)}
        >
          <DisclosureSummary>{t_i18n("Full context")}</DisclosureSummary>
          <div className="pt-2">
            <ChatMarkdown content={fullContext} className="chat-markdown content-compact text-default-secondary" remoteImages={false} />
          </div>
        </details>
      )}
      <DecisionArtifacts artifacts={view.artifacts} testId={`${testId}-artifacts`} />
      {view.notice}

      {view.answered && (
        <div className="space-y-1 rounded-sm border border-elevation-subtle bg-elevation-default p-3" data-testid={`${testId}-answered`}>
          <p className="flex items-start gap-1.5 content-compact font-medium text-default-primary">
            {view.answered.held ? (
              <Icon name="triangle-alert" size={16} className="mt-0.5 shrink-0 text-feedback-warning-primary" aria-hidden />
            ) : (
              <Icon name="circle-check" size={16} className="mt-0.5 shrink-0 text-accent" aria-hidden />
            )}
            <span className="min-w-0 break-words" data-testid={`${testId}-answered-line`}>
              {view.answered.by
                ? t_i18n("Answered: {option} by {person}, {date}.", {
                    option: withoutRecommendedMark(view.answered.label),
                    person: view.answered.by,
                    date: formatShortDateTimeIntl(intl, view.answered.at),
                  })
                : t_i18n("Answered: {option}, {date}.", {
                    option: withoutRecommendedMark(view.answered.label),
                    date: formatShortDateTimeIntl(intl, view.answered.at),
                  })}
            </span>
          </p>
          <p className="content-compact text-default-secondary" data-testid={`${testId}-still-waiting`}>
            {view.answered.waiting}
          </p>
        </div>
      )}

      {sending ? (
        // Clicked: the option list never stays on screen while the answer travels (#5434, Sam 14 Dec 2026).
        <p className="flex items-center gap-1.5 content-compact text-default-secondary" role="status" data-testid={`${testId}-sending`}>
          <Spinner size="sm" label={t_i18n("Loading")} />
          <span className="min-w-0 break-words">
            {sending.label
              ? t_i18n("Sending your answer: {option}.", { option: withoutRecommendedMark(sending.label) })
              : t_i18n("Sending your answer.")}
          </span>
        </p>
      ) : view.answered ? (
        // A recorded answer that keeps the decision open (#2500): the options are folded, one click away.
        canAnswer && (
          <details data-testid={`${testId}-change`}>
            <DisclosureSummary>{t_i18n("Change the answer")}</DisclosureSummary>
            <div className="space-y-3 pt-2">{controls}</div>
          </details>
        )
      ) : (
        controls
      )}

      {!canAnswer && readOnlyNote && <p className="content-compact text-default-secondary">{readOnlyNote}</p>}

      {view.technical && (
        <details data-testid={`${testId}-technical`}>
          <DisclosureSummary>{t_i18n("Technical details")}</DisclosureSummary>
          <div className="pt-2 content-compact text-default-secondary">{view.technical}</div>
        </details>
      )}

      {children}
    </section>
  );
}
