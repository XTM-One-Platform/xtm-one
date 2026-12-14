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

import { useState } from "react";
import { Link } from "react-router-dom";
import { Alert, Button as AlertButton } from "@filigran/design-system";
import { AiDisabledTip } from "@/components/ui/ai-disabled";
import { useToast } from "@/components/ui/toast";
import { useAgent, useUpdateAgent } from "@/hooks/api/useAgentApi";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useFormatter } from "@/i18n";
import {
  type DeprecatedTarget,
  deprecatedHandoversRemedy,
  deprecatedHandoversSentence,
  refusedHandoversRemedy,
  refusedHandoversSentence,
  unreachedByReader,
} from "@/lib/deprecated-handovers";
import type { Agent, RunProfileDeprecatedHandovers } from "@/types";

/** The locale's "a, b and c". */
function useConjunction(): (items: string[]) => string {
  const { intl } = useFormatter();
  return (items) => intl.formatList(items, { type: "conjunction" });
}

/**
 * The agent page's banner for an editor: its handovers that grant nothing,
 * deprecated ones and exposure refusals apart, each removable here (AI-gated:
 * saving the agent is an AI route).
 */
export function DeprecatedHandoversNotice({
  agent,
  canManage,
}: {
  agent: Pick<Agent, "id" | "handover_agent_ids" | "deprecated_handovers">;
  canManage: boolean;
}) {
  const { t_i18n } = useFormatter();
  const formatList = useConjunction();
  const { toast } = useToast();
  const updateAgent = useUpdateAgent();
  const aiOff = useAiActionDisabled();
  // Removed here, before the agent's refetch lands: never sent back by the next
  // Remove. Held against the list it was removed from: a refetched list (one
  // that may have the handover re-added) drops it.
  const [removedFrom, setRemoved] = useState<{ list: Agent["handover_agent_ids"]; ids: ReadonlySet<string> }>(
    () => ({ list: agent.handover_agent_ids, ids: new Set() }),
  );
  const removed = removedFrom.list === agent.handover_agent_ids ? removedFrom.ids : new Set<string>();
  const lapsed = (agent.deprecated_handovers ?? []).filter((target) => !removed.has(target.id));
  if (!canManage || lapsed.length === 0) return null;
  const refused = lapsed.filter((target) => target.reason === "not_exposed");
  const deprecated = lapsed.filter((target) => target.reason !== "not_exposed");

  const removeHandover = (targetId: string) => {
    const gone = new Set([...removed, targetId]);
    updateAgent.mutate(
      { id: agent.id, handover_agent_ids: (agent.handover_agent_ids ?? []).filter((id) => !gone.has(id)) },
      {
        onSuccess: () => {
          setRemoved({ list: agent.handover_agent_ids, ids: gone });
          toast({ title: t_i18n("Handover removed"), variant: "success" });
        },
      },
    );
  };
  const rows = (targets: DeprecatedTarget[]) => (
    <ul className="mt-1 space-y-1">
      {targets.map((target) => (
        <li key={target.id} className="flex items-center justify-between gap-3" data-testid="deprecated-handover">
          {target.name ? (
            <Link to={`/agents/${target.id}`} className="truncate font-medium hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus rounded-sm">
              {target.name}
            </Link>
          ) : (
            <span className="truncate">{t_i18n("An agent you cannot open")}</span>
          )}
          <AiDisabledTip>
            <AlertButton
              priority="secondary"
              size="sm"
              aria-label={t_i18n("Remove the handover to {target}", { target: target.name ?? t_i18n("an agent you cannot open") })}
              disabled={updateAgent.isPending || aiOff}
              onClick={() => removeHandover(target.id)}
            >
              {t_i18n("Remove handover")}
            </AlertButton>
          </AiDisabledTip>
        </li>
      ))}
    </ul>
  );

  return (
    <div className="space-y-2" data-testid="deprecated-handovers-notice">
      {deprecated.length > 0 && (
        <Alert
          severity="warning"
          title={t_i18n("{count, plural, one {A handover of this agent is deprecated} other {# handovers of this agent are deprecated}}", { count: deprecated.length })}
          description={
            <>
              {deprecatedHandoversSentence(deprecated, t_i18n, formatList)} {deprecatedHandoversRemedy(deprecated.length, t_i18n)}
              {rows(deprecated)}
            </>
          }
        />
      )}
      {refused.length > 0 && (
        <Alert
          severity="warning"
          title={t_i18n("{count, plural, one {A handover of this agent is refused by its target's fleet} other {# handovers of this agent are refused by their targets' fleets}}", { count: refused.length })}
          description={
            <>
              {refusedHandoversSentence(refused, t_i18n, formatList)} {refusedHandoversRemedy(refused.length, t_i18n)}
              {rows(refused)}
            </>
          }
        />
      )}
    </div>
  );
}

