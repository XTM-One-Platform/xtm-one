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
 * One work item as a full page, `/tasks/work-items/<id>` (#2471): back, title
 * and state at the top with the actions, everything the item says below on the
 * whole width. The content and the actions are those of
 * `WorkItemDetailDialog`, which host pages still open over their own list.
 *
 * Back returns to the Work Items list with the filters the URL carries (the
 * list writes them into the item's link), or where the opener said
 * (`state: { backTo, backLabel }`). An action that settles the item (done,
 * cancelled, answered, asked, requeued, deleted) goes back too, as closing
 * the dialog did.
 */
import { useCallback } from "react";
import { useLocation, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Card, CardContent } from "@/components/ui/card";
import { DetailPageSkeleton } from "@/components/ui/detail-page-skeleton";
import { EntityPageHeader } from "@/components/ui/entity-page-header";
import { WorkItemCloseDialog } from "@/components/work-items/WorkItemCloseDialog";
import {
  WorkItemActionButtons,
  WorkItemBadges,
  WorkItemSections,
  WorkItemUnavailable,
  hasWorkItemActions,
} from "@/components/work-items/WorkItemDetailDialog";
import { useWorkItemActions } from "@/components/work-items/useWorkItemActions";
import { useWorkItem } from "@/hooks/api/useWorkItemApi";
import { useTick } from "@/hooks/useTick";
import { useFormatter } from "@/i18n";
import { REFETCH_INTERVAL_STANDARD } from "@/lib/constants";
import { workItemsPath } from "@/lib/task-routes";

export default function WorkItemDetail() {
  const { itemId = "" } = useParams<{ itemId: string }>();
  // One item per mount: a link to another item (a blocker) starts afresh.
  return <WorkItemPage key={itemId} itemId={itemId} />;
}

function WorkItemPage({ itemId }: { itemId: string }) {
  useTick(REFETCH_INTERVAL_STANDARD); // keep relative timestamps fresh
  const { t_i18n } = useFormatter();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const opener = useLocation().state as { backTo?: string; backLabel?: string } | null;
  const backTo = opener?.backTo ?? workItemsPath(searchParams);
  const backLabel = opener?.backLabel ?? "Back to Work Items";
  const leave = useCallback(() => navigate(backTo, { replace: true }), [navigate, backTo]);
  const { actionsFor, closing, setClosing, confirmNode } = useWorkItemActions(leave);
  const { data, isLoading, isError } = useWorkItem(itemId);
  // A failed refetch keeps the last data: an item deleted from here is gone.
  const item = isError ? undefined : data;

  if (isLoading) return <DetailPageSkeleton backTo={backTo} backLabel={backLabel} tabs={0} />;

  const actions = item ? actionsFor(item) : {};
  return (
    <div className="space-y-6">
      {confirmNode}
      <EntityPageHeader
        backTo={backTo}
        backLabel={backLabel}
        icon={<Icon name="list-checks" size={24} className="text-accent" aria-hidden />}
        title={item ? item.title : t_i18n("Work item")}
        // A work item's title is a sentence: two lines, and its actions on a row of their own.
        wrapTitle
        stackActions
        badges={item && <WorkItemBadges item={item} />}
        actions={item && hasWorkItemActions(item, actions) ? <WorkItemActionButtons item={item} actions={actions} /> : undefined}
      />
      {item ? (
        <Card>
          <CardContent className="space-y-5 p-6" data-testid="work-item-detail">
            <WorkItemSections item={item} actions={actions} onDone={leave} />
          </CardContent>
        </Card>
      ) : (
        <WorkItemUnavailable />
      )}
      <WorkItemCloseDialog
        item={closing?.item ?? null}
        mode={closing?.mode ?? "done"}
        onOpenChange={(open) => !open && setClosing(null)}
        onCompleted={leave}
      />
    </div>
  );
}
