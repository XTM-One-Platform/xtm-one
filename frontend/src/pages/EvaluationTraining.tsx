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
 * Evaluations > Training (#3428): fine-tuning jobs, their planning board (by
 * stage or by runner), and the trainer on each runner. Contract:
 * `dev-docs/training.md`.
 */
import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Icon, Spinner } from "@filigran/design-system";
import { BackButton } from "@/components/ui/back-button";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { DetailTabs } from "@/components/ui/detail-tabs";
import { EmptyState } from "@/components/ui/empty-state";
import { ListPageHeader } from "@/components/ui/list-page-header";
import { SegmentedFilter } from "@/components/ui/segmented-filter";
import { NewTrainingJobDialog } from "@/components/evaluation/training/NewTrainingJobDialog";
import { TrainerRunnersPanel } from "@/components/evaluation/training/TrainerRunnersPanel";
import { TrajectoryDatasetDialog } from "@/components/evaluation/training/TrajectoryDatasetDialog";
import { TrainingPlanKanban } from "@/components/evaluation/training/TrainingPlanKanban";
import type { PlanBoardBy } from "@/components/evaluation/training/plan";
import { glyph } from "@/components/evaluation/training/glyph";
import { useTrainerRunners, useTrainingJobs, useTrainingPlan } from "@/hooks/api/useTrainingApi";
import { useFormatter } from "@/i18n";
import {
  TRAINING_STATUS_LABEL,
  TRAINING_STATUS_VARIANT,
  formatDuration,
  formatMetric,
  trainingRowsKindLabel,
} from "@/lib/evaluation-training";
import type { TrainingJob } from "@/types";

type Tab = "jobs" | "planning" | "trainers";

const TRAINING_GLYPH = glyph("graduation-cap");

function JobRow({ job }: { job: TrainingJob }) {
  const { t_i18n } = useFormatter();
  const percentage = job.progress.percentage ?? (job.status === "completed" ? 100 : 0);
  return (
    <Link to={`/evaluations/training/jobs/${job.id}`} className="block rounded-md outline-none focus-visible:ring-2 focus-visible:ring-focus">
      <Card className="transition-colors hover:bg-elevation-hover">
        <CardContent className="grid gap-3 p-4 md:grid-cols-[minmax(0,2fr)_minmax(0,1fr)_minmax(0,1fr)] md:items-center">
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <span className="truncate content-base font-semibold text-default-primary">{job.name}</span>
              <Badge variant={TRAINING_STATUS_VARIANT[job.status]}>{t_i18n(TRAINING_STATUS_LABEL[job.status])}</Badge>
              <Badge variant="outline">{job.method.toUpperCase()}</Badge>
              <Badge variant="outline">{t_i18n(trainingRowsKindLabel(job.rows_kind))}</Badge>
            </div>
            <p className="truncate content-compact text-default-secondary">
              <span className="font-mono">{job.base_model}</span>
              {" · "}
              {job.dataset_name ?? t_i18n("Deleted dataset")}
              {job.dataset_version != null && ` v${job.dataset_version}`}
              {" · "}
              {job.runner_name ?? t_i18n("No runner")}
            </p>
          </div>
          <div className="space-y-1">
            <div className="h-1.5 w-full overflow-hidden rounded-full bg-elevation-highlight" aria-hidden>
              <div className="h-full bg-accent transition-[width]" style={{ width: `${Math.min(100, Math.max(0, percentage))}%` }} />
            </div>
            <p className="content-compact tabular-nums text-default-secondary">
              {job.progress.total_steps
                ? t_i18n("Step {step} of {total}", { step: job.progress.step ?? 0, total: job.progress.total_steps })
                : t_i18n("{rows} training rows", { rows: job.train_rows })}
            </p>
          </div>
          <dl className="grid grid-cols-2 gap-x-3 content-compact tabular-nums">
            <dt className="text-default-secondary">{t_i18n("Loss")}</dt>
            <dd className="text-default-primary">{formatMetric(job.progress.loss)}</dd>
            <dt className="text-default-secondary">{t_i18n("Eval loss")}</dt>
            <dd className="text-default-primary">{formatMetric(job.progress.eval_loss)}</dd>
            <dt className="text-default-secondary">{t_i18n("Elapsed")}</dt>
            <dd className="text-default-primary">{formatDuration(job.progress.elapsed_s)}</dd>
          </dl>
        </CardContent>
      </Card>
    </Link>
  );
}

