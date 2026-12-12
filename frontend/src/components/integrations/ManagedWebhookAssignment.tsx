// SPDX-License-Identifier: Apache-2.0

/**
 * The assignment a per-assignment GitHub webhook feeds, as a managed webhook row names it (UX round 1 B3 on #5214):
 * its name linked to the assignment page; a deleted assignment keeps a named state that says what to do, the row's
 * Remove where the viewer may remove the webhook, an integration manager otherwise.
 */
import { Link } from "react-router-dom";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { useAssignment } from "@/hooks/api/useAssignmentApi";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";

export function ManagedWebhookAssignment({ id, canRemove = false }: { id: string; canRemove?: boolean }) {
  const { t_i18n } = useFormatter();
  const { data, isError } = useAssignment(id, { notFoundIsOrdinary: true });
  if (isError) {
    const fix = canRemove
      ? t_i18n("The assignment this webhook fed was deleted: remove the webhook.")
      : t_i18n("The assignment this webhook fed was deleted: an integration manager can remove the webhook.");
    return (
      <Tip content={fix}>
        <span
          tabIndex={0}
          className={cn("min-w-0 max-w-[25%] shrink truncate text-feedback-error-primary", TIP_WRAP_FOCUS_RING)}
          data-testid="managed-webhook-assignment-deleted"
        >
          {t_i18n("Deleted assignment")}
        </span>
      </Tip>
    );
  }
  if (!data?.name) return null;
  return (
    <Tip content={data.name}>
      <Link
        to={`/agents/assignments/${id}`}
        className={cn("min-w-0 max-w-[25%] shrink truncate text-default-primary underline-offset-4 hover:underline", TIP_WRAP_FOCUS_RING)}
        data-testid="managed-webhook-assignment"
      >
        {data.name}
      </Link>
    </Tip>
  );
}
