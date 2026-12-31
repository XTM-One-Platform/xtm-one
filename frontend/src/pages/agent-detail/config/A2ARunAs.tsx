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

/** Who external work runs as, for an agent exposed over inbound A2A.
 *
 * It starts as the agent's owner, and it is stated plainly because a partner
 * submitting work sees exactly what that user sees. On a company-managed agent
 * an administrator may choose another user (#7507); the modules that user has
 * no access to are named here, since a partner's task gets nothing from them.
 *
 * The agent's card URL used to sit here too. It lives on the integration's
 * Config tab now (`A2ACardUrlsCard`), one row per bound agent, so an operator
 * handing a partner their details reads it all off one page. This is the
 * per-agent fact that stays with the agent.
 */

import { useState } from "react";
import { UserCog } from "lucide-react";
import { AiDisabledTip } from "@/components/ui/ai-disabled";
import { Button } from "@/components/ui/button";
import { useA2ARunAsModules, type A2AExposureStatus } from "@/hooks/api/useA2AApi";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useFormatter } from "@/i18n";
import type { UserListItem } from "@/types";
import { A2ARunAsDialog } from "./A2ARunAsDialog";
import { A2ARunAsModuleLines, A2AWarningLine } from "./A2ARunAsModuleLines";
import { a2aUserLabel } from "./a2a-user-label";

export function A2ARunAs({
  agentId,
  exposure,
  users,
}: {
  agentId: string;
  exposure: A2AExposureStatus;
  /** The platform's users, absent for a reader who may not list them. */
  users?: UserListItem[];
}) {
  const { t_i18n } = useFormatter();
  const [choosing, setChoosing] = useState(false);
  const aiOff = useAiActionDisabled();
  const inactive = exposure.run_as_inactive === true;
  // No partner task runs as a deactivated user: what the modules answer says nothing.
  const modules = useA2ARunAsModules(agentId, inactive ? null : exposure.run_as_user_id);

  const runner = a2aUserLabel(users, exposure.run_as_user_id);
  const resetFrom = exposure.run_as_reset_from_user_id;
  const formerRunner = a2aUserLabel(users, resetFrom);

  const identity = () => {
    if (runner) {
      return inactive
        ? t_i18n("External work runs as {user}.", { user: runner })
        : t_i18n("External work runs as {user}: partners see exactly what that user sees.", { user: runner });
    }
    if (exposure.run_as_chosen) {
      return inactive
        ? t_i18n("External work runs as a user an administrator chose.")
        : t_i18n("External work runs as a user an administrator chose: partners see exactly what that user sees.");
    }
    return inactive
      ? t_i18n("External work runs as this agent's owner.")
      : t_i18n("External work runs as this agent's owner: partners see exactly what that user sees.");
  };

  return (
    <div className="space-y-1.5 rounded-sm bg-elevation-hover px-3 py-2.5 content-caption text-default-secondary">
      <div className="flex items-center gap-1.5">
        <UserCog className="h-3.5 w-3.5 shrink-0 text-accent" />
        <p className="min-w-0 flex-1 break-words">
          {identity()}
        </p>
        {exposure.can_choose_run_as && (
          <AiDisabledTip>
            <Button
              variant="ghost"
              size="sm"
              className="shrink-0"
              disabled={aiOff}
              onClick={() => setChoosing(true)}
              aria-label={t_i18n("Change who external work runs as")}
              data-testid="a2a-run-as-change"
            >
              {t_i18n("Change")}
            </Button>
          </AiDisabledTip>
        )}
      </div>
      {inactive && (
        <A2AWarningLine data-testid="a2a-run-as-inactive">
          {exposure.can_choose_run_as
            ? t_i18n("This user is deactivated: partners cannot reach this agent. Choose another user.")
            : t_i18n("This user is deactivated: partners cannot reach this agent.")}
        </A2AWarningLine>
      )}
      {resetFrom && (
        <A2AWarningLine data-testid="a2a-run-as-reset">
          {formerRunner
            ? t_i18n("The chosen user, {user}, was reset when this agent was exposed again. Choose who external work runs as.", { user: formerRunner })
            : t_i18n("The chosen user was reset when this agent was exposed again. Choose who external work runs as.")}
        </A2AWarningLine>
      )}
      <A2ARunAsModuleLines modules={modules.data} failed={modules.isError} />
      {exposure.can_choose_run_as && (
        <A2ARunAsDialog
          agentId={agentId}
          exposure={exposure}
          users={users ?? []}
          open={choosing}
          onOpenChange={setChoosing}
        />
      )}
    </div>
  );
}
