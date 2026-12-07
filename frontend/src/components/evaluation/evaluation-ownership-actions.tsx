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
 * Share, make company-managed and transfer an evaluation, a dataset or a
 * training job: the Share and Transfer buttons of their detail pages, with the
 * shared `EntityShareDialog` and `TransferOwnershipDialog`.
 *
 * The Evaluation module is open to administrators only, so sharing decides
 * whose lists show the entity (the list routes read the three tiers, `scope=all`
 * every row), and the new owner of a transfer must be an active administrator
 * (the server refuses anyone else, 422, and an evaluation whose agents the new
 * owner cannot see). Only the sharing fields travel to the entity's own update
 * route. Contract: `dev-docs/reference/evaluations.md` §3, Sharing and ownership.
 */
import { useState } from "react";
import { Icon } from "@filigran/design-system";

import { AiDisabledTip } from "@/components/ui/ai-disabled";
import { Button } from "@/components/ui/button";
import { CompanyManagedBadge } from "@/components/ui/company-managed-badge";
import { InfoLabel } from "@/components/ui/info-tip";
import { SharedBadge } from "@/components/ui/shared-badge";
import { EntityShareDialog, type ShareableEntity } from "@/components/ui/entity-share-dialog";
import { Tip } from "@/components/ui/tooltip";
import { useToast } from "@/components/ui/toast";
import { TransferOwnershipDialog, type TransferOwnershipChoice } from "@/components/ui/transfer-ownership-dialog";
import { describeTransferRefusal, ownerTransferSummary, type TransferRefusal } from "@/components/ui/transfer-ownership-form";
import {
  useShareEvaluationModuleEntity,
  useTransferEvaluationModuleEntity,
  type EvaluationModuleKind,
} from "@/hooks/api/useEvaluationApi";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { absoluteUrl } from "@/lib/base-path";
import { isEntityShared } from "@/lib/entity-permissions";

/** What the buttons read of the entity. */
export interface EvaluationModuleEntity {
  id: string;
  name: string;
  user_id: string | null;
  is_company_managed: boolean;
  shared_group_ids: string[] | null;
  shared_group_permissions?: Record<string, string> | null;
  shared_user_ids?: string[] | null;
  shared_user_permissions?: Record<string, string> | null;
  access_restricted?: boolean;
  can_manage?: boolean;
  can_transfer?: boolean;
}

/** The two tiers, said for an entity every administrator may edit anyway. @i18n-keys */
const PERMISSION_LABELS = {
  read_only: "Can view",
  config: "Can edit",
} as const;

/** @i18n-keys */
const PERMISSION_DESCRIPTIONS = {
  read_only: "In their lists, to read and run",
  config: "In their lists, to maintain",
} as const;

/** Each kind's words. Catalog keys. @i18n-keys */
const KIND = {
  evaluation: {
    share: "Share evaluation",
    company: "Company-managed evaluation",
    transfer: "Transfer evaluation",
    transferDescription:
      "Give \"{name}\" to another administrator. Its runs then act as them: they must see every agent and flow it evaluates.",
  },
  dataset: {
    share: "Share dataset",
    company: "Company-managed dataset",
    transfer: "Transfer dataset",
    transferDescription: "Give \"{name}\" to another administrator. Its entries, versions and links stay as they are.",
  },
  training_job: {
    share: "Share training job",
    company: "Company-managed training job",
    transfer: "Transfer training job",
    transferDescription: "Give \"{name}\" to another administrator, whatever its status. Its runner and plan stay as they are.",
  },
} as const;

/** Each kind's page: the address the Share dialog copies. */
const PAGE: Record<EvaluationModuleKind, (id: string) => string> = {
  evaluation: (id) => `/evaluations/${id}`,
  dataset: (id) => `/evaluations/datasets/${id}`,
  training_job: (id) => `/evaluations/training/jobs/${id}`,
};

/** The dialog reads `[]` and `null`, never a missing field. */
function shareable(entity: EvaluationModuleEntity): ShareableEntity {
  return {
    is_company_managed: entity.is_company_managed,
    access_restricted: !!entity.access_restricted,
    shared_group_ids: entity.shared_group_ids ?? [],
    shared_group_permissions: entity.shared_group_permissions ?? null,
    shared_user_ids: entity.shared_user_ids ?? null,
    shared_user_permissions: entity.shared_user_permissions ?? null,
    // The module's pages open for administrators only, who manage every row.
    can_manage: entity.can_manage ?? true,
  };
}

