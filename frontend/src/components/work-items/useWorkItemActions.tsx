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
 * What a reader may do with a work item, with its confirmations and toasts,
 * the same from a row of the list, the detail dialog and the full page.
 * *onGone* runs once an item was deleted or put back in the queue: the view
 * that shows it alone leaves it. Closing by hand goes through `closing`,
 * which the caller hands to `WorkItemCloseDialog`.
 */
import { useCallback, useState } from "react";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { useToast } from "@/components/ui/toast";
import type { WorkItemCloseMode } from "@/components/work-items/WorkItemCloseDialog";
import type { WorkItemActions } from "@/components/work-items/WorkItemDetailDialog";
import { useDeleteWorkItem, useRequeueWorkItem } from "@/hooks/api/useWorkItemApi";
import { useAuth } from "@/hooks/useAuth";
import { useFormatter } from "@/i18n";
import { REQUEUE_EFFECT } from "@/lib/work-item-effects";
import type { WorkItem } from "@/types";

/** A scheduled item that has not settled: cancelled, never deleted. */
function isLiveScheduled(item: WorkItem): boolean {
  return !!item.scheduled && ["open", "claimed", "in_progress"].includes(item.status);
}

export function useWorkItemActions(onGone: (item: WorkItem) => void) {
  const { isAdmin } = useAuth();
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const del = useDeleteWorkItem();
  const requeue = useRequeueWorkItem();
  const [confirmNode, confirm] = useConfirm();
  const [closing, setClosing] = useState<{ item: WorkItem; mode: WorkItemCloseMode } | null>(null);

  const canManage = useCallback(
    (item: WorkItem) => !item.is_company_managed || isAdmin,
    [isAdmin],
  );
  const canDelete = useCallback(
    (item: WorkItem) => canManage(item) && !isLiveScheduled(item),
    [canManage],
  );

  const handleRequeue = useCallback(async (item: WorkItem) => {
    try {
      await requeue.mutateAsync(item.id);
      onGone(item);
      toast({ title: t_i18n("Work item put back in the queue"), description: t_i18n(REQUEUE_EFFECT), variant: "success" });
    } catch (e) {
      toast({
        title: t_i18n("Failed to update work item"),
        description: e instanceof Error ? e.message : undefined,
        variant: "error",
      });
    }
  }, [requeue, onGone, toast, t_i18n]);

  const handleDelete = useCallback(async (item: WorkItem) => {
    const ok = await confirm({
      title: "Delete this work item?",
      description: "It is removed for good, with its result and payload. To stop it and keep its trail, cancel it instead.",
      confirmLabel: "Delete",
      variant: "danger",
    });
    if (!ok) return;
    try {
      await del.mutateAsync(item.id);
      onGone(item);
      toast({ title: t_i18n("Work item deleted"), variant: "success" });
    } catch {
      toast({ title: t_i18n("Failed to delete work item"), variant: "error" });
    }
  }, [confirm, del, onGone, toast, t_i18n]);

  const actionsFor = useCallback((item: WorkItem): WorkItemActions => {
    if (!canManage(item)) return {};
    return {
      close: (target, mode) => setClosing({ item: target, mode }),
      requeue: handleRequeue,
      remove: canDelete(item) ? handleDelete : undefined,
      answer: true,
      busy: requeue.isPending || del.isPending,
    };
  }, [canManage, canDelete, handleRequeue, handleDelete, requeue.isPending, del.isPending]);

  return { actionsFor, canManage, canDelete, closing, setClosing, confirm, confirmNode };
}