/**
 * In chat, where the reader is the person the turn acts as: the handovers
 * their turns do not reach (a target they may open is still reached), each
 * reason in its own words. A 404 reads as no notice. Assignments and flows
 * act as the run's person: their run notice says it.
 */
export function DeprecatedHandoversUseNotice({ agentId, className }: { agentId: string | null | undefined; className?: string }) {
  const { t_i18n } = useFormatter();
  const formatList = useConjunction();
  const { data: agent } = useAgent(agentId ?? "", { notFoundIsOrdinary: true });
  const unreached = agentId ? unreachedByReader(agent?.deprecated_handovers ?? []) : [];
  if (unreached.length === 0) return null;
  const refused = unreached.filter((target) => target.reason === "not_exposed");
  const deprecated = unreached.filter((target) => target.reason !== "not_exposed");
  return (
    <div className={className} data-testid="deprecated-handovers-use-notice">
      <Alert
        severity="warning"
        title={deprecated.length > 0 ? deprecatedHandoversSentence(deprecated, t_i18n, formatList) : refusedHandoversSentence(refused, t_i18n, formatList)}
        description={deprecated.length > 0 && refused.length > 0 ? refusedHandoversSentence(refused, t_i18n, formatList) : undefined}
      />
    </div>
  );
}

/**
 * On the assignment page and an agent node of the flow editor: the agent's
 * deprecated handovers its runs do not reach, judged for the profile they run
 * as, not the viewer. Counted, never named.
 */
export function RunProfileDeprecatedHandoversNotice({
  data,
  flow = false,
  className,
}: {
  data: RunProfileDeprecatedHandovers | undefined;
  /** A flow: the profile is its owner's, the one its scheduled and event runs act as (a manual run acts as whoever starts it). */
  flow?: boolean;
  className?: string;
}) {
  const { t_i18n } = useFormatter();
  if (!data || data.count === 0) return null;
  const title = flow && data.profile_name
    ? t_i18n(
      "{count, plural, one {One of this agent's handovers is inactive for this flow's scheduled and event runs: {profile}, the flow owner they run as, cannot access its target.} other {# of this agent's handovers are inactive for this flow's scheduled and event runs: {profile}, the flow owner they run as, cannot access their targets.}}",
      { count: data.count, profile: data.profile_name },
    )
    : data.profile_name
    ? t_i18n(
      "{count, plural, one {One of this agent's handovers is inactive for its runs: {profile}, the profile they run as, cannot access its target.} other {# of this agent's handovers are inactive for its runs: {profile}, the profile they run as, cannot access their targets.}}",
      { count: data.count, profile: data.profile_name },
    )
    : t_i18n(
      "{count, plural, one {One of this agent's handovers is inactive for its runs: the profile they run as cannot access its target.} other {# of this agent's handovers are inactive for its runs: the profile they run as cannot access their targets.}}",
      { count: data.count },
    );
  return (
    <div className={className} data-testid="run-profile-deprecated-handovers-notice">
      <Alert
        severity="warning"
        title={title}
        description={data.profile_name ? t_i18n("A run started by hand acts as whoever starts it.") : undefined}
      />
    </div>
  );
}
