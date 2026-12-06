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
 * A training job's plan on its page (dev-docs/training.md > Planning board):
 * its stage on the board, objective, priority, planned start, acceptance, the
 * next action and why, and its delivery. The plan is edited here until the job
 * is delivered; a job in review is delivered here, with a note.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import { Icon, Textarea } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Dialog, DialogBody, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { useToast } from "@/components/ui/toast";
import { useTrainingPlanItem, useUpdateTrainingPlan } from "@/hooks/api/useTrainingApi";
import { useFormatter } from "@/i18n";
import { HELD_OUT_VERDICT_LABEL } from "@/lib/evaluation-training";
import { formatShortDateTime } from "@/lib/utils";
import type { TrainingPlanItem, TrainingPriority } from "@/types";
import { DeliverDialog } from "./TrainingPlanKanban";
import {
  PLAN_ACCEPTANCE_OPTIONS,
  PLAN_NEXT_ACTION_LABEL,
  PLAN_PRIORITIES,
  PLAN_PRIORITY_LABEL,
  PLAN_PRIORITY_VARIANT,
  PLAN_STAGE_LABEL,
  plannedStartIso,
  plannedStartLocal,
  type PlanAcceptanceOption,
} from "./plan";

function EditPlanDialog({ item, open, onOpenChange }: { item: TrainingPlanItem; open: boolean; onOpenChange: (open: boolean) => void }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const update = useUpdateTrainingPlan();
  const [objective, setObjective] = useState(item.objective ?? "");
  const [priority, setPriority] = useState<TrainingPriority>(item.priority);
  const [plannedStart, setPlannedStart] = useState(plannedStartLocal(item.planned_start_at));
  const [acceptance, setAcceptance] = useState<PlanAcceptanceOption>(item.acceptance_verdict ?? "any");

  const save = () =>
    update.mutate(
      {
        id: item.id,
        objective: objective.trim() || null,
        priority,
        planned_start_at: plannedStartIso(plannedStart),
        acceptance_verdict: acceptance === "any" ? null : acceptance,
      },
      {
        onSuccess: () => {
          toast({ title: t_i18n("Plan saved"), variant: "success" });
          onOpenChange(false);
        },
        onError: (err) => toast({ title: err.message, variant: "error" }),
      },
    );

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>{t_i18n("Edit the plan")}</DialogTitle>
        </DialogHeader>
        <DialogBody className="space-y-3">
          <div className="space-y-1.5">
            <Label htmlFor="training-plan-objective">{t_i18n("Objective")}</Label>
            <Textarea id="training-plan-objective" aria-label={t_i18n("Objective")} rows={3} value={objective} onChange={(e) => setObjective(e.target.value)} />
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label>{t_i18n("Priority")}</Label>
              <Select value={priority} onValueChange={(v) => setPriority(v as TrainingPriority)}>
                <SelectTrigger className="w-full" aria-label={t_i18n("Priority")}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {PLAN_PRIORITIES.map((p) => (
                    <SelectItem key={p} value={p}>
                      {t_i18n(PLAN_PRIORITY_LABEL[p])}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="training-plan-start">{t_i18n("Planned start (optional)")}</Label>
              <Input
                id="training-plan-start"
                aria-label={t_i18n("Planned start (optional)")}
                type="datetime-local"
                value={plannedStart}
                onChange={(e) => setPlannedStart(e.target.value)}
                disabled={item.stage !== "planned"}
              />
            </div>
          </div>
          <div className="space-y-1.5">
            <Label>{t_i18n("Delivered when")}</Label>
            <Select value={acceptance} onValueChange={(v) => setAcceptance(v as PlanAcceptanceOption)}>
              <SelectTrigger className="w-full" aria-label={t_i18n("Delivered when")}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {PLAN_ACCEPTANCE_OPTIONS.map((option) => (
                  <SelectItem key={option} value={option}>
                    {option === "any"
                      ? t_i18n("The training completes")
                      : t_i18n("Held-out verdict at least: {verdict}", { verdict: t_i18n(HELD_OUT_VERDICT_LABEL[option]) })}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            {t_i18n("Cancel")}
          </Button>
          <Button onClick={save} disabled={update.isPending}>
            {t_i18n("Save")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function TrainingPlanCard({ jobId }: { jobId: string }) {
  const { t_i18n } = useFormatter();
  const { data: item } = useTrainingPlanItem(jobId);
  const [editing, setEditing] = useState(false);
  const [delivering, setDelivering] = useState<TrainingPlanItem | null>(null);
  if (!item) return null;
  const delivered = item.stage === "delivered";
  return (
    <Card data-testid="training-plan-card">
      <CardHeader className="flex flex-row items-center justify-between gap-2 pb-2">
        <CardTitle className="flex items-center gap-2 content-base">
          {t_i18n("Plan")}
          <Badge variant="secondary">{t_i18n(PLAN_STAGE_LABEL[item.stage])}</Badge>
          <Badge variant={PLAN_PRIORITY_VARIANT[item.priority]}>{t_i18n(PLAN_PRIORITY_LABEL[item.priority])}</Badge>
        </CardTitle>
        <div className="flex items-center gap-2">
          <Button size="sm" variant="ghost" className="gap-1.5" asChild>
            <Link to="/evaluations/training/planning">
              <Icon name="columns-3" size={16} aria-hidden /> {t_i18n("Planning board")}
            </Link>
          </Button>
          {!delivered && (
            <Button size="sm" variant="outline" className="gap-1.5" onClick={() => setEditing(true)}>
              <Icon name="pencil" size={16} aria-hidden /> {t_i18n("Edit the plan")}
            </Button>
          )}
          {item.stage === "review" && (
            <Button size="sm" className="gap-1.5" onClick={() => setDelivering(item)}>
              <Icon name="package-check" size={16} aria-hidden /> {t_i18n("Deliver")}
            </Button>
          )}
        </div>
      </CardHeader>
      <CardContent className="space-y-2 content-compact">
        {item.objective && <p className="whitespace-pre-wrap text-default-primary">{item.objective}</p>}
        <dl className="grid gap-x-4 gap-y-1 sm:grid-cols-[max-content_minmax(0,1fr)]">
          <dt className="text-default-secondary">{t_i18n("Planned start")}</dt>
          <dd>{item.planned_start_at ? formatShortDateTime(item.planned_start_at) : t_i18n("As soon as its runner is free")}</dd>
          <dt className="text-default-secondary">{t_i18n("Delivered when")}</dt>
          <dd>
            {item.acceptance_verdict
              ? t_i18n("Held-out verdict at least: {verdict}", { verdict: t_i18n(HELD_OUT_VERDICT_LABEL[item.acceptance_verdict]) })
              : t_i18n("The training completes")}
          </dd>
          <dt className="text-default-secondary">{t_i18n("Next action")}</dt>
          <dd data-testid="training-plan-card-next-action">
            <span className="font-medium">{t_i18n(PLAN_NEXT_ACTION_LABEL[item.next_action.kind])}</span>
            {item.next_action.reason && <span className="text-default-secondary">{` · ${item.next_action.reason}`}</span>}
          </dd>
          {delivered && (
            <>
              <dt className="text-default-secondary">{t_i18n("Delivered")}</dt>
              <dd className="whitespace-pre-wrap">
                {item.delivered_at && formatShortDateTime(item.delivered_at)}
                {item.delivery_note && ` · ${item.delivery_note}`}
              </dd>
            </>
          )}
        </dl>
      </CardContent>
      {editing && <EditPlanDialog item={item} open={editing} onOpenChange={setEditing} />}
      <DeliverDialog item={delivering} onClose={() => setDelivering(null)} />
    </Card>
  );
}
