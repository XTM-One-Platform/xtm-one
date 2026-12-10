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

/** The ask's links without the ones that open *kase* (the agent linked it too). Pure. */
export function linksWithoutCase<T extends { url: string }>(links: readonly T[], kase: WorkItemCtemCase | null | undefined): T[] {
  if (!kase) return [...links];
  return links.filter((link) => !link.url.includes(`/ctem/cases/${kase.id}`));
}

export function WorkItemCaseLink({ item }: { item: WorkItem }) {
  const { t_i18n, intl } = useFormatter();
  const location = useLocation();
  const now = useNow();
  const kase = item.ctem_case;
  if (!kase) return null;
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
