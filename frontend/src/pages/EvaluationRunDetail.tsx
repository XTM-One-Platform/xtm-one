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

import { useParams, useNavigate } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { useMemo } from "react";
import { useEvaluation, useEvaluationComparison, useEvaluationRun, useReplayEvaluationRun, useResumeEvaluationRuns, useRescoreRun } from "@/hooks/api/useEvaluationApi";
import { Button } from "@/components/ui/button";
import { PageSkeleton } from "@/components/ui/skeleton";
import { NotFoundState } from "@/components/ui/not-found-state";
import { Tip } from "@/components/ui/tooltip";
import { PlaceboSnapshotCard } from "@/components/evaluation/PlaceboSnapshotCard";
import { useToast } from "@/components/ui/toast";
import { runJudged } from "@/lib/evaluation-headlines";
import { EVALUATION_TERMS } from "@/lib/evaluation-glossary";
import { cn } from "@/lib/utils";
import { useFormatter } from "@/i18n";
import { useAiActionDisabled, useAiDisabledReason } from "@/hooks/useAiDisabled";
import { Gavel } from "@/components/evaluation/run-detail/glyphs";
import { ResultRow } from "@/components/evaluation/run-detail/result-row";
import { RunMetricsPanel } from "@/components/evaluation/run-detail/run-metrics-panel";
import { RunParametersPanel } from "@/components/evaluation/run-detail/run-parameters-panel";
import { RunTagsPanel } from "@/components/evaluation/run-detail/run-tags-panel";
import { RunHeader, RunGlyph } from "@/components/evaluation/run-detail/run-header";

