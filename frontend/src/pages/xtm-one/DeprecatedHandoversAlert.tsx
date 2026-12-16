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

import { Link } from "react-router-dom";

import { DashboardNotice, NoticeAction } from "@/components/ui/dashboard-notice";
import { useAgentsWithDeprecatedHandovers } from "@/hooks/api/useAgentApi";
import { useFormatter } from "@/i18n";

/** How many agents the notice names before it counts the rest. */
const SHOWN = 5;

/**
 * Home page notice for the reader's agents that hold a deprecated handover:
 * one they no longer reach, inactive until its target is shared back. Lists
 * the agents the reader may edit (`GET /agents/deprecated-handovers`), each
 * linking to its page, where the banner names the handovers and removes
 * them. Renders nothing when none does.
 */
export function DeprecatedHandoversAlert() {
  const { t_i18n } = useFormatter();
  const { data } = useAgentsWithDeprecatedHandovers();
  const agents = data ?? [];
  if (agents.length === 0) return null;
  const shown = agents.slice(0, SHOWN);
  const more = agents.length - shown.length;
  return (
    <DashboardNotice
      variant="warning"
      title={t_i18n("{count, plural, one {# agent has a deprecated handover} other {# agents have deprecated handovers}}", { count: agents.length })}
      actions={
        agents.length === 1 ? (
          <NoticeAction variant="warning" to={`/agents/${agents[0].id}`}>
            {t_i18n("Review")}
          </NoticeAction>
        ) : undefined
      }
    >
      <p>{t_i18n("Each of these agents no longer reaches some of its handover targets: those handovers are inactive until the targets are shared back.")}</p>
      <ul className="mt-1 space-y-0.5" data-testid="deprecated-handover-agents">
        {shown.map((agent) => (
          <li key={agent.id}>
            <Link to={`/agents/${agent.id}`} className="font-medium hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus rounded-sm">
              {agent.name}
            </Link>{" "}
            <span>{t_i18n("{count, plural, one {(# handover)} other {(# handovers)}}", { count: agent.count })}</span>
          </li>
        ))}
        {more > 0 && <li>{t_i18n("{count, plural, one {and # more agent} other {and # more agents}}", { count: more })}</li>}
      </ul>
    </DashboardNotice>
  );
}
