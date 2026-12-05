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
 * The Training planning board (dev-docs/training.md > Planning board): every
 * training job as a card, by stage in lifecycle order or by runner (the GPUs
 * that train it), on the shared Kanban board of the CTEM Cases. Each card is
 * self-contained, as an agent reads it with `get_training_job`: objective,
 * priority, planned start, model and data, runner and GPUs, progress, held-out
 * verdict against the acceptance, and the next action with its reason.
 *
 * A card dragged onto another column runs the job's action (plan.ts > planMove):
 * start, cancel, deliver (with a note), run again, or change a planned job's
 * runner. A refused move says why before any request; the API's refusal is
 * shown the same way.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import { Icon, Textarea } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogBody, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { KanbanBoard } from "@/components/ui/kanban-board";
import { Label } from "@/components/ui/label";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useToast } from "@/components/ui/toast";
import {
  useCancelTrainingJob,
  useDeliverTrainingJob,
  useDuplicateTrainingJob,
  useStartTrainingJob,
  useUpdateTrainingPlan,
} from "@/hooks/api/useTrainingApi";
import { useFormatter } from "@/i18n";
import { HELD_OUT_VERDICT_FACE, HELD_OUT_VERDICT_LABEL, formatScoreDelta } from "@/lib/evaluation-training";
import { cn, formatShortDateTime } from "@/lib/utils";
import type { HeldOutVerdict, TrainingPlanItem } from "@/types";
import {
  PLAN_ACTIONABLE,
  PLAN_NEXT_ACTION_LABEL,
  PLAN_PRIORITY_LABEL,
  PLAN_PRIORITY_VARIANT,
  PLAN_STAGE_LABEL,
  planColumns,
  planMove,
  type PlanBoardBy,
  type PlanMove,
  type PlanRunner,
} from "./plan";

function isVerdict(value: string | null | undefined): value is HeldOutVerdict {
  return !!value && value in HELD_OUT_VERDICT_LABEL;
}

function PlanCard({ item, by }: { item: TrainingPlanItem; by: PlanBoardBy }) {
  const { t_i18n } = useFormatter();
  const percentage = item.progress.percentage;
  const verdict = item.scoring?.verdict;
  const gpus = item.runner?.gpus ?? [];
  const actionable = PLAN_ACTIONABLE.has(item.next_action.kind);
  return (
    <Link
      to={item.path}
      className="flex min-w-0 flex-col gap-1.5 p-2.5 hover:bg-elevation-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
    >
      <TruncatedText text={item.name} className="content-base font-medium" />
      <span className="flex min-w-0 flex-wrap items-center gap-1.5">
        <Badge variant={PLAN_PRIORITY_VARIANT[item.priority]}>{t_i18n(PLAN_PRIORITY_LABEL[item.priority])}</Badge>
        <Badge variant="outline">{item.training.method.toUpperCase()}</Badge>
        {by === "runner" && <Badge variant="secondary">{t_i18n(PLAN_STAGE_LABEL[item.stage])}</Badge>}
      </span>
      {item.objective && <TruncatedText text={item.objective} className="content-caption text-default-secondary" />}
      <TruncatedText text={item.training.base_model} className="font-mono content-caption text-default-primary" />
      <span className="min-w-0 truncate content-caption text-default-secondary">
        {item.data.dataset_name ?? t_i18n("Deleted dataset")}
        {item.data.dataset_version != null && ` v${item.data.dataset_version}`}
        {" · "}
        {t_i18n("{rows} training rows", { rows: item.data.train_rows })}
      </span>
      {by === "stage" && (
        <span className="flex min-w-0 items-center gap-1 content-caption text-default-secondary">
          <Icon name="server" size={16} className="shrink-0" aria-hidden />
          <span className="min-w-0 truncate">
            {item.runner
              ? gpus.length
                ? t_i18n("{runner} · {count} GPU ({names})", {
                    runner: item.runner.name ?? item.runner.id,
                    count: gpus.length,
                    names: [...new Set(gpus.map((g) => g.name).filter(Boolean))].join(", "),
                  })
                : (item.runner.name ?? item.runner.id)
              : t_i18n("No runner")}
          </span>
          {item.runner && !item.runner.online && <Badge variant="warning">{t_i18n("Offline")}</Badge>}
        </span>
      )}
      {item.planned_start_at && item.stage === "planned" && (
        <span className="flex items-center gap-1 content-caption text-default-secondary">
          <Icon name="calendar" size={16} className="shrink-0" aria-hidden />
          {t_i18n("Planned for {date}", { date: formatShortDateTime(item.planned_start_at) })}
        </span>
      )}
      {(item.stage === "training" || item.stage === "queued") && (
        <span className="flex flex-col gap-1">
          <span className="h-1.5 w-full overflow-hidden rounded-full bg-elevation-highlight" aria-hidden>
            <span className="block h-full bg-accent transition-[width]" style={{ width: `${Math.min(100, Math.max(0, percentage ?? 0))}%` }} />
          </span>
          {item.progress.total_steps ? (
            <span className="content-caption tabular-nums text-default-secondary">
              {t_i18n("Step {step} of {total}", { step: item.progress.step ?? 0, total: item.progress.total_steps })}
            </span>
          ) : null}
        </span>
      )}
      {isVerdict(verdict) && (
        <span className="flex items-center gap-1 content-caption" data-testid="training-plan-verdict">
          <span aria-hidden>{HELD_OUT_VERDICT_FACE[verdict]}</span>
          <span>{t_i18n(HELD_OUT_VERDICT_LABEL[verdict])}</span>
          <span className="tabular-nums text-default-secondary">{formatScoreDelta(item.scoring?.mean_delta)}</span>
          {item.accepted === false && <Badge variant="warning">{t_i18n("Below acceptance")}</Badge>}
        </span>
      )}
      {item.stage === "delivered" && item.delivery_note && (
        <TruncatedText text={item.delivery_note} className="content-caption text-default-secondary" />
      )}
      {item.next_action.kind !== "none" && (
        <span
          className={cn(
            "flex min-w-0 items-center gap-1 content-caption",
            actionable ? "text-feedback-warning-primary" : "text-default-secondary",
          )}
          title={item.next_action.reason}
          data-testid="training-plan-next-action"
        >
          <Icon name={actionable ? "arrow-right" : "clock"} size={16} className="shrink-0" aria-hidden />
          <span className="min-w-0 truncate">{t_i18n(PLAN_NEXT_ACTION_LABEL[item.next_action.kind])}</span>
        </span>
      )}
    </Link>
  );
}

