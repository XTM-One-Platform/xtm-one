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
import type { Agent } from "@/types";

/** The locale's "a, b and c". */
function useConjunction(): (items: string[]) => string {
  const { intl } = useFormatter();
  return (items) => intl.formatList(items, { type: "conjunction" });
}

/**
 * The agent page's banner, for a viewer who may edit the agent: its handovers
 * that grant nothing, from `deprecated_handovers`. A deprecated one is
 * inactive until its target is shared back; one the exposure rule refuses
 * waits for the target's fleet to expose it. A target is named (and linked)
 * only when the viewer may open it, "An agent you cannot open" otherwise.
 * Each handover can be removed here, in one click (AI-gated: saving the
 * agent is an AI route). Renders nothing for anyone else, or with none.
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
  const lapsed = agent.deprecated_handovers ?? [];
  if (!canManage || lapsed.length === 0) return null;
  const refused = lapsed.filter((target) => target.reason === "not_exposed");
  const deprecated = lapsed.filter((target) => target.reason !== "not_exposed");

  const removeHandover = (targetId: string) =>
    updateAgent.mutate(
      { id: agent.id, handover_agent_ids: (agent.handover_agent_ids ?? []).filter((id) => id !== targetId) },
      { onSuccess: () => toast({ title: t_i18n("Handover removed"), variant: "success" }) },
    );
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
            <AlertButton priority="secondary" size="sm" disabled={updateAgent.isPending || aiOff} onClick={() => removeHandover(target.id)}>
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
 * The warning shown where the agent *agentId* is used (chat, the assignment
 * page, the flow editor): its handovers that the reader's own use does not
 * reach. A target the reader may open is still reached by their turns, so
 * only the ones they may not open count. It never blocks: the agent and its
 * other handovers run as before. Renders nothing when there is none, and for
 * an agent the reader can no longer read (a 404 is an answer, not a fault).
 */
export function DeprecatedHandoversUseNotice({ agentId, className }: { agentId: string | null | undefined; className?: string }) {
  const { t_i18n } = useFormatter();
  const formatList = useConjunction();
  const { data: agent } = useAgent(agentId ?? "", { notFoundIsOrdinary: true });
  const unreached = agentId ? unreachedByReader(agent?.deprecated_handovers ?? []) : [];
  if (unreached.length === 0) return null;
  return (
    <div className={className} data-testid="deprecated-handovers-use-notice">
      <Alert severity="warning" title={deprecatedHandoversSentence(unreached, t_i18n, formatList)} />
    </div>
  );
}