/** Company-managed, or shared with the reader by someone else: the header badges. */
export function EvaluationOwnershipBadges({ entity }: { entity: EvaluationModuleEntity }) {
  const { t_i18n } = useFormatter();
  const { user } = useAuth();
  // The badges swallow a Tip's trigger props: InfoLabel is the trigger.
  if (entity.is_company_managed) {
    return (
      <InfoLabel className="inline-flex" content={t_i18n("Company-managed: in every administrator's lists.")}>
        <CompanyManagedBadge />
      </InfoLabel>
    );
  }
  if (isEntityShared(entity, user?.id)) {
    return (
      <InfoLabel className="inline-flex" content={t_i18n("Shared with you by its owner, directly or through a group.")}>
        <SharedBadge />
      </InfoLabel>
    );
  }
  return null;
}

export function EvaluationOwnershipActions({ kind, entity }: { kind: EvaluationModuleKind; entity: EvaluationModuleEntity }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  // Every transfer, and the evaluation and dataset updates, sit behind the AI gate.
  const aiOff = useAiActionDisabled();
  const shareNeedsAi = kind !== "training_job";
  const words = KIND[kind];
  const share = useShareEvaluationModuleEntity(kind, entity.id);
  const transfer = useTransferEvaluationModuleEntity(kind, entity.id);
  const [shareOpen, setShareOpen] = useState(false);
  const [transferOpen, setTransferOpen] = useState(false);
  const [error, setError] = useState<TransferRefusal | null>(null);

  const submitTransfer = async ({ userId, keepAccess }: TransferOwnershipChoice) => {
    if (aiOff) return;
    try {
      const result = await transfer.mutateAsync({ user_id: userId, keep_access: keepAccess });
      const summary = ownerTransferSummary(result, entity.name, t_i18n);
      toast({ title: summary.title, description: summary.lines.join(" "), variant: summary.variant });
      setError(null);
      setTransferOpen(false);
    } catch (err) {
      setError(describeTransferRefusal(err, kind, t_i18n));
    }
  };

  return (
    <>
      <AiDisabledTip wrap={shareNeedsAi && aiOff}>
        <Tip content={t_i18n("Share it with people and groups, or make it company-managed.")} wrap={!(shareNeedsAi && aiOff)}>
          <Button
            variant="outline"
            size="sm"
            className="h-8 gap-1.5"
            onClick={() => setShareOpen(true)}
            disabled={shareNeedsAi && aiOff}
            data-testid={`${kind}.share.open`}
          >
            <Icon name="share-2" size={16} aria-hidden /> {t_i18n("Share")}
          </Button>
        </Tip>
      </AiDisabledTip>
      {entity.can_transfer && (
        <Tip content={t_i18n(words.transfer)}>
          <Button
            variant="outline"
            size="sm"
            className="h-8 w-8 p-0"
            aria-label={t_i18n(words.transfer)}
            onClick={() => setTransferOpen(true)}
            data-testid={`${kind}.transfer.open`}
          >
            <Icon name="arrow-right-left" size={16} aria-hidden />
          </Button>
        </Tip>
      )}

      <EntityShareDialog
        entity={shareable(entity)}
        open={shareOpen}
        onOpenChange={setShareOpen}
        title={t_i18n(words.share)}
        description={t_i18n(
          "The Evaluation module is open to administrators only. Sharing puts it in the lists of the people and groups you pick; company-managed puts it in every administrator's lists. Any administrator can still open and edit it.",
        )}
        entityType={kind}
        permissionLabels={PERMISSION_LABELS}
        permissionDescriptions={PERMISSION_DESCRIPTIONS}
        companyLabel={t_i18n(words.company)}
        link={absoluteUrl(PAGE[kind](entity.id))}
        save={(payload) => share.mutateAsync(payload)}
        saving={share.isPending}
        testId={`${kind}.share.dialog`}
        adminOnly
      />

      {transferOpen && (
        <TransferOwnershipDialog
          open={transferOpen}
          onOpenChange={setTransferOpen}
          idPrefix={kind}
          aiUnavailable={aiOff}
          adminOnly
          title={t_i18n(words.transfer)}
          description={t_i18n(words.transferDescription, { name: entity.name })}
          pending={transfer.isPending}
          error={error}
          onReset={() => setError(null)}
          onSubmit={(choice) => void submitTransfer(choice)}
        />
      )}
    </>
  );
}