/** The planning board, by stage or by runner (dev-docs/training.md > Planning board). */
function PlanningPanel({ onCreate }: { onCreate: () => void }) {
  const { t_i18n } = useFormatter();
  const [by, setBy] = useState<PlanBoardBy>("stage");
  const { data: plan, isLoading } = useTrainingPlan();
  const { data: components } = useTrainerRunners();
  if (isLoading) {
    return (
      <div className="flex justify-center py-10">
        <Spinner size="md" label={t_i18n("Loading")} />
      </div>
    );
  }
  if (!plan?.items.length) {
    return (
      <EmptyState
        icon={TRAINING_GLYPH}
        title={t_i18n("Nothing planned yet")}
        description={t_i18n(
          "Plan a training job: its objective, priority, planned start and acceptance verdict make each card self-contained, for a person or for an agent woken by the training_job events.",
        )}
        actionLabel={t_i18n("New training job")}
        onAction={onCreate}
      />
    );
  }
  return (
    <div className="space-y-3">
      <SegmentedFilter<PlanBoardBy>
        selection="radio"
        size="sm"
        ariaLabel={t_i18n("Columns")}
        value={by}
        onChange={setBy}
        options={[
          { key: "stage", label: t_i18n("By stage") },
          { key: "runner", label: t_i18n("By runner") },
        ]}
      />
      <TrainingPlanKanban
        items={plan.items}
        by={by}
        runners={(components ?? []).map((c) => ({ id: c.runner_id, name: c.runner_name }))}
      />
    </div>
  );
}

export default function EvaluationTraining() {
  const { t_i18n } = useFormatter();
  const navigate = useNavigate();
  const { tab } = useParams<{ tab?: string }>();
  const active: Tab = tab === "trainers" || tab === "planning" ? tab : "jobs";
  const [creating, setCreating] = useState(false);
  const [building, setBuilding] = useState(false);
  // The dataset a new job opens on: the one just built from traces, else none.
  const [trainOn, setTrainOn] = useState<string | null>(null);
  const { data: jobs, isLoading } = useTrainingJobs();
  const newJob = (datasetId: string | null) => {
    setTrainOn(datasetId);
    setCreating(true);
  };

  return (
    <div className="space-y-6">
      <BackButton to="/evaluations" label={t_i18n("Evaluations")} />
      <ListPageHeader
        title={t_i18n("Training")}
        infoLabel={t_i18n("About training")}
        info={t_i18n(
          "Fine-tune a model on a dataset (SFT) or on an evaluation run's weak answers (DPO), on the GPUs of a runner: a DGX or a workstation, or a Kubernetes node through a headless runner. Follow the loss, the learning rate, the throughput and the GPUs live, then evaluate the adapter on the held-out entries.",
        )}
        actions={
          <>
            <Button variant="outline" className="gap-1.5" onClick={() => setBuilding(true)}>
              <Icon name="list-tree" size={16} aria-hidden /> {t_i18n("Dataset from traces")}
            </Button>
            <Button className="gap-1.5" onClick={() => newJob(null)}>
              <Icon name="plus" size={16} aria-hidden /> {t_i18n("New training job")}
            </Button>
          </>
        }
      />
      <DetailTabs<Tab>
        ariaLabel={t_i18n("Training sections")}
        active={active}
        onChange={(key) => navigate(key === "jobs" ? "/evaluations/training" : `/evaluations/training/${key}`)}
        tabs={[
          { key: "jobs", label: t_i18n("Jobs"), glyph: "list-checks" },
          { key: "planning", label: t_i18n("Planning"), glyph: "columns-3" },
          { key: "trainers", label: t_i18n("Trainer on runners"), glyph: "server" },
        ]}
      />
      {active === "trainers" ? (
        <TrainerRunnersPanel />
      ) : active === "planning" ? (
        <PlanningPanel onCreate={() => setCreating(true)} />
      ) : isLoading ? (
        <div className="flex justify-center py-10">
          <Spinner size="md" label={t_i18n("Loading")} />
        </div>
      ) : !jobs?.length ? (
        <EmptyState
          icon={TRAINING_GLYPH}
          title={t_i18n("No training job yet")}
          description={t_i18n("Create a job from a dataset: STIX bundles, structured JSON, labels or prose all make training pairs.")}
          actionLabel={t_i18n("New training job")}
          onAction={() => newJob(null)}
        />
      ) : (
        <div className="space-y-2">
          {jobs.map((job) => (
            <JobRow key={job.id} job={job} />
          ))}
        </div>
      )}
      {/* Keyed on the dataset it opens on: a job on a dataset just built starts from a fresh form. */}
      <NewTrainingJobDialog key={trainOn ?? "new"} open={creating} onOpenChange={setCreating} initialDatasetId={trainOn} />
      <TrajectoryDatasetDialog open={building} onOpenChange={setBuilding} onTrain={newJob} />
    </div>
  );
}
