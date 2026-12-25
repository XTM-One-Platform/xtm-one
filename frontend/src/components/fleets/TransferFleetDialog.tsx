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
 * "Transfer ownership" of a fleet (`POST /fleets/{id}/transfer`): the shared
 * `TransferOwnershipDialog` plus one field of the fleet's own, whether the
 * member agents its owner owns move with it (on by default). A member someone
 * else owns stays with them; the toast names it, and says when the new owner
 * cannot open the fleet's workspace. Once a person is picked, the dialog shows
 * what the transfer would stop (`FleetTransferImpact`), and Transfer waits for
 * that answer; a check that fails for another reason than a refusal says so and
 * does not hold the transfer back. Before it is sent, the sharing
 * confirmation previews the owner change of every agent that moves (the home
 * members the fleet's owner owns), as the agent's own transfer does. A reader
 * who gave the fleet away without keeping access goes back to the fleet list.
 */
import { useState } from "react";
import { useNavigate } from "react-router-dom";

import { SettingsSwitchField } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { TransferOwnershipDialog, type TransferOwnershipChoice } from "@/components/ui/transfer-ownership-dialog";
import { describeTransferRefusal, fleetTransferSummary } from "@/components/ui/transfer-ownership-form";
import { useAgents } from "@/hooks/api/useAgentApi";
import { useFleetMembers, useFleetTransferCheck, useTransferFleet, type Fleet } from "@/hooks/api/useFleetApi";
import { useAuth } from "@/hooks/useAuth";
import { useCredentialSharingConfirm } from "@/hooks/useCredentialSharingConfirm";
import { useFormatter } from "@/i18n";

import { FleetTransferImpact, isTransferRefusal } from "./FleetTransferImpact";

export function TransferFleetDialog({
  fleet,
  open,
  onOpenChange,
}: {
  fleet: Fleet;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const navigate = useNavigate();
  const { isAdmin } = useAuth();
  const transfer = useTransferFleet(fleet.id);
  const [confirmSharingElement, confirmSharing] = useCredentialSharingConfirm();
  // The same cache entries as the fleet page: the agents that move are the home members its owner owns.
  const { data: members, isError: membersFailed } = useFleetMembers(fleet.id);
  const { data: agents, isError: agentsFailed } = useAgents({ scope: "all" });
  const [includeAgents, setIncludeAgents] = useState(true);
  const [newOwnerId, setNewOwnerId] = useState<string | null>(null);
  const check = useFleetTransferCheck(fleet.id, newOwnerId, includeAgents);
  const [error, setError] = useState<{ message: string; detail: string | null } | null>(null);

  const submit = async ({ userId, keepAccess }: TransferOwnershipChoice) => {
    // The agents that move are previewed before they are sent: never send them unpreviewed.
    if (includeAgents && (members === undefined || agents === undefined)) {
      setError({
        message:
          membersFailed || agentsFailed
            ? t_i18n("The fleet's agents could not be loaded, so the ones that move cannot be checked. Try again, or switch off moving them.")
            : t_i18n("The fleet's agents are still loading. Try again in a moment."),
        detail: null,
      });
      return;
    }
    const ownerOf = new Map((agents ?? []).map((a) => [a.id, a]));
    const moving = includeAgents
      ? (members ?? [])
          .filter((m) => m.role === "member" && m.agent_id)
          .map((m) => ownerOf.get(m.agent_id as string))
          .filter((a): a is NonNullable<typeof a> => !!a && a.user_id === fleet.user_id && !a.is_company_managed)
      : [];
    if (
      moving.length > 0 &&
      !(await confirmSharing(
        moving.map((a) => ({ entity_type: "agent", entity_id: a.id, new_owner_id: userId })),
        { confirmLabel: t_i18n("Transfer") },
      ))
    ) {
      return;
    }
    try {
      const result = await transfer.mutateAsync({ user_id: userId, keep_access: keepAccess, include_agents: includeAgents });
      const summary = fleetTransferSummary(result, keepAccess, t_i18n);
      toast({ title: summary.title, description: summary.lines.join(" "), variant: summary.variant });
      setIncludeAgents(true);
      setError(null);
      onOpenChange(false);
      if (result.transferred && !keepAccess && !isAdmin) navigate("/fleets");
    } catch (err) {
      setError(describeTransferRefusal(err, "fleet", t_i18n));
    }
  };

  return (
    <>
      {confirmSharingElement}
      <TransferOwnershipDialog
        open={open}
        onOpenChange={(next) => {
          if (!next) setIncludeAgents(true);
          onOpenChange(next);
        }}
        idPrefix="fleet"
        title={t_i18n("Transfer fleet")}
        description={t_i18n("Give \"{name}\" to another person. They become its owner; its workspace is not moved.", { name: fleet.name })}
        pending={transfer.isPending}
        error={error}
        onReset={() => setError(null)}
        onSubmit={(choice) => void submit(choice)}
        onPersonChange={setNewOwnerId}
        blocked={check.isLoading || isTransferRefusal(check.error)}
        review={
          newOwnerId !== null && (
            <FleetTransferImpact
              check={check.data}
              error={check.error}
              checking={check.isFetching}
              onCheckAgain={() => void check.refetch()}
            />
          )
        }
      >
        <SettingsSwitchField
          id="fleet-transfer-agents"
          label={t_i18n("Transfer its agents too")}
          helper={t_i18n("The member agents of the fleet's owner move with it, with their automations.")}
          info={t_i18n("On: every member agent the fleet's owner owns gets the new owner, and its automations follow. Off: the agents stay with their owner and the new owner may not be able to edit them. A member someone else owns always stays with them.")}
          checked={includeAgents}
          onCheckedChange={(checked) => {
            setError(null);
            setIncludeAgents(checked);
          }}
        />
      </TransferOwnershipDialog>
    </>
  );
}