export function DeliverDialog({ item, onClose }: { item: TrainingPlanItem | null; onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const deliver = useDeliverTrainingJob();
  const [note, setNote] = useState("");
  const close = () => {
    setNote("");
    onClose();
  };
  const submit = () => {
    if (!item) return;
    deliver.mutate(
      { id: item.id, note: note.trim() },
      {
        onSuccess: () => {
          toast({ title: t_i18n("Training job delivered"), variant: "success" });
          close();
        },
        onError: (err) => toast({ title: t_i18n("Move refused"), description: err.message, variant: "error" }),
      },
    );
  };
  return (
    <Dialog open={!!item} onOpenChange={(open) => !open && close()}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>{t_i18n("Deliver {name}", { name: item?.name ?? "" })}</DialogTitle>
        </DialogHeader>
        <DialogBody className="space-y-2">
          <Label htmlFor="training-delivery-note">{t_i18n("Delivery note")}</Label>
          <Textarea
            id="training-delivery-note"
            aria-label={t_i18n("Delivery note")}
            rows={4}
            value={note}
            onChange={(e) => setNote(e.target.value)}
            placeholder={t_i18n("Where the adapter is served, or what was decided")}
          />
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" onClick={close}>
            {t_i18n("Cancel")}
          </Button>
          <Button onClick={submit} disabled={deliver.isPending}>
            {t_i18n("Deliver")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

interface TrainingPlanKanbanProps {
  items: TrainingPlanItem[];
  by: PlanBoardBy;
  runners: PlanRunner[];
}

export function TrainingPlanKanban({ items, by, runners }: TrainingPlanKanbanProps) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const start = useStartTrainingJob();
  const cancel = useCancelTrainingJob();
  const duplicate = useDuplicateTrainingJob();
  const update = useUpdateTrainingPlan();
  const [delivering, setDelivering] = useState<TrainingPlanItem | null>(null);

  const refused = (description: string) => toast({ title: t_i18n("Move refused"), description, variant: "error" });
  const onError = (err: Error) => refused(err.message);

  const run = (item: TrainingPlanItem, move: PlanMove) => {
    switch (move.kind) {
      case "start":
        start.mutate(item.id, { onSuccess: () => toast({ title: t_i18n("Job sent to the runner"), variant: "success" }), onError });
        return;
      case "cancel":
        cancel.mutate(item.id, { onError });
        return;
      case "deliver":
        setDelivering(item);
        return;
      case "run_again":
        duplicate.mutate(item.id, {
          onSuccess: () => toast({ title: t_i18n("A copy of the job was planned"), variant: "success" }),
          onError,
        });
        return;
      case "change_runner":
        update.mutate({ id: item.id, runner_id: move.runnerId }, { onError });
        return;
    }
  };

  const onMove = (item: TrainingPlanItem, target: string) => {
    const decision = planMove(by, item, target);
    if ("refused" in decision) refused(t_i18n(decision.refused));
    else run(item, decision.move);
  };

  return (
    <>
      <KanbanBoard
        testId="training-plan-kanban"
        cardTestId="training-plan-kanban-card"
        boardAttributes={{ "data-columns-by": by }}
        cardAttributes={(item) => ({ "data-job": item.id, "data-stage": item.stage })}
        emptyLabel={t_i18n("No training job")}
        getId={(item) => item.id}
        onMove={onMove}
        canDrag={(item) => by === "stage" || item.stage === "planned"}
        columns={planColumns(by, items, runners).map((column) => ({
          key: column.key,
          label: column.translate ? t_i18n(column.label) : column.label,
          items: column.items,
        }))}
        renderCard={(item) => <PlanCard item={item} by={by} />}
      />
      <DeliverDialog item={delivering} onClose={() => setDelivering(null)} />
    </>
  );
}
