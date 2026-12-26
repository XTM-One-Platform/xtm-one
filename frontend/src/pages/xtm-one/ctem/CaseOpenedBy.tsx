// SPDX-License-Identifier: Apache-2.0

/**
 * "Opened by" on a case page (CTEM-03-UI, #892; dev-docs/ctem-loop-visibility.md
 * sections 3 and 4): the signals that opened or joined the case. Read through
 * `GET /ctem-signals?case_id=`, which applies the reader's visibility. A case
 * is opened only by a signal or split by a person or an agent (#1529): a case
 * with no signal says which, and one a source read built before the readers
 * recorded signals is labelled legacy.
 *
 * Compact since #1679 point 6 (Sam, 24 Nov 2026): the signals are grouped by
 * trigger path, lens, source and scope decision (`opened-by-groups.ts`). A
 * group draws one line: the path, lens and source chips, a count chip, the
 * scope sentence once, the first and last seen days, the subjects as chips
 * ("+N more" past the first few) and the loop trace of its newest signal as a
 * button. A group of up to three signals keeps the per-signal detail; a larger
 * one opens ("Show all (N)") into a one-row-height table of its signals, each
 * with its own loop trace button (the shared DataTable: ten rows a page,
 * searchable by subject), collapsed by default above five.
 *
 * Every loop trace button opens the shared trace sheet over the case (Sam,
 * 24 Nov 2026): the case route keeps its pathname and carries `?signal=<id>`,
 * so a reload reopens it and Back, Close or Escape return to the case.
 *
 * Short provenance since #6307 (Sam, 20 Dec 2026): when the case read carries
 * `provenance`, the card opens with one line per source and its count ("6 signals
 * from Microsoft Defender XDR", "1 signal from OpenCTI"), and the signal list
 * above (gate decision and loop trace kept) folds behind "Show the signals".
 */
import { useMemo, useState } from "react";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";
import { Skeleton } from "@/components/ui/skeleton";
import { ToneBadge } from "@/components/ui/tone-badge";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useCtemCaseSignals, type CtemSignal } from "@/hooks/api/useCtemSignalsApi";
import { useFormatter } from "@/i18n";
import { formatCount } from "@/lib/number-format";
import { formatDayIntl } from "@/lib/relative-time";
import type { CtemCaseEvent, CtemCaseProvenance } from "@/hooks/api/useCtemCasesApi";
import { signalProviderName } from "@/lib/signal-provider-name";
import { SourceLogo } from "./inventory-icons";
import { NO_SIGNAL_ORIGIN_LABEL, noSignalOrigin } from "./case-loop-reason";
import { LoopTraceButton } from "./LoopTraceButton";
import { LoopTraceSheet, useLoopTraceParam } from "./loop/LoopTraceSheet";
import { DecisionInputs, SIGNAL_STATE_LABEL, decisionInputs, decisionSentence } from "./loop/DecisionReason";
import { signalSourcePhrase } from "./loop/SignalLoopTrace";
import {
  OPENED_BY_COLLAPSE_ABOVE,
  OPENED_BY_DETAIL_MAX,
  groupOpenedBySignals,
  signalSubject,
  type OpenedByGroup,
} from "./opened-by-groups";

/**
 * The row action column of the expanded table holds the "Loop trace" button in
 * every locale: fr "Parcours dans la boucle" measures 196 px, es 173 px, en and
 * ja 125 px (UX round 1 of #1896), plus the cell padding.
 */
const LOOP_TRACE_ACTIONS_WIDTH = 220;

const LENS_LABEL: Record<string, string> = { inside: "Inside", outside: "Outside", world: "World" };
/** Subjects drawn as chips on a group line before "+N more". */
const SUBJECT_CHIPS = 4;

