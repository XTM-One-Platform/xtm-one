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
 * "Transfer ownership" of an agent (`POST /agents/{id}/transfer`): the shared
 * `TransferOwnershipDialog`. The agent's automations follow it to the new
 * owner. Before it is sent, the sharing confirmation says what the new owner
 * gains use of (`new_owner_id`, the same preview as the admin owner picker).
 * A reader who gave the agent away without keeping access goes back to the
 * agent list.
 */
import { useState } from "react";
import { useNavigate } from "react-router-dom";

import { useToast } from "@/components/ui/toast";
import { TransferOwnershipDialog, type TransferOwnershipChoice } from "@/components/ui/transfer-ownership-dialog";
import { agentTransferSummary, describeTransferRefusal } from "@/components/ui/transfer-ownership-form";
import { useTransferAgent } from "@/hooks/api/useAgentApi";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useAuth } from "@/hooks/useAuth";
import { useCredentialSharingConfirm } from "@/hooks/useCredentialSharingConfirm";
import { useFormatter } from "@/i18n";

export function TransferAgentDialog({
  agent,
  open,
  onOpenChange,
}: {
  agent: { id: string; name: string };
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const navigate = useNavigate();
  const { isAdmin } = useAuth();
  // `POST /agents/{id}/transfer` sits behind the AI gate: Transfer is visibly unavailable when AI is off.
  const aiOff = useAiActionDisabled();
  const transfer = useTransferAgent(agent.id);
  const [confirmSharingElement, confirmSharing] = useCredentialSharingConfirm();
  const [error, setError] = useState<{ message: string; detail: string | null } | null>(null);

  const submit = async ({ userId, keepAccess }: TransferOwnershipChoice) => {
    if (aiOff) return;
    if (!(await confirmSharing({ entity_type: "agent", entity_id: agent.id, new_owner_id: userId }, { confirmLabel: t_i18n("Transfer") }))) return;
    try {
      const result = await transfer.mutateAsync({ user_id: userId, keep_access: keepAccess });
      const summary = agentTransferSummary(result, agent.name, t_i18n);
      toast({ title: summary.title, description: summary.lines.join(" "), variant: summary.variant });
      setError(null);
      onOpenChange(false);
      if (result.transferred && !keepAccess && !isAdmin) navigate("/agents");
    } catch (err) {
      setError(describeTransferRefusal(err, "agent", t_i18n));
    }
  };

  return (
    <>
      {confirmSharingElement}
      <TransferOwnershipDialog
        open={open}
        onOpenChange={onOpenChange}
        idPrefix="agent"
        aiUnavailable={aiOff}
        title={t_i18n("Transfer agent")}
        description={t_i18n("Give \"{name}\" to another person. They become its owner and its automations follow it.", { name: agent.name })}
        pending={transfer.isPending}
        error={error}
        onReset={() => setError(null)}
        onSubmit={(choice) => void submit(choice)}
      />
    </>
  );
}