export default function EvaluationRunDetail() {
  const { t_i18n } = useFormatter();
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const { data: run, isLoading } = useEvaluationRun(id || "");
  // The family decides whether an entry's answer opens in the STIX bundle review.
  const { data: evaluation } = useEvaluation(run?.evaluation_id ?? "");
  // A STIX bundle run's entries open in its run review, on their own report: the
  // comparison names each result's entry as the review does.
  const runReviewable = evaluation?.family === "STIX_BUNDLE" && run?.status === "completed";
  const { data: runComparison } = useEvaluationComparison(
    runReviewable && run ? [run.evaluation_id] : [],
    runReviewable && run ? [run.id] : [],
  );
  const entryKeyOf = useMemo(
    () => new Map((runComparison?.cells ?? []).filter((c) => c.run_id === run?.id).map((c) => [c.result_id, c.entry_key])),
    [runComparison, run?.id],
  );
  const replayRun = useReplayEvaluationRun({
    onSuccess: (newRun) => navigate(`/evaluations/runs/${newRun.id}`),
  });
  const aiOff = useAiActionDisabled();
  const aiOffReason = useAiDisabledReason();
  const rescoreRun = useRescoreRun();
  const resumeRun = useResumeEvaluationRuns();
  const { toast } = useToast();

  if (isLoading) return <PageSkeleton cards={4} />;
  if (!run) return (
    <NotFoundState
      icon={RunGlyph}
      title="Run not found"
      description="This evaluation run may have been deleted."
      actionLabel="View Evaluations"
      onAction={() => navigate("/evaluations")}
      backTo="/evaluations"
      backLabel="Back to Evaluations"
    />
  );

  const replayBlocked = !run.can_replay;
  // A placebo comparison's run and a run of imported answers never run on their own.
  const resumeBlocked = replayBlocked || !!run.placebo_comparison_id || run.execution_mode === "imported";
  const replayBlockReason =
    run.replay_block_reason ||
    t_i18n("Replay impossible: missing version snapshots.");

  return (
    <div className="space-y-6">
      <RunHeader run={run} reviewable={runReviewable} />

      {run.status === "completed" && (
        <div className="flex items-center justify-end gap-2">
          {/* `wrap`: a disabled button takes no pointer or focus events, so the wrapper
              keeps the tip, and the reason it is disabled, reachable. */}
          <Tip content={aiOffReason ?? (replayBlocked ? replayBlockReason : t_i18n(EVALUATION_TERMS.rerunFull))} wrap="auto">
            <Button
              variant="outline"
              size="sm"
              disabled={replayRun.isPending || replayBlocked || aiOff}
              onClick={async () => {
                try {
                  await replayRun.mutateAsync({ runId: run.id, reuse: "off" });
                  toast({ title: t_i18n("Triggered full run"), variant: "success" });
                } catch {
                  toast({ title: t_i18n("Failed to re-run full"), variant: "error" });
                }
              }}
            >
              <Icon name="zap" className={cn("h-3.5 w-3.5 mr-1.5", replayRun.isPending && "animate-pulse")} />
              {replayRun.isPending ? t_i18n("Triggering...") : t_i18n("Re-run full")}
            </Button>
          </Tip>
          <Tip
            content={
              aiOffReason ??
              (run.placebo_comparison_id
                ? t_i18n("A placebo comparison's run cannot be re-scored on its own: launch a new placebo comparison.")
                : t_i18n(EVALUATION_TERMS.rescore))
            }
            wrap="auto"
          >
            <Button
              variant="outline"
              size="sm"
              disabled={rescoreRun.isPending || aiOff || !!run.placebo_comparison_id}
              onClick={async () => {
                try {
                  await rescoreRun.mutateAsync({ runId: run.id });
                  toast({ title: t_i18n("Re-score started"), variant: "success" });
                } catch {
                  toast({ title: t_i18n("Failed to re-score run"), variant: "error" });
                }
              }}
            >
              <Icon name="repeat" className={cn("h-3.5 w-3.5 mr-1.5", rescoreRun.isPending && "animate-spin")} />
              {rescoreRun.isPending ? t_i18n("Re-scoring...") : t_i18n("Re-score")}
            </Button>
          </Tip>
        </div>
      )}

      <PlaceboSnapshotCard run={run} />

      {/* A placebo comparison's run is not broken: its tag and the replay buttons' tips say why it is not re-run alone. */}
      {replayBlocked && !run.placebo_comparison_id && (
        <div className="flex items-start gap-3 rounded-sm border border-feedback-error-primary/35 bg-feedback-error-primary/[0.08] px-4 py-3">
          <Icon name="triangle-alert" className="h-4 w-4 text-feedback-error-primary shrink-0 mt-0.5" />
          <div className="min-w-0">
            <p className="content-base font-medium text-feedback-error-primary">{t_i18n("Replay disabled for this run")}</p>
            <p className="content-compact text-feedback-error-primary/80 mt-0.5 break-words">{replayBlockReason}</p>
          </div>
        </div>
      )}

      {/* Dataset drift banner: the pinned dataset was edited after this run, so
          the live dataset differs from the scored snapshot. */}
      {run.has_dataset_drift && (
        <div className="flex items-start gap-3 rounded-sm border border-feedback-alert-primary/35 bg-feedback-alert-primary/[0.08] px-4 py-3">
          <Icon name="history" className="h-4 w-4 text-feedback-warning-primary shrink-0 mt-0.5" />
          <div className="min-w-0">
            <p className="content-base font-medium text-feedback-warning-primary">{t_i18n("Dataset updated since this run")}</p>
            <p className="content-compact text-feedback-warning-primary mt-0.5 break-words">
              {run.pinned_dataset_versions && Object.keys(run.pinned_dataset_versions).length > 0
                ? t_i18n("This run was scored against a pinned dataset snapshot ({versions}). The live dataset has changed since then, so results reflect the historical snapshot, not the current dataset.", {
                    versions: Object.values(run.pinned_dataset_versions).map((v) => `v${v}`).join(", "),
                  })
                : t_i18n("This run was scored against a pinned dataset snapshot. The live dataset has changed since then, so results reflect the historical snapshot, not the current dataset.")}
            </p>
          </div>
        </div>
      )}

      {/* Anomaly banner. run.anomaly_count counts both
          subtypes, so the copy must hold for a mixed count: transient-error
          entries are excluded from scores, confirmation-seeking entries are
          flagged but still counted. */}
      {(run.anomaly_count ?? 0) > 0 && (
        <div className="flex items-start gap-3 rounded-sm border border-feedback-alert-primary/35 bg-feedback-alert-primary/[0.08] px-4 py-3">
          <Icon name="triangle-alert" className="h-4 w-4 text-feedback-warning-primary shrink-0 mt-0.5" />
          <div className="min-w-0">
            <p className="content-base font-medium text-feedback-warning-primary">
              {t_i18n("Execution anomalies flagged: {count}", { count: run.anomaly_count ?? 0 })}
            </p>
            <p className="content-compact text-feedback-warning-primary mt-0.5 break-words">
              {t_i18n(
                "The agent asked for confirmation or offered options instead of completing the task, hit a transient execution error, or could not be run by the platform. Confirmation-seeking results still count toward the run's scores; the others are excluded. See each entry's badge for its case.",
              )}
            </p>
          </div>
        </div>
      )}

      {/* Judge failure banner: results with an un-gradeable judge
          verdict were excluded from scores. */}
      {(run.judge_failure_count ?? 0) > 0 && (
        <div className="flex items-start gap-3 rounded-sm border border-feedback-error-primary/35 bg-feedback-error-primary/[0.08] px-4 py-3">
          <Gavel className="h-4 w-4 text-feedback-error-primary shrink-0 mt-0.5" />
          <div className="min-w-0">
            <p className="content-base font-medium text-feedback-error-primary">
              {t_i18n("Judge failures excluded from scores: {count}", { count: run.judge_failure_count ?? 0 })}
            </p>
            <p className="content-compact text-feedback-error-primary/80 mt-0.5 break-words">
              {t_i18n(
                "The LLM judge did not return a complete, gradeable verdict (parse failure, truncation, or missing sub-score). Excluded from run scores.",
              )}
            </p>
          </div>
        </div>
      )}

      {/* A failed rescore: the run keeps its status and the scores from before it,
          so the failure is shown apart from the run's own. */}
      {run.rescore_error && run.status !== "running" && (
        <div className="flex items-start gap-3 rounded-sm border border-feedback-alert-primary/35 bg-feedback-alert-primary/[0.08] px-4 py-3">
          <Icon name="triangle-alert" className="h-4 w-4 text-feedback-warning-primary shrink-0 mt-0.5" />
          <div className="min-w-0">
            <p className="content-base font-medium text-feedback-warning-primary">{t_i18n("The last rescore failed")}</p>
            <p className="content-compact text-feedback-warning-primary mt-0.5 break-words">
              {t_i18n("The scores shown are from before it.")} {run.rescore_error}
            </p>
          </div>
        </div>
      )}

      {/* Failed run error banner */}
      {run.status === "failed" && (
        <div className="flex items-start gap-3 rounded-sm border border-feedback-error-primary/30 bg-feedback-error-primary/[0.06] px-4 py-3">
          <Icon name="triangle-alert" className="h-4 w-4 text-feedback-error-primary shrink-0 mt-0.5" />
          <div className="flex-1 min-w-0">
            <p className="content-base font-medium text-feedback-error-primary">{t_i18n("This run failed")}</p>
            {run.error && (
              <p className="content-compact text-feedback-error-primary/70 mt-0.5 break-words">{run.error}</p>
            )}
          </div>
          {!resumeBlocked && (
            <Tip content={aiOffReason ?? t_i18n(EVALUATION_TERMS.resume)} wrap="auto">
              <Button
                variant="outline"
                size="sm"
                className="shrink-0 border-feedback-error-primary/30 text-feedback-error-primary hover:bg-feedback-error-primary/10 hover:text-feedback-error-primary"
                disabled={resumeRun.isPending || aiOff}
                onClick={async () => {
                  try {
                    await resumeRun.mutateAsync({ evaluationId: run.evaluation_id, runIds: [run.id] });
                    toast({ title: t_i18n("Run resumed"), variant: "success" });
                  } catch (error) {
                    toast({
                      title: t_i18n("Failed to resume runs"),
                      description: error instanceof Error ? error.message : t_i18n("Unable to resume runs"),
                      variant: "error",
                    });
                  }
                }}
              >
                <Icon name="play" className={cn("h-3.5 w-3.5 mr-1.5", resumeRun.isPending && "animate-pulse")} />
                {resumeRun.isPending ? t_i18n("Resuming...") : t_i18n("Resume")}
              </Button>
            </Tip>
          )}
          <Tip content={aiOffReason ?? (replayBlocked ? replayBlockReason : t_i18n(EVALUATION_TERMS.replay))} wrap="auto">
            <Button
              variant="outline"
              size="sm"
              className="shrink-0 border-feedback-error-primary/30 text-feedback-error-primary hover:bg-feedback-error-primary/10 hover:text-feedback-error-primary"
              disabled={replayRun.isPending || replayBlocked || aiOff}
              onClick={() => replayRun.mutate({ runId: run.id })}
            >
              <Icon name="rotate-ccw" className={cn("h-3.5 w-3.5 mr-1.5", replayRun.isPending && "animate-spin")} />
              {replayRun.isPending ? t_i18n("Replaying...") : t_i18n("Replay")}
            </Button>
          </Tip>
        </div>
      )}

      {/* Cancelled run banner */}
      {run.status === "cancelled" && (
        <div className="flex items-start gap-3 rounded-sm border border-elevation-subtle-soft bg-elevation-hover px-4 py-3">
          <Icon name="triangle-alert" className="h-4 w-4 text-default-secondary shrink-0 mt-0.5" />
          <div className="flex-1 min-w-0">
            <p className="content-base font-medium">{t_i18n("This run was cancelled")}</p>
            {run.error && (
              <p className="content-compact text-default-secondary mt-0.5 break-words">{run.error}</p>
            )}
          </div>
          <Tip content={aiOffReason ?? (replayBlocked ? replayBlockReason : t_i18n(EVALUATION_TERMS.replay))} wrap="auto">
            <Button
              variant="outline"
              size="sm"
              className="shrink-0"
              disabled={replayRun.isPending || replayBlocked || aiOff}
              onClick={() => replayRun.mutate({ runId: run.id })}
            >
              <Icon name="rotate-ccw" className={cn("h-3.5 w-3.5 mr-1.5", replayRun.isPending && "animate-spin")} />
              {replayRun.isPending ? t_i18n("Replaying...") : t_i18n("Replay")}
            </Button>
          </Tip>
        </div>
      )}

      {/* Progress */}
      {run.status === "running" && (
        <div className="space-y-1">
          <div className="flex items-center justify-between content-compact text-default-secondary">
            <span>{t_i18n("Progress")}</span>
            <span>{run.completed_entries} / {run.total_entries}</span>
          </div>
          <div className="h-2 bg-elevation-hover rounded-full overflow-hidden">
            <div
              className="h-full bg-accent rounded-full transition-all"
              style={{ width: `${run.total_entries > 0 ? (run.completed_entries / run.total_entries) * 100 : 0}%` }}
            />
          </div>
        </div>
      )}

      {/* Parameters */}
      <RunParametersPanel runId={run.id} />

      {/* Metrics & Tags */}
      <RunMetricsPanel run={run} />
      <RunTagsPanel runId={run.id} canManage={true} isBaseline={!!run.is_baseline} effectiveTags={run.effective_tags} />

      {/* Results */}
      <div>
        <h2 className="text-lg font-semibold mb-4">
          {t_i18n("Dataset Results")}
          <span className="content-base text-default-secondary ml-2">
            ({t_i18n("{count, plural, one {# entry} other {# entries}}", { count: run.results?.length || 0 })})
          </span>
        </h2>
        <div className="space-y-3">
          {(() => {
            const evalSlug = (run.evaluation_name || "evaluation").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
            const runDate = run.created_at ? run.created_at.slice(0, 10) : "unknown-date";
            return run.results?.map((result, idx) => (
              <ResultRow key={result.id} runId={run.id} result={result} index={idx} judgeEnabled={runJudged(run)} evaluationSlug={evalSlug} runDate={runDate} bundleReview={evaluation?.family === "STIX_BUNDLE"} entryKey={entryKeyOf.get(result.id)} />
            ));
          })()}
          {(!run.results || run.results.length === 0) && run.status !== "running" && (
            <p className="content-base text-default-secondary text-center py-8">{t_i18n("No results yet")}</p>
          )}
        </div>
      </div>
    </div>
  );
}