export function CaseOpenedBy({
  caseId,
  history,
  provenance,
}: {
  caseId: string;
  history?: readonly CtemCaseEvent[];
  /** #6307: the case's signals counted by source; absent on an older API (the list then shows unfolded). */
  provenance?: CtemCaseProvenance;
}) {
  const { t_i18n, intl } = useFormatter();
  const { data, isLoading, isError } = useCtemCaseSignals(caseId);
  const groups = useMemo(() => groupOpenedBySignals(data?.signals ?? []), [data]);
  const trace = useLoopTraceParam();
  const short = Boolean(provenance && provenance.total > 0);
  const [listOpen, setListOpen] = useState(false);
  const listId = `ctem-opened-by-list-${caseId}`;
  const list = (
    <ul className="space-y-3" id={short ? listId : undefined}>
      {groups.map((group) => (
        <li key={group.key}>
          {group.signals.length <= OPENED_BY_DETAIL_MAX ? (
            <ul className="space-y-3">
              {group.signals.map((s) => (
                <SignalDetail key={s.id} signal={s} />
              ))}
            </ul>
          ) : (
            <SignalGroup group={group} />
          )}
        </li>
      ))}
    </ul>
  );

  if (short && provenance) {
    return (
      <Card data-testid="ctem-case-opened-by">
        <CardHeader>
          <CardTitle>
            <CaseCardTitleText icon={CASE_SECTION_ICON.opened_by}>{t_i18n("Opened by")}</CaseCardTitleText>
          </CardTitle>
        </CardHeader>
        <CardContent className="flex flex-col gap-2 content-base">
          <ul className="flex flex-col gap-1" data-testid="ctem-case-opened-by-provenance">
            {provenance.by_source.map((s) => (
              <li key={s.provider} className="flex min-w-0 items-center gap-2" data-testid="ctem-case-opened-by-source" data-source={s.provider}>
                <SourceLogo source={s.provider} />
                <span>
                  {t_i18n("{count, plural, one {# signal from {source}} other {# signals from {source}}}", {
                    count: s.count,
                    source: signalProviderName(s.provider, t_i18n),
                  })}
                </span>
              </li>
            ))}
          </ul>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-9 gap-1 self-start"
            aria-expanded={listOpen}
            aria-controls={listId}
            onClick={() => setListOpen((v) => !v)}
            data-testid="ctem-case-opened-by-provenance-toggle"
          >
            <Icon name="chevron-down" size={16} className={listOpen ? "rotate-180 transition-transform" : "transition-transform"} aria-hidden />
            <span>{listOpen ? t_i18n("Hide the signals") : t_i18n("Show the signals ({count})", { count: formatCount(intl.locale, provenance.total) })}</span>
          </Button>
          {listOpen &&
            (isLoading && !data ? (
              <Skeleton className="h-10 w-full" />
            ) : isError && !data ? (
              <p className="text-default-secondary">{t_i18n("The signals of this case could not be read.")}</p>
            ) : (
              list
            ))}
        </CardContent>
        <LoopTraceSheet signalId={trace.signal} onClose={trace.close} showOpenInSignals currentCaseId={caseId} />
      </Card>
    );
  }

  return (
    <Card data-testid="ctem-case-opened-by">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.opened_by}>{t_i18n("Opened by")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent>
        {isLoading && !data ? (
          <Skeleton className="h-10 w-full" />
        ) : isError && !data ? (
          <p className="content-base text-default-secondary">{t_i18n("The signals of this case could not be read.")}</p>
        ) : groups.length === 0 ? (
          <p className="content-base text-default-secondary" data-testid="ctem-case-opened-by-origin">
            {t_i18n(NO_SIGNAL_ORIGIN_LABEL[noSignalOrigin(history)])}
          </p>
        ) : (
          list
        )}
      </CardContent>
      <LoopTraceSheet signalId={trace.signal} onClose={trace.close} showOpenInSignals currentCaseId={caseId} />
    </Card>
  );
}

