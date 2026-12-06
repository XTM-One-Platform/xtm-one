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
 * One fine-tuning job (#3428): the live training board. LLaMA-Factory's
 * monitoring (loss raw and smoothed, eval loss, learning rate, progress,
 * elapsed and remaining time, throughput, tokens, VRAM, live logs, abort)
 * plus gradient norm, preference metrics, per-GPU telemetry and a comparison
 * against another job. Contract: `dev-docs/training.md`.
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { Icon, Spinner } from "@filigran/design-system";
import { BackButton } from "@/components/ui/back-button";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { EntityPageHeader } from "@/components/ui/entity-page-header";
import { EvaluationOwnershipActions, EvaluationOwnershipBadges } from "@/components/evaluation/evaluation-ownership-actions";
import { SearchableSelect, type SelectOption } from "@/components/ui/searchable-select";
import { StatCard } from "@/components/ui/stat-card";
import { useToast } from "@/components/ui/toast";
import { HeldOutScoringCards } from "@/components/evaluation/training/HeldOutScoringCards";
import { TrainingPlanCard } from "@/components/evaluation/training/TrainingPlanCard";
import { TrainingMetricChart } from "@/components/evaluation/training/TrainingMetricChart";
import { glyph } from "@/components/evaluation/training/glyph";
import { vllmServeCommand } from "@/components/evaluation/training/vllmServeCommand";
import {
  downloadTrainingData,
  isLiveTrainingJob,
  useCancelTrainingJob,
  useDeleteTrainingJob,
  useDuplicateTrainingJob,
  useStartTrainingJob,
  useTrainingJob,
  useTrainingJobs,
  useTrainingMetrics,
} from "@/hooks/api/useTrainingApi";
import { useFormatter } from "@/i18n";
import { EVALUATION_CHART_COLORS } from "@/lib/constants";
import { formatCompactNumber } from "@/lib/utils";
import {
  TRAINING_STATUS_LABEL,
  TRAINING_STATUS_VARIANT,
  bestValue,
  formatBytes,
  formatDuration,
  formatMetric,
  gpuSeries,
  lastValue,
  preferenceKeys,
  stepSeries,
  trainingRowsKindLabel,
} from "@/lib/evaluation-training";
import type { TrainingGpu, TrainingJob } from "@/types";

const NO_COMPARISON = "__none__";

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

function formatCount(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? "—" : formatCompactNumber(value);
}

const LOSS = glyph("arrow-down");
const ACTIVITY = glyph("activity");
const ZAP = glyph("zap");
const CLOCK = glyph("clock");
const REMAINING = glyph("alarm-clock");
const LAYERS = glyph("layers");
const GPU_USE = glyph("chart-column");
const THERMOMETER = glyph("thermometer");
const BOX = glyph("box");
const TRAINING = glyph("graduation-cap");

const MIB = 1048576;


/** One GPU of the latest sample. */
function GpuNow({ gpu, index }: { gpu: TrainingGpu; index: number }) {
  const { t_i18n } = useFormatter();
  const rows: [string, string][] = [
    [t_i18n("Utilisation"), gpu.utilization_pct != null ? `${gpu.utilization_pct} %` : "—"],
    [
      t_i18n("Memory"),
      `${gpu.memory_used_mb != null ? formatBytes(gpu.memory_used_mb * MIB) : "—"}${gpu.memory_total_mb ? ` / ${formatBytes(gpu.memory_total_mb * MIB)}` : ""}`,
    ],
    [t_i18n("Temperature"), gpu.temperature_c != null ? `${gpu.temperature_c} °C` : "—"],
    [t_i18n("Power"), gpu.power_w != null ? `${Math.round(gpu.power_w)} W` : "—"],
  ];
  return (
    <div className="space-y-1 rounded-md border border-elevation-subtle p-3">
      <p className="truncate content-compact-bold text-default-primary">
        {`GPU ${index}`}
        {gpu.name && <span className="font-normal text-default-secondary">{` · ${gpu.name}`}</span>}
      </p>
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 content-compact tabular-nums">
        {rows.map(([label, value]) => (
          <div key={label} className="contents">
            <dt className="text-default-secondary">{label}</dt>
            <dd className="text-right text-default-primary">{value}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

/** Live logs: follows the tail unless the reader scrolled up. */
function LogTail({ lines }: { lines: string[] }) {
  const { t_i18n } = useFormatter();
  const ref = useRef<HTMLPreElement>(null);
  const [follow, setFollow] = useState(true);
  useEffect(() => {
    if (follow && ref.current) ref.current.scrollTop = ref.current.scrollHeight;
  }, [lines, follow]);
  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between gap-2 pb-2">
        <CardTitle className="content-base">{t_i18n("Trainer logs")}</CardTitle>
        <span className="content-compact text-default-secondary">
          {follow ? t_i18n("Following the end") : t_i18n("Scroll to the end to follow")}
        </span>
      </CardHeader>
      <CardContent>
        {lines.length === 0 ? (
          <p className="content-compact text-default-secondary">{t_i18n("No log line yet.")}</p>
        ) : (
          <pre
            ref={ref}
            onScroll={(event) => {
              const el = event.currentTarget;
              setFollow(el.scrollHeight - el.scrollTop - el.clientHeight < 24);
            }}
            className="max-h-80 overflow-auto rounded-md bg-elevation-highlight p-3 font-mono text-xs leading-relaxed text-default-primary whitespace-pre-wrap break-all"
          >
            {lines.join("\n")}
          </pre>
        )}
      </CardContent>
    </Card>
  );
}

export default function EvaluationTrainingJob() {
  const { id = "" } = useParams<{ id: string }>();
  const { t_i18n } = useFormatter();
  const navigate = useNavigate();
  const { toast } = useToast();
  const [ConfirmEl, confirm] = useConfirm();
  const { data: job, isLoading } = useTrainingJob(id);
  const live = isLiveTrainingJob(job);
  const { rows } = useTrainingMetrics(id, live);
  const { data: jobs } = useTrainingJobs();
  const [compareId, setCompareId] = useState<string>(NO_COMPARISON);
  const { rows: compareRows } = useTrainingMetrics(compareId === NO_COMPARISON ? "" : compareId, false);
  const start = useStartTrainingJob();
  const cancel = useCancelTrainingJob();
  const duplicate = useDuplicateTrainingJob();
  const remove = useDeleteTrainingJob();

  const points = useMemo(() => stepSeries(rows), [rows]);
  const comparePoints = useMemo(() => (compareId === NO_COMPARISON ? [] : stepSeries(compareRows)), [compareId, compareRows]);
  const gpu = useMemo(() => gpuSeries(rows), [rows]);
  const prefKeys = useMemo(() => preferenceKeys(rows), [rows]);

  // The compared job's smoothed loss rides on this job's step axis.
  const lossData = useMemo(() => {
    if (!comparePoints.length) return points;
    const byStep = new Map<number, Record<string, number | null>>();
    for (const p of points) byStep.set(p.step, { ...p });
    for (const p of comparePoints) {
      const point = byStep.get(p.step) ?? { step: p.step };
      point.compare_loss = p.loss_smoothed ?? null;
      byStep.set(p.step, point);
    }
    return [...byStep.values()].sort((a, b) => (a.step ?? 0) - (b.step ?? 0));
  }, [points, comparePoints]);

  if (isLoading) {
    return (
      <div className="flex justify-center py-16">
        <Spinner size="md" label={t_i18n("Loading")} />
      </div>
    );
  }
  if (!job) {
    return (
      <div className="space-y-6">
        <BackButton to="/evaluations/training" label={t_i18n("Training")} />
        <EmptyState icon={BOX} title={t_i18n("Training job not found")} description={t_i18n("It was deleted, or the link is wrong.")} />
      </div>
    );
  }

  const progress = job.progress;
  const percentage = progress.percentage ?? (job.status === "completed" ? 100 : 0);
  const smoothedLoss = lastValue(points, "loss_smoothed");
  const bestEval = bestValue(points, "eval_loss");
  const vramUsed = job.latest_gpus.reduce((sum, g) => sum + (g.memory_used_mb ?? 0), 0);
  const vramTotal = job.latest_gpus.reduce((sum, g) => sum + (g.memory_total_mb ?? 0), 0);
  const comparable = (jobs ?? []).filter((other: TrainingJob) => other.id !== job.id && other.status !== "draft");
  const compareOptions: SelectOption[] = [
    { value: NO_COMPARISON, label: t_i18n("No comparison") },
    ...comparable.map((other) => ({ value: other.id, label: other.name, description: other.base_model })),
  ];
  const canStart = job.status === "draft" || job.status === "failed" || job.status === "cancelled";
  const secondsFormatter = (value: number) => formatDuration(value);

  const act = (promise: Promise<unknown>, done: string) =>
    promise
      .then(() => toast({ title: done, variant: "success" }))
      .catch((error: unknown) => toast({ title: errorMessage(error, t_i18n("The action failed.")), variant: "error" }));

  // A finished job is not started again: its copy is, so the run it recorded stays.
  const onStart = () =>
    job.status === "draft"
      ? act(start.mutateAsync(job.id), t_i18n("Job sent to the runner"))
      : duplicate
          .mutateAsync(job.id)
          .then(async (copy) => {
            navigate(`/evaluations/training/jobs/${copy.id}`);
            await act(start.mutateAsync(copy.id), t_i18n("A copy of the job was sent to the runner"));
          })
          .catch((error: unknown) => toast({ title: errorMessage(error, t_i18n("The action failed.")), variant: "error" }));
  const onCancel = async () => {
    const ok = await confirm({
      title: t_i18n("Stop this training?"),
      description: t_i18n("The runner stops the trainer at the next step. Checkpoints already written stay on the runner."),
      confirmLabel: t_i18n("Stop"),
      variant: "warning",
    });
    if (ok) void act(cancel.mutateAsync(job.id), t_i18n("Stop requested"));
  };
  const onDuplicate = () =>
    duplicate
      .mutateAsync(job.id)
      .then((copy) => navigate(`/evaluations/training/jobs/${copy.id}`))
      .catch((error: unknown) => toast({ title: errorMessage(error, t_i18n("The action failed.")), variant: "error" }));
  const onDelete = async () => {
    const ok = await confirm({
      title: t_i18n("Delete this training job?"),
      description: t_i18n("Its metrics and logs are erased. The adapter already written on the runner is kept."),
      confirmLabel: t_i18n("Delete"),
      variant: "danger",
    });
    if (!ok) return;
    remove
      .mutateAsync(job.id)
      .then(() => navigate("/evaluations/training"))
      .catch((error: unknown) => toast({ title: errorMessage(error, t_i18n("The action failed.")), variant: "error" }));
  };
  const onDownload = (split: "train" | "eval") =>
    downloadTrainingData(job, split).catch((error: unknown) =>
      toast({ title: errorMessage(error, t_i18n("The download failed.")), variant: "error" }),
    );

  return (
    <div className="space-y-6">
      {ConfirmEl}
      <EntityPageHeader
        backTo="/evaluations/training"
        backLabel="Back to Training"
        icon={TRAINING}
        title={job.name}
        description={job.description}
        badges={
          <>
            <Badge variant={TRAINING_STATUS_VARIANT[job.status]}>{t_i18n(TRAINING_STATUS_LABEL[job.status])}</Badge>
            <Badge variant="outline">{job.method.toUpperCase()}</Badge>
            <Badge variant="outline">{job.adapter === "qlora" ? "QLoRA" : "LoRA"}</Badge>
            <Badge variant="outline">{t_i18n(trainingRowsKindLabel(job.rows_kind))}</Badge>
            <EvaluationOwnershipBadges entity={job} />
          </>
        }
        meta={
          <span className="content-compact text-default-secondary">
            <span className="font-mono text-default-primary">{job.base_model}</span>
            {" · "}
            {job.dataset_name ?? t_i18n("Deleted dataset")}
            {job.dataset_version != null && ` v${job.dataset_version}`}
            {" · "}
            {job.runner_name ?? t_i18n("No runner")}
            {job.trainer_version && ` · ${t_i18n("trainer {version}", { version: job.trainer_version })}`}
          </span>
        }
        actions={
          <>
            <EvaluationOwnershipActions kind="training_job" entity={job} />
            {live && (
              <Button size="sm" variant="outline" className="gap-1.5" onClick={onCancel} disabled={cancel.isPending || !!job.cancel_requested_at}>
                <Icon name="circle-stop" size={16} aria-hidden /> {job.cancel_requested_at ? t_i18n("Stopping") : t_i18n("Stop")}
              </Button>
            )}
            <Button size="sm" variant="outline" className="gap-1.5" onClick={onDuplicate} disabled={duplicate.isPending}>
              <Icon name="copy" size={16} aria-hidden /> {t_i18n("Duplicate")}
            </Button>
            <Button size="sm" variant="outline" className="gap-1.5" onClick={() => onDownload("train")} disabled={!job.train_rows}>
              <Icon name="download" size={16} aria-hidden /> {t_i18n("Training data")}
            </Button>
            {job.eval_rows > 0 && (
              <Button size="sm" variant="outline" className="gap-1.5" onClick={() => onDownload("eval")}>
                <Icon name="download" size={16} aria-hidden /> {t_i18n("Held-out data")}
              </Button>
            )}
            {!live && (
              <Button size="sm" variant="outline" className="gap-1.5" onClick={onDelete} disabled={remove.isPending}>
                <Icon name="trash-2" size={16} aria-hidden /> {t_i18n("Delete")}
              </Button>
            )}
            {canStart && (
              <Button size="sm" className="gap-1.5" onClick={onStart} disabled={start.isPending || duplicate.isPending}>
                <Icon name="play" size={16} aria-hidden /> {job.status === "draft" ? t_i18n("Start") : t_i18n("Restart")}
              </Button>
            )}
          </>
        }
      />

      {job.error && (
        <Card className="border-feedback-error-primary">
          <CardContent className="space-y-1 p-4">
            <p className="content-base font-semibold text-feedback-error-primary">
              {job.exit_code != null ? t_i18n("The trainer failed (exit code {code})", { code: job.exit_code }) : t_i18n("The job failed")}
            </p>
            <p className="content-compact whitespace-pre-wrap text-default-primary">{job.error}</p>
          </CardContent>
        </Card>
      )}

      <Card>
        <CardContent className="space-y-2 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2 content-compact">
            <span className="text-default-secondary">
              {!live
                ? t_i18n(TRAINING_STATUS_LABEL[job.status])
                : job.phase
                  ? t_i18n("Phase: {phase}", { phase: job.phase })
                  : t_i18n("Waiting for the runner")}
            </span>
            <span className="tabular-nums text-default-primary">
              {progress.total_steps
                ? t_i18n("Step {step} of {total}", { step: progress.step ?? 0, total: progress.total_steps })
                : "—"}
              {" · "}
              {`${percentage.toFixed(1)} %`}
            </span>
          </div>
          <div className="h-2 w-full overflow-hidden rounded-full bg-elevation-highlight" aria-hidden>
            <div className="h-full bg-accent transition-[width]" style={{ width: `${Math.min(100, Math.max(0, percentage))}%` }} />
          </div>
        </CardContent>
      </Card>

      <TrainingPlanCard jobId={job.id} />

      <HeldOutScoringCards scoring={job.held_out_scoring} />

      <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
        <StatCard icon={LOSS} label="Loss (smoothed)" value={formatMetric(smoothedLoss ?? progress.loss)} subtitle={t_i18n("raw {value}", { value: formatMetric(progress.loss) })} />
        <StatCard
          icon={LOSS}
          label="Best eval loss"
          value={formatMetric(bestEval?.value)}
          subtitle={bestEval ? t_i18n("at step {step}", { step: bestEval.step }) : t_i18n("no evaluation yet")}
        />
        <StatCard icon={ACTIVITY} label="Learning rate" value={formatMetric(progress.lr)} subtitle={t_i18n("grad norm {value}", { value: formatMetric(progress.grad_norm) })} />
        <StatCard icon={ZAP} label="Throughput" value={progress.throughput_tokens_s != null ? `${formatCount(progress.throughput_tokens_s)}/s` : "—"} subtitle={t_i18n("{tokens} tokens seen", { tokens: formatCount(progress.total_tokens) })} />
        <StatCard icon={CLOCK} label="Elapsed" value={formatDuration(progress.elapsed_s)} subtitle={t_i18n("epoch {epoch}", { epoch: progress.epoch != null ? progress.epoch.toFixed(2) : "—" })} />
        <StatCard
          icon={REMAINING}
          label="Remaining"
          value={live ? formatDuration(progress.remaining_s) : "—"}
          subtitle={vramTotal ? t_i18n("VRAM {used} of {total}", { used: formatBytes(vramUsed * MIB), total: formatBytes(vramTotal * MIB) }) : t_i18n("VRAM not reported")}
        />
      </div>

      <div className="grid gap-4 xl:grid-cols-2">
        <TrainingMetricChart
          title={t_i18n("Loss")}
          icon={LOSS}
          hint={t_i18n("Raw training loss (faint), smoothed (exponential moving average, 0.6) and evaluation loss on the held-out split.")}
          data={lossData}
          series={[
            { key: "loss", label: t_i18n("Loss"), faint: true, color: EVALUATION_CHART_COLORS[0] },
            { key: "loss_smoothed", label: t_i18n("Loss (smoothed)"), color: EVALUATION_CHART_COLORS[0] },
            { key: "eval_loss", label: t_i18n("Eval loss") },
            ...(comparePoints.length ? [{ key: "compare_loss", label: t_i18n("Compared job (smoothed)"), dashed: true }] : []),
          ]}
          empty={t_i18n("The loss appears at the first logging step.")}
          summary={
            comparable.length > 0 ? (
              <SearchableSelect
                aria-label={t_i18n("Compare with another job")}
                options={compareOptions}
                value={compareId}
                onValueChange={(value) => setCompareId(value || NO_COMPARISON)}
                className="w-56"
              />
            ) : undefined
          }
        />
        <TrainingMetricChart
          title={t_i18n("Learning rate and gradient norm")}
          icon={ACTIVITY}
          data={points}
          series={[
            { key: "lr", label: t_i18n("Learning rate") },
            { key: "grad_norm", label: t_i18n("Gradient norm"), axis: "right" },
          ]}
          empty={t_i18n("The learning rate appears at the first logging step.")}
        />
        <TrainingMetricChart
          title={t_i18n("Throughput")}
          icon={ZAP}
          hint={t_i18n("Tokens processed per second between two logging steps.")}
          data={points}
          series={[{ key: "throughput_tokens_s", label: t_i18n("Tokens per second") }]}
          yFormatter={formatCount}
          empty={t_i18n("The throughput appears at the second logging step.")}
        />
        {prefKeys.length > 0 && (
          <TrainingMetricChart
            title={t_i18n("Preference metrics")}
            icon={LAYERS}
            hint={t_i18n("What the preference trainer logs: rewards of the chosen and rejected answers, their margin and accuracy, log-probabilities.")}
            data={points}
            series={prefKeys.map((key) => ({ key, label: key }))}
            empty={t_i18n("No preference metric yet.")}
          />
        )}
        <TrainingMetricChart
          title={t_i18n("GPU utilisation and memory")}
          icon={GPU_USE}
          data={gpu.points}
          xKey="t"
          xFormatter={secondsFormatter}
          series={gpu.gpus.flatMap((i) => [
            { key: `gpu${i}_util`, label: t_i18n("GPU {index} utilisation %", { index: i }) },
            { key: `gpu${i}_mem_pct`, label: t_i18n("GPU {index} memory %", { index: i }), dashed: true },
          ])}
          yFormatter={(v) => `${Math.round(v)}`}
          empty={t_i18n("GPU samples appear once the trainer runs.")}
        />
        <TrainingMetricChart
          title={t_i18n("GPU temperature and power")}
          icon={THERMOMETER}
          data={gpu.points}
          xKey="t"
          xFormatter={secondsFormatter}
          series={gpu.gpus.flatMap((i) => [
            { key: `gpu${i}_temp`, label: t_i18n("GPU {index} °C", { index: i }) },
            { key: `gpu${i}_power`, label: t_i18n("GPU {index} W", { index: i }), axis: "right" as const, dashed: true },
          ])}
          yFormatter={(v) => `${Math.round(v)}`}
          rightFormatter={(v) => `${Math.round(v)}`}
          empty={t_i18n("GPU samples appear once the trainer runs.")}
        />
      </div>

      {job.latest_gpus.length > 0 && (
        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="content-base">{t_i18n("GPUs now")}</CardTitle>
          </CardHeader>
          <CardContent className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
            {job.latest_gpus.map((g, i) => (
              <GpuNow key={g.index ?? i} gpu={g} index={g.index ?? i} />
            ))}
          </CardContent>
        </Card>
      )}

      <LogTail lines={job.log_tail} />

      <div className="grid gap-4 xl:grid-cols-2">
        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="content-base">{t_i18n("Adapter")}</CardTitle>
          </CardHeader>
          <CardContent className="space-y-2 content-compact">
            {job.artifact?.path ? (
              <>
                <p className="text-default-primary">
                  {t_i18n("Written on {runner}:", { runner: job.runner_name ?? t_i18n("the runner") })}{" "}
                  <span className="font-mono">{job.artifact.path}</span>
                  {job.artifact.size_bytes != null && ` (${formatBytes(job.artifact.size_bytes)})`}
                </p>
                <p className="text-default-secondary">
                  {t_i18n("Serve it next to its base model, then evaluate it on the {rows} held-out entries:", { rows: job.eval_rows })}
                </p>
                <pre className="overflow-x-auto rounded-md bg-elevation-highlight p-3 font-mono text-xs text-default-primary">
                  {vllmServeCommand(job)}
                </pre>
              </>
            ) : (
              <p className="text-default-secondary">{t_i18n("The adapter appears here once the training ends.")}</p>
            )}
          </CardContent>
        </Card>
        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="content-base">{t_i18n("Configuration")}</CardTitle>
          </CardHeader>
          <CardContent>
            <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-0.5 content-compact tabular-nums">
              <dt className="text-default-secondary">{t_i18n("Training rows")}</dt>
              <dd className="text-default-primary">{job.train_rows}</dd>
              <dt className="text-default-secondary">{t_i18n("Held-out rows")}</dt>
              <dd className="text-default-primary">{job.eval_rows}</dd>
              <dt className="text-default-secondary">{t_i18n("Rows")}</dt>
              <dd className="text-default-primary">
                {job.rows_kind === "trajectory"
                  ? t_i18n("{runs, plural, one {# agent run with its tool calls} other {# agent runs with their tool calls}}, of {rows, plural, one {# row} other {# rows}}", {
                      runs: job.trajectory_rows,
                      rows: job.train_rows + job.eval_rows,
                    })
                  : t_i18n("One answer per row")}
              </dd>
              <dt className="text-default-secondary">{t_i18n("Split seed")}</dt>
              <dd className="text-default-primary">{job.split_seed}</dd>
              <dt className="text-default-secondary">{t_i18n("Scheduler")}</dt>
              <dd className="font-mono text-default-primary">{job.lr_scheduler_type}</dd>
              <dt className="text-default-secondary">{t_i18n("Target modules")}</dt>
              <dd className="font-mono text-default-primary">
                {Array.isArray(job.lora_target_modules) ? job.lora_target_modules.join(", ") : job.lora_target_modules}
              </dd>
              {job.lora_target_parameters?.length ? (
                <>
                  <dt className="text-default-secondary">{t_i18n("Expert weights")}</dt>
                  <dd className="font-mono text-default-primary">{job.lora_target_parameters.join(", ")}</dd>
                </>
              ) : null}
              {job.trust_remote_code && (
                <>
                  <dt className="text-default-secondary">{t_i18n("Model repository code")}</dt>
                  <dd className="text-default-primary">{t_i18n("Allowed")}</dd>
                </>
              )}
              {Object.entries(job.hyperparameters).map(([key, value]) => (
                <div key={key} className="contents">
                  <dt className="font-mono text-default-secondary">{key}</dt>
                  <dd className="text-default-primary">{formatMetric(value)}</dd>
                </div>
              ))}
            </dl>
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
