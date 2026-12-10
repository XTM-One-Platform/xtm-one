// SPDX-License-Identifier: Apache-2.0

/**
 * The CTEM Cases row of the command center (dev-docs/ctem-cases.md section
 * 7.4, UX decision Q1, #11545 slice S5a): one compact full-width row with the
 * four state Chips and their exact counts over one segmented bar in the state
 * colours of 7.0, then "N overdue" and "N accepted risks expire in 14 days",
 * each a link to the filtered Cases list. The counts are the list's own
 * (`GET /ctem-cases`, computed on the cases the caller sees, #11613), so the
 * row never counts a case the list would hide. No case and nothing to build
 * them from (no software inventory, no OpenAEV): one dismissible setup row.
 *
 * Cases in motion (#1621): "Waiting for a decision: N, oldest X", a link to
 * the case that waits longest (`GET /ctem-cases/overview`), absent at 0. No
 * inline approval: decisions stay in the unified decision system.
 *
 * Layout (Sam, 9 Dec 2026): vertical, beside Act now. The open states, then
 * the closed ones, one row each: state chip, a thin bar of its share of every
 * case, the exact count; the waiting, overdue and expiring links below.
 */
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Icon } from "@filigran/design-system";

import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { CTEM_CASE_STATES, CTEM_OPEN_CASE_STATES, useCtemCases, useCtemCasesOverview, type CtemCaseState } from "@/hooks/api/useCtemCasesApi";
import { useNow } from "@/hooks/useTick";
import { useFormatter } from "@/i18n";
import { BUTTON_ROLE_FOCUS_RING } from "@/lib/button-role";
import { formatCount } from "@/lib/number-format";
import { cn } from "@/lib/utils";

import { CASE_STATE_LABEL, CaseStateChip } from "./cases-shared";
import { caseDueFlags, casesListHref, EXPIRING_DAYS } from "./cases-due";
import { profileFieldHref } from "@/lib/organization-profile-tabs";

/**
 * The segment fill of each state: the feedback token of its hot tone
 * (7.0, #1267), the same colour as its badge. Accepted risk takes the neutral token, never the track's colour, so
 * its segment stays visible (at least 3:1 on the track, both themes).
 */
const SEGMENT_FILL: Record<CtemCaseState, string> = {
  new: "bg-feedback-warning-primary",
  analyzing: "bg-feedback-info-primary",
  waiting_decision: "bg-feedback-error-primary",
  remediating: "bg-feedback-info-primary",
  validating: "bg-feedback-info-primary",
  mitigated_watching: "bg-feedback-alert-primary",
  resolved: "bg-feedback-success-primary",
  accepted_risk: "bg-feedback-neutral-primary",
};

const LINK = cn("content-compact font-medium text-accent hover:underline", BUTTON_ROLE_FOCUS_RING);

export interface CasesCountsCardProps {
  /** Whether cases can be built at all: a software inventory or OpenAEV connected. */
  configured: boolean;
  /** Open the OpenAEV connect dialog of the page. */
  onConnectOpenAev: () => void;
}