/** The path label, lens and source of a signal, as chips. */
function PathChips({ signal }: { signal: CtemSignal }) {
  const { t_i18n } = useFormatter();
  return (
    <>
      <span className="flex min-w-0 items-center gap-1.5 font-medium">
        <Icon name="workflow" size={16} className="shrink-0 text-default-secondary" aria-hidden />
        <span className="truncate">{t_i18n(signal.trigger_path_label || signal.trigger_path)}</span>
      </span>
      <ToneBadge tone="neutral">{t_i18n(LENS_LABEL[signal.lens] ?? signal.lens)}</ToneBadge>
      {/* Where the signal came from (CTEM-29-UI): the leak source, OpenCTI for a supplier report. */}
      <ToneBadge tone="neutral" data-testid="ctem-case-opened-by-source">
        {signalSourcePhrase(signal.source.provider, t_i18n)}
      </ToneBadge>
    </>
  );
}

/** One signal in full: a group of one to three keeps today's detail, with the loop trace as a button. */
function SignalDetail({ signal }: { signal: CtemSignal }) {
  const { t_i18n, intl } = useFormatter();
  return (
    <li className="flex min-w-0 flex-col gap-1 content-base" data-testid="ctem-case-opened-by-signal">
      <span className="flex min-w-0 flex-wrap items-center gap-2">
        <PathChips signal={signal} />
        <TruncatedText text={signalSubject(signal)} className="text-default-secondary" />
        <LoopTraceButton signalId={signal.id} subject={signalSubject(signal)} className="ml-auto" />
      </span>
      <span className="text-default-secondary">{decisionSentence(signal.decision, t_i18n, (iso) => formatDayIntl(intl, iso), { locale: intl.locale })}</span>
      <GateReasoning signal={signal} />
    </li>
  );
}

/**
 * The scope gate's reasoning behind the decision sentence (#4954 point 5): the inputs the
 * gate read (scope sources, primary assets reached with their example chains and totals,
 * criticality against the threshold, confidence), in words, folded by default. Display only:
 * the decision record is drawn as stored, the gate is never re-run.
 */
function GateReasoning({ signal }: { signal: CtemSignal }) {
  const { t_i18n } = useFormatter();
  const [open, setOpen] = useState(false);
  if (decisionInputs(signal.decision, t_i18n).length === 0) return null;
  const id = `ctem-opened-by-reasoning-${signal.id}`;
  return (
    <div className="flex min-w-0 flex-col gap-1">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="h-9 gap-1 self-start"
        aria-expanded={open}
        aria-controls={id}
        onClick={() => setOpen((v) => !v)}
        data-testid="ctem-case-opened-by-reasoning-toggle"
      >
        <Icon name="chevron-down" size={16} className={open ? "rotate-180 transition-transform" : "transition-transform"} aria-hidden />
        <span>{open ? t_i18n("Hide how the gate decided") : t_i18n("Show how the gate decided")}</span>
      </Button>
      {open && (
        <div id={id} data-testid="ctem-case-opened-by-reasoning">
          <DecisionInputs decision={signal.decision} />
        </div>
      )}
    </div>
  );
}

