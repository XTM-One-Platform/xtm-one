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
 * "Open the case" (#2370): the primary way from a work item filed on a CTEM
 * case (a review, validation, remediation, launch, mobilize or re-test gate)
 * to the case page, in the app. The backend derives the case from the gate key
 * and sends it only when the reader may read it (`item.ctem_case`), so the
 * button never leads to a 404. The case page's Back returns to the item.
 * Beside it, the case row (#2876): "Case: <title>" with the same urgency and
 * state chips as the case page header, and, while the case is open, the shared
 * SLA countdown with "SLA due <date>" in its tooltip (UX round 1 on #2881, B1-B4).
 */
import { Icon } from "@filigran/design-system";
import { Link, useLocation } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { TruncatedText } from "@/components/ui/truncated-text";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { isOpenCaseState, type CtemCasePriority, type CtemCaseSeverity, type CtemCaseState } from "@/hooks/api/useCtemCasesApi";
import { useNow } from "@/hooks/useTick";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { CaseUrgencyChip, slaCountdown, slaSentence } from "@/pages/xtm-one/ctem/case-loop";
import { CASE_PRIORITY_LABEL, CASE_STATE_LABEL, CaseStateChip } from "@/pages/xtm-one/ctem/cases-shared";
import type { WorkItem, WorkItemCtemCase } from "@/types";

const SEVERITIES: ReadonlySet<string> = new Set(["P1", "P2", "P3"]);

/** Every case the item serves (#5627): `ctem_cases`, else the single `ctem_case` of an older read. Pure. */
export function itemCases(item: Pick<WorkItem, "ctem_case" | "ctem_cases">): WorkItemCtemCase[] {
  if (item.ctem_cases?.length) return item.ctem_cases;
  return item.ctem_case ? [item.ctem_case] : [];
}

/** The ask's links without the ones that open one of *cases* (the agent linked it too). Pure. */
export function linksWithoutCase<T extends { url: string }>(
  links: readonly T[],
  cases: WorkItemCtemCase | readonly WorkItemCtemCase[] | null | undefined,
): T[] {
  const list = cases ? (Array.isArray(cases) ? cases : [cases as WorkItemCtemCase]) : [];
  if (!list.length) return [...links];
  return links.filter((link) => !list.some((kase) => link.url.includes(`/ctem/cases/${kase.id}`)));
}

function CaseLead({ kase }: { kase: WorkItemCtemCase }) {
  const { t_i18n, intl } = useFormatter();
  const location = useLocation();
  const now = useNow();
  const severity = kase.severity && SEVERITIES.has(kase.severity) ? (kase.severity as CtemCaseSeverity) : null;
  const priority = kase.priority && kase.priority in CASE_PRIORITY_LABEL ? (kase.priority as CtemCasePriority) : null;
  const state = kase.state && kase.state in CASE_STATE_LABEL ? (kase.state as CtemCaseState) : null;
  // The countdown runs only while the case is worked in, as on every other case surface;
  // an unproven case's SLA is indicative: its date, no countdown (#4312, UX r1 B1).
  const open = isOpenCaseState(kase.state);
  const countdown = open && !kase.sla_provisional ? slaCountdown(kase.sla_due_at, now) : null;
  const dueDate = kase.sla_due_at ? intl.formatDate(kase.sla_due_at, { dateStyle: "medium", timeStyle: "short" }) : null;
  const indicative = open && Boolean(kase.sla_provisional) && dueDate !== null;
  return (
    <div className="flex min-w-0 items-center gap-3" data-testid="work-item-case">
      <Button asChild className="shrink-0 gap-1.5">
        <Link
          to={kase.path}
          state={{ backTo: `${location.pathname}${location.search}`, backLabel: "Back to the work item" }}
          data-testid="work-item-case-link"
        >
          <Icon name="briefcase" size={16} className="shrink-0" aria-hidden />
          {t_i18n("Open the case")}
        </Link>
      </Button>
      {/* One flex child beside the button: a wrap lands under the title, never under the button. */}
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-2 gap-y-1">
        {kase.pending && (
          <span className="content-caption shrink-0 text-default-secondary" data-testid="work-item-case-pending">
            {t_i18n("Case details are loading. Reload to see them.")}
          </span>
        )}
        {kase.title && (
          <span className="min-w-0 max-w-full" data-testid="work-item-case-title">
            <TruncatedText text={t_i18n("Case: {title}", { title: kase.title })} className="content-compact text-default-primary" />
          </span>
        )}
        {(severity || priority) && (
          <span className="shrink-0" data-testid="work-item-case-urgency">
            <CaseUrgencyChip severity={severity} priority={(priority ?? "low") as CtemCasePriority} />
          </span>
        )}
        {state && (
          <span className="shrink-0" data-testid="work-item-case-state">
            <CaseStateChip state={state} />
          </span>
        )}
        {countdown && (
          <Tip content={dueDate ? t_i18n("SLA due {date}", { date: dueDate }) : null}>
            <span
              tabIndex={0}
              className={cn(
                "content-caption shrink-0",
                countdown.late ? "text-feedback-error-primary" : "text-default-secondary",
                TIP_WRAP_FOCUS_RING,
              )}
              data-testid="work-item-case-sla"
            >
              {slaSentence(countdown, t_i18n, intl.locale)}
            </span>
          </Tip>
        )}
        {indicative && dueDate && (
          <span className="content-caption shrink-0 text-default-secondary" data-testid="work-item-case-sla-indicative">
            {t_i18n("Indicative SLA: {date}", { date: dueDate })}
          </span>
        )}
      </div>
    </div>
  );
}

/** A PIR desk draft card that serves no CTEM case says so, with its PIR (#5627). */
function NoCaseLine({ item }: { item: WorkItem }) {
  const { t_i18n } = useFormatter();
  const pirUrl = item.ctem_no_case?.pir_url;
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1" data-testid="work-item-no-case">
      <span className="content-compact text-default-secondary">{t_i18n("No CTEM case")}</span>
      {pirUrl && (
        <a href={pirUrl} target="_blank" rel="noreferrer" className="content-compact text-accent hover:underline" data-testid="work-item-no-case-pir">
          {t_i18n("Open the PIR")}
        </a>
      )}
    </div>
  );
}

export function WorkItemCaseLink({ item }: { item: WorkItem }) {
  const cases = itemCases(item);
  if (!cases.length) return item.ctem_no_case ? <NoCaseLine item={item} /> : null;
  return (
    <div className="flex min-w-0 flex-col gap-2" data-testid="work-item-cases">
      {cases.map((kase) => (
        <CaseLead key={kase.id} kase={kase} />
      ))}
    </div>
  );
}
