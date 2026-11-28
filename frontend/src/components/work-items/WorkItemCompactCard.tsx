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
 * The chat card of a ``[[WORK_ITEM:uuid]]`` marker naming a work item that
 * is not a scheduled one-off (#2879): an agent-to-agent item handed to a desk.
 * Its title, status and priority, the agent that acts on it, its correlation
 * key, its newest note line and a link to the item. Same surface as the
 * scheduled card.
 */
import { Icon } from "@filigran/design-system";
import { Link } from "react-router-dom";
import { Badge } from "@/components/ui/badge";
import { TruncatedText } from "@/components/ui/truncated-text";
import { WorkItemAgent } from "@/components/work-items/WorkItemContextParts";
import { useFormatter } from "@/i18n";
import { workItemPath } from "@/lib/task-routes";
import { PRIORITY_LABELS, STATUS_LABELS } from "@/lib/work-item-context";
import { newestNoteLine } from "@/lib/work-item-notes";
import type { WorkItem } from "@/types";

export function WorkItemCompactCard({ item }: { item: WorkItem }) {
  const { t_i18n } = useFormatter();
  const owner = item.context?.owner_agent ?? null;
  const note = newestNoteLine(item.description);
  return (
    <div className="my-2 rounded-sm border border-elevation-subtle-soft layer-1 bg-elevation-default p-3" data-testid="work-item-compact-card">
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <Icon name="list-checks" size={16} className="shrink-0 text-accent" aria-hidden />
        <TruncatedText text={item.title} className="content-base font-medium" />
        <Badge variant="secondary" className="content-caption" data-testid="work-item-compact-status">
          {t_i18n(STATUS_LABELS[item.status])}
        </Badge>
        <Badge variant="secondary" className="content-caption">{t_i18n(PRIORITY_LABELS[item.priority])}</Badge>
      </div>
      <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 pl-6 content-compact">
        <dt className="text-default-secondary">{t_i18n("Owner agent")}</dt>
        <dd className="min-w-0" data-testid="work-item-compact-owner">
          {owner ? <WorkItemAgent agent={owner} /> : <span className="text-default-secondary">{t_i18n("Nobody")}</span>}
        </dd>
        {item.correlation_key && (
          <>
            <dt className="text-default-secondary">{t_i18n("Correlation key")}</dt>
            <dd className="min-w-0">
              <TruncatedText text={item.correlation_key} className="font-mono-plex" />
            </dd>
          </>
        )}
        {note && (
          <>
            <dt className="text-default-secondary">{t_i18n("Latest note")}</dt>
            <dd className="min-w-0" data-testid="work-item-compact-note">
              <TruncatedText text={note} />
            </dd>
          </>
        )}
      </dl>
      <div className="mt-2 pl-6">
        <Link to={workItemPath(item.id)} className="content-compact text-accent hover:underline" data-testid="work-item-compact-link">
          {t_i18n("Open the work item")}
        </Link>
      </div>
    </div>
  );
}