/** A group of more than three signals: one compact line, opening into a table. */
function SignalGroup({ group }: { group: OpenedByGroup }) {
  const { t_i18n, intl } = useFormatter();
  const [open, setOpen] = useState(group.signals.length <= OPENED_BY_COLLAPSE_ABOVE);
  const newest = group.signals[0];
  const count = group.signals.length;
  const shown = group.signals.slice(0, SUBJECT_CHIPS);
  const more = count - shown.length;
  const day = (iso: string | null) => (iso ? formatDayIntl(intl, iso) : "");
  const tableId = `ctem-opened-by-group-${newest.id}`;

  return (
    <div className="flex min-w-0 flex-col gap-1.5 content-base" data-testid="ctem-case-opened-by-group">
      <span className="flex min-w-0 flex-wrap items-center gap-2">
        <PathChips signal={newest} />
        <ToneBadge tone="blue" data-testid="ctem-case-opened-by-group-count">
          {t_i18n("{count, plural, one {# signal} other {# signals}}", { count })}
        </ToneBadge>
        <LoopTraceButton signalId={newest.id} subject={signalSubject(newest)} className="ml-auto" />
      </span>
      <span className="text-default-secondary" data-testid="ctem-case-opened-by-group-decision">
        {decisionSentence(newest.decision, t_i18n, (iso) => formatDayIntl(intl, iso), { locale: intl.locale })}
      </span>
      <GateReasoning signal={newest} />
      {(group.firstSeen || group.lastSeen) && (
        <span className="content-compact text-default-secondary">
          {t_i18n("First seen {first}, last seen {last}", { first: day(group.firstSeen), last: day(group.lastSeen) })}
        </span>
      )}
      <span className="flex min-w-0 flex-wrap items-center gap-1.5" data-testid="ctem-case-opened-by-subjects">
        {shown.map((s) => (
          <ToneBadge key={s.id} tone="neutral" className="max-w-[12rem]">
            <TruncatedText text={signalSubject(s)} />
          </ToneBadge>
        ))}
        {more > 0 && (
          <span className="content-compact text-default-secondary" data-testid="ctem-case-opened-by-subjects-more">
            {t_i18n("+{count} more", { count: more })}
          </span>
        )}
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="gap-1"
          aria-expanded={open}
          aria-controls={tableId}
          onClick={() => setOpen((v) => !v)}
          data-testid="ctem-case-opened-by-toggle"
        >
          <Icon name="chevron-down" size={16} className={open ? "rotate-180 transition-transform" : "transition-transform"} aria-hidden />
          {/* One fold wording on the case page, the one of CaseFoldToggle (#1679, advisory A1 of #1918). */}
          <span>{open ? t_i18n("Show fewer") : t_i18n("Show all ({count})", { count: formatCount(intl.locale, count) })}</span>
        </Button>
      </span>
      {open && <SignalTable id={tableId} signals={group.signals} />}
    </div>
  );
}

/**
 * The signals of a group in the shared DataTable (dev-docs/reference/data-tables.md):
 * one-line rows, sortable, searchable by subject, ten rows a page.
 */
function SignalTable({ id, signals }: { id: string; signals: CtemSignal[] }) {
  const { t_i18n, intl } = useFormatter();
  const firstSeen = (s: CtemSignal) => s.first_seen_at ?? s.observed_at;
  const columns: DataTableColumn<CtemSignal>[] = [
    { key: "subject", header: "Subject", cell: (s) => signalSubject(s), sortValue: (s) => signalSubject(s) },
    {
      key: "first_seen",
      header: "First seen",
      width: 120,
      hideable: true,
      cell: (s) => (firstSeen(s) ? formatDayIntl(intl, firstSeen(s) as string) : ""),
      sortValue: (s) => firstSeen(s) ?? "",
    },
    { key: "state", header: "State", width: 140, hideable: true, cell: (s) => t_i18n(SIGNAL_STATE_LABEL[s.state] ?? s.state) },
  ];

  return (
    <div id={id} className="min-w-0" data-testid="ctem-case-opened-by-table">
      <DataTable
        rows={signals}
        columns={columns}
        rowKey={(s) => s.id}
        layout="fixed"
        defaultPageSize={10}
        searchFields={(s) => [signalSubject(s)]}
        searchPlaceholder={t_i18n("Filter the signals")}
        noFilters="one group of signals of one path and decision: the subject search is the only narrowing"
        emptyLabel={t_i18n("No signal matches the filter.")}
        noResultsLabel={t_i18n("No signal matches the filter.")}
        rowActions={(s) => <LoopTraceButton signalId={s.id} subject={signalSubject(s)} compact />}
        rowActionsWidth={LOOP_TRACE_ACTIONS_WIDTH}
        rowTestId="ctem-case-opened-by-signal"
      />
    </div>
  );
}