export function CasesCountsCard({ configured, onConnectOpenAev }: CasesCountsCardProps) {
  const { t_i18n, intl } = useFormatter();
  const now = useNow();
  // One section of the command center: a failed read stays in this row.
  const { data, isLoading, isError, refetch } = useCtemCases({ throwOnError: false });
  const { data: overview } = useCtemCasesOverview();
  const [setupClosed, setSetupClosed] = useState(false);
  const counts = data?.counts;
  const total = counts ? CTEM_CASE_STATES.reduce((sum, s) => sum + (counts[s] ?? 0), 0) : null;
  const due = useMemo(() => {
    let overdue = 0;
    let expiring = 0;
    for (const c of data?.cases ?? []) {
      const flags = caseDueFlags(c, now);
      if (flags.includes("overdue")) overdue += 1;
      if (flags.includes("expiring")) expiring += 1;
    }
    return { overdue, expiring };
  }, [data, now]);
  const waiting = overview?.waiting;
  const waitingAge = (hours: number | null | undefined) =>
    hours == null
      ? null
      : hours < 48
        ? t_i18n("{hours} h", { hours: Math.max(1, Math.round(hours)) })
        : t_i18n("{days} d", { days: Math.round(hours / 24) });

  const header = (
    <div className="flex items-center justify-between gap-2">
      <h3 className="content-base font-semibold">{t_i18n("Cases")}</h3>
      <Link to="/ctem/cases" className={LINK}>
        {t_i18n("Open Cases")}
      </Link>
    </div>
  );

  let body;
  if (isError && !data) {
    body = (
      <p className="content-compact text-default-secondary">
        {t_i18n("Cases could not be read.")}{" "}
        <button type="button" onClick={() => void refetch()} className={LINK}>
          {t_i18n("Retry")}
        </button>
      </p>
    );
  } else if (total === 0 && !configured) {
    if (setupClosed) return null;
    return (
      <Card className="flex h-full flex-col overflow-hidden" data-testid="ctem-cases-card">
        <CardContent className="flex flex-1 flex-wrap items-center gap-3 p-4">
          <p className="min-w-0 flex-1 content-compact">{t_i18n("Build cases from your software")}</p>
          <Button asChild variant="outline">
            <Link to={profileFieldHref("software")}>{t_i18n("Add software")}</Link>
          </Button>
          <Button variant="outline" onClick={onConnectOpenAev}>
            {t_i18n("Connect OpenAEV")}
          </Button>
          <Button variant="ghost" size="icon" aria-label={t_i18n("Close")} onClick={() => setSetupClosed(true)}>
            <Icon name="x" size={16} />
          </Button>
        </CardContent>
      </Card>
    );
  } else if (total === 0) {
    body = (
      <p className="content-compact text-default-secondary">
        {t_i18n("No case yet: cases appear when open issues on your software share a fix.")}
      </p>
    );
  } else {
    // One row per state, the open states then the closed ones, each with its count and its
    // share of every case as a thin bar (Sam, 9 Dec 2026: a vertical layout beside Act now).
    const groups: { key: string; title: string; states: readonly CtemCaseState[] }[] = [
      { key: "open", title: t_i18n("Open cases"), states: CTEM_CASE_STATES.filter((s) => (CTEM_OPEN_CASE_STATES as readonly string[]).includes(s)) },
      { key: "closed", title: t_i18n("Closed cases"), states: CTEM_CASE_STATES.filter((s) => !(CTEM_OPEN_CASE_STATES as readonly string[]).includes(s)) },
    ];
    body = (
      <div className="flex h-full flex-col gap-3" aria-busy={isLoading && !data}>
        <div className="grid flex-1 content-start gap-x-6 gap-y-3 @md:grid-cols-2">
          {groups.map((group) => {
            const groupTotal = counts ? group.states.reduce((sum, s) => sum + (counts[s] ?? 0), 0) : undefined;
            return (
              <section key={group.key} className="flex min-w-0 flex-col gap-1" data-testid={`ctem-cases-group-${group.key}`}>
                <h4 className="flex items-baseline justify-between gap-2 content-caption font-medium text-default-secondary">
                  <span>{group.title}</span>
                  <span className="tabular-nums">{groupTotal === undefined ? "-" : formatCount(intl.locale, groupTotal)}</span>
                </h4>
                <ul className="flex flex-col divide-y divide-[var(--border-elevation-subtle-soft)]">
                  {group.states.map((state) => {
                    // A state the API leaves out holds no case: zero, never a dash.
                    const count = counts ? (counts[state] ?? 0) : undefined;
                    const label = t_i18n(CASE_STATE_LABEL[state]);
                    const share = total && count ? (count / total) * 100 : 0;
                    return (
                      <li key={state}>
                        <Link
                          to={casesListHref({ state })}
                          aria-label={count === undefined ? label : t_i18n("{state}: {count, plural, one {# case} other {# cases}}", { count, state: label })}
                          className={cn("grid grid-cols-[minmax(0,1fr)_4rem_2.5rem] items-center gap-3 rounded-sm py-1.5", BUTTON_ROLE_FOCUS_RING)}
                          data-testid={`ctem-cases-count-${state}`}
                        >
                          <span className="min-w-0">
                            <CaseStateChip state={state} />
                          </span>
                          <span className="h-1.5 overflow-hidden rounded-full bg-elevation-hover" aria-hidden="true">
                            {share > 0 && (
                              <span
                                className={cn("block h-full rounded-full", SEGMENT_FILL[state])}
                                style={{ width: `${Math.max(share, 4)}%` }}
                                data-testid={`ctem-cases-segment-${state}`}
                              />
                            )}
                          </span>
                          <span className="text-right content-compact font-semibold tabular-nums">
                            {count === undefined ? "-" : formatCount(intl.locale, count)}
                          </span>
                        </Link>
                      </li>
                    );
                  })}
                </ul>
              </section>
            );
          })}
        </div>
        {(due.overdue > 0 || due.expiring > 0 || (waiting && waiting.count > 0 && waiting.oldest)) && (
          <div className="flex flex-col gap-1 border-t border-[var(--border-elevation-subtle-soft)] pt-2">
            {waiting && waiting.count > 0 && waiting.oldest && (
              <Link
                to={`/ctem/cases/${waiting.oldest.case_id}`}
                state={{ backTo: "/", backLabel: "Back to Command Center" }}
                className={LINK}
                data-testid="ctem-cases-waiting"
              >
                {(() => {
                  const age = waitingAge(waiting.oldest_hours);
                  return age
                    ? t_i18n("Waiting for a decision: {count}, oldest {age}", { count: waiting.count, age })
                    : t_i18n("Waiting for a decision: {count}", { count: waiting.count });
                })()}
              </Link>
            )}
            {due.overdue > 0 && (
              <Link to={casesListHref({ due: "overdue" })} className={LINK} data-testid="ctem-cases-overdue">
                {t_i18n("{count, plural, one {# overdue} other {# overdue}}", { count: due.overdue })}
              </Link>
            )}
            {due.expiring > 0 && (
              <Link to={casesListHref({ due: "expiring" })} className={LINK} data-testid="ctem-cases-expiring">
                {t_i18n("{count, plural, one {# accepted risk expires in {days} days} other {# accepted risks expire in {days} days}}", {
                  count: due.expiring,
                  days: EXPIRING_DAYS,
                })}
              </Link>
            )}
          </div>
        )}
      </div>
    );
  }

  return (
    <Card className="flex h-full flex-col overflow-hidden" data-testid="ctem-cases-card">
      <CardContent className="@container flex flex-1 flex-col gap-2 p-4">
        {header}
        <div className="min-h-0 flex-1">{body}</div>
      </CardContent>
    </Card>
  );
}
