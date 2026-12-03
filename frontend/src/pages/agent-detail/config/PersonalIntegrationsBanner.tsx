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

import { useMemo } from "react";
import { RotateCcw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { Switch } from "@/components/ui/switch";
import { resolvesPerUser } from "@/lib/utils";
import { INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { useFormatter } from "@/i18n";
import type { Agent, Integration } from "@/types";
import {
  bannerPersonalIntegrations,
  withheldAmong,
  type IntegrationWithholding,
  type PersonalIntegration,
} from "./personal-integrations";

type Props = {
  agent: Pick<Agent, "user_id" | "owner_name" | "integration_bindings"> & {
    integration_withholding?: IntegrationWithholding | null;
    shared_personal_integrations?: PersonalIntegration[] | null;
  };
  integrations?: Integration[];
  sharedGroupIds: string[] | null;
  sharedUserIds?: string[] | null;
  currentUserId?: string;
  disabled?: boolean;
  /** Withhold exactly these integration ids; `[]` lends them all. */
  onWithhold?: (integrationIds: string[]) => void;
  onMakeBindingsPerUser?: (integrationIds: string[]) => void;
};

/**
 * What the people an agent is shared with get from its owner's personal
 * integrations: sharing the agent lends each one, on every path (chats, runs,
 * flows, channels), unless the owner withholds it. One switch per
 * integration: anyone who may edit the agent can withhold one, only its
 * owner can lend one again.
 */
export function PersonalIntegrationsBanner({
  agent,
  integrations,
  sharedGroupIds,
  sharedUserIds = null,
  currentUserId,
  disabled,
  onWithhold,
  onMakeBindingsPerUser,
}: Props) {
  const { t_i18n } = useFormatter();
  const personal = useMemo(
    () =>
      bannerPersonalIntegrations(
        agent.integration_bindings,
        integrations,
        sharedGroupIds,
        sharedUserIds,
        agent.shared_personal_integrations,
      ),
    [agent.integration_bindings, integrations, sharedGroupIds, sharedUserIds, agent.shared_personal_integrations],
  );
  if (personal.length === 0) return null;

  const ids = personal.map((i) => i.id);
  const withheld = withheldAmong(agent.integration_withholding, ids);
  const isOwner = !!currentUserId && currentUserId === agent.user_id;
  const label = (i: PersonalIntegration) =>
    resolvesPerUser(i.provider) ? (INTEGRATION_PROVIDER_NAMES[i.provider] ?? i.name) : i.name;
  const perUserConvertible = personal.filter((i) => resolvesPerUser(i.provider));
  // From everything the agent withholds, listed here or not: only *id* changes.
  const allWithheld = agent.integration_withholding?.integration_ids ?? [];
  const toggle = (id: string, lend: boolean) => {
    const next = lend ? allWithheld.filter((w) => w !== id) : [...new Set([...allWithheld, id])];
    onWithhold?.(next);
  };

  return (
    <div className="rounded-sm border border-elevation-subtle p-3 space-y-2" data-testid="personal-integrations-lent">
      <div className="space-y-1">
        <p className="content-base font-medium">{t_i18n("Lent to the people this agent is shared with")}</p>
        <p className="text-[11px] text-default-secondary">
          {isOwner
            ? t_i18n("They act with your account everywhere the agent runs: chats, assignments, flows and channels. Turn one off to withhold it.")
            : t_i18n("They act with {owner}'s account everywhere the agent runs: chats, assignments, flows and channels. Turn one off to withhold it; only {owner} can lend it again.", {
                owner: agent.owner_name ?? t_i18n("the owner"),
              })}
        </p>
      </div>
      <ul>
        {personal.map((integ) => {
          const lent = !withheld.has(integ.id);
          return (
            <li key={integ.id} className="flex items-center gap-2 py-1.5" data-testid="personal-integration-row">
              <ProviderLogo provider={integ.provider} className="h-4 w-4 shrink-0" />
              <span className="min-w-0 flex-1 truncate content-compact">
                {label(integ)}
                <span className="text-default-secondary">
                  {" - "}
                  {lent
                    ? resolvesPerUser(integ.provider)
                      ? t_i18n("lent")
                      : t_i18n("lent, no per-user form")
                    : t_i18n("withheld: they use their own")}
                </span>
              </span>
              <Switch
                aria-label={t_i18n("Lend {name} through this agent", { name: label(integ) })}
                checked={lent}
                disabled={disabled || !onWithhold || (!lent && !isOwner)}
                onCheckedChange={(next) => toggle(integ.id, next)}
              />
            </li>
          );
        })}
      </ul>
      {perUserConvertible.length > 0 && onMakeBindingsPerUser && (
        <div className="space-y-1">
          <Button
            variant="outline"
            size="sm"
            className="h-7 content-compact gap-1.5"
            disabled={disabled}
            onClick={() => onMakeBindingsPerUser(perUserConvertible.map((i) => i.id))}
          >
            <RotateCcw className="h-3 w-3" />
            {t_i18n("Switch to per-user")}
          </Button>
          <p className="text-[11px] text-default-secondary">
            {t_i18n("Each person then uses their own account of the same provider, on every path. A person with none gets none of its tools.")}
          </p>
        </div>
      )}
    </div>
  );
}
