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
import { Icon } from "@filigran/design-system";
import { cn } from "@/lib/utils";
import { AiDisabledTip } from "@/components/ui/ai-disabled";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/ui/toast";
import { useAgent, useUpdateAgent } from "@/hooks/api/useAgentApi";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useFormatter } from "@/i18n";
import { deprecatedHandoversRemedy, deprecatedHandoversSentence } from "@/lib/deprecated-handovers";
import type { Agent } from "@/types";

/**
 * The agent page's banner for its deprecated handovers: the ones it no
 * longer reaches, inactive until the target is shared back. The server sends
 * `deprecated_handovers` to a viewer who may edit the agent, naming only the
 * targets that viewer may open; the others read "an agent you cannot open".
 * Each handover can be removed here, in one click (AI-gated: saving the
 * agent is an AI route).
 */
export function DeprecatedHandoversNotice({
  agent,
  canManage = false,
}: {
  agent: Pick<Agent, "id" | "handover_agent_ids" | "deprecated_handovers">;
  canManage?: boolean;
}) {
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const updateAgent = useUpdateAgent();
  const aiOff = useAiActionDisabled();
  const deprecated = agent.deprecated_handovers ?? [];
  if (deprecated.length === 0) return null;
  const formatList = (items: string[]) => intl.formatList(items, { type: "conjunction" });

  const removeHandover = (targetId: string) =>
    updateAgent.mutate(
      { id: agent.id, handover_agent_ids: (agent.handover_agent_ids ?? []).filter((id) => id !== targetId) },
      { onSuccess: () => toast({ title: t_i18n("Handover removed"), variant: "success" }) },
    );

  return (
    <div
      role="status"
      className="rounded-sm border border-feedback-alert-primary/30 bg-feedback-alert-primary/[0.06] p-3"
      data-testid="deprecated-handovers-notice"
    >
      <div className="flex items-start gap-2">
        <Icon name="triangle-alert" size={16} className="text-feedback-warning-primary mt-0.5 shrink-0" />
        <div className="min-w-0 flex-1 space-y-2">
          <div className="space-y-1">
            <p className="content-base font-medium">
              {t_i18n("{count, plural, one {A handover of this agent is deprecated} other {# handovers of this agent are deprecated}}", { count: deprecated.length })}
            </p>
            <p className="content-compact text-default-secondary">
              {deprecatedHandoversSentence(deprecated, t_i18n, formatList)} {deprecatedHandoversRemedy(deprecated.length, t_i18n)}
            </p>
          </div>
          <ul className="space-y-1">
            {deprecated.map((target) => (
              <li key={target.id} className="flex items-center justify-between gap-3" data-testid="deprecated-handover">
                {target.name ? (
                  <Link
                    to={`/agents/${target.id}`}
                    className="content-base font-medium truncate text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus rounded-sm"
                  >
                    {target.name}
                  </Link>
                ) : (
                  <span className="content-base truncate text-default-secondary">{t_i18n("An agent you cannot open")}</span>
                )}
                {canManage && (
                  <AiDisabledTip>
                    <Button
                      variant="outline"
                      disabled={updateAgent.isPending || aiOff}
                      onClick={() => removeHandover(target.id)}
                    >
                      {t_i18n("Remove handover")}
                    </Button>
                  </AiDisabledTip>
                )}
              </li>
            ))}
          </ul>
        </div>
      </div>
    </div>
  );
}

/**
 * The one-line warning shown where the agent *agentId* is used (chat, the
 * assignment editor, the flow editor): which of its handovers are inactive.
 * It never blocks: the agent and its other handovers run as before. Renders
 * nothing when none is deprecated.
 */
export function DeprecatedHandoversUseNotice({ agentId, className }: { agentId: string | null | undefined; className?: string }) {
  const { t_i18n, intl } = useFormatter();
  const { data: agent } = useAgent(agentId ?? "");
  const deprecated = agentId ? agent?.deprecated_handovers ?? [] : [];
  if (deprecated.length === 0) return null;
  const formatList = (items: string[]) => intl.formatList(items, { type: "conjunction" });
  return (
    <div
      role="status"
      className={cn("flex items-start gap-2 rounded-sm border border-feedback-alert-primary/30 bg-feedback-alert-primary/[0.06] px-3 py-1.5 content-compact", className)}
      data-testid="deprecated-handovers-use-notice"
    >
      <Icon name="triangle-alert" size={16} className="text-feedback-warning-primary shrink-0" />
      <span className="text-default-secondary">{deprecatedHandoversSentence(deprecated, t_i18n, formatList)}</span>
    </div>
  );
}
