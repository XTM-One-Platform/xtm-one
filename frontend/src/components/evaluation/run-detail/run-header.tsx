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

import { Link } from "react-router-dom";
import { Icon, Spinner } from "@filigran/design-system";
import { EntityPageHeader } from "@/components/ui/entity-page-header";
import { Badge } from "@/components/ui/badge";
import { RunModeBadge } from "@/components/evaluation/run-mode-badge";
import { PromptGuardBadge } from "@/components/evaluation/prompt-guard-badge";
import { PlatformErrorBadge } from "@/components/evaluation/platform-error-badge";
import { ToolApprovalBadge } from "@/components/evaluation/tool-approval-badge";
import { HeldBadge } from "@/components/ui/held-badge";
import { Tip } from "@/components/ui/tooltip";
import { RunVersionChips } from "@/components/evaluation/run-version-chips";
import { PlaceboArmTag } from "@/components/evaluation/PlaceboArmTag";
import { judgeHeadline, judgeNaNote, naReason, partialCoverage, performanceHeadline, qualityHeadline } from "@/lib/evaluation-headlines";
import { InfoLabel } from "@/components/ui/info-tip";
import { EVALUATION_TERMS, triggerNote } from "@/lib/evaluation-glossary";
import { headlineTip } from "@/components/evaluation/headline-tip";
import { cn, formatModelLabel } from "@/lib/utils";
import { useFormatter } from "@/i18n";
import { EVALUATION_STATUS_CONFIG, EVALUATION_TRIGGER_LABELS, MODEL_INDEPENDENT, headlineColorClass } from "@/lib/constants";
import { withBasePath } from "@/lib/base-path";
import { evaluationSubjectPath } from "@/lib/evaluation-subject";
import { Cpu } from "./glyphs";
import { CoverageReasons } from "./quality-notes";
import type { EvaluationRunDetail } from "@/types";

/** The run's glyph, drawn as a component by the header's tile and the not-found state. */
export function RunGlyph({ className }: { className?: string }) {
  return <Icon name="flask-conical" className={className} />;
}

/** The run detail's header: what ran (subject, model, status, how it was triggered),
 * the versions it ran with, and its four headline figures. */
export function RunHeader({ run, reviewable }: { run: EvaluationRunDetail; reviewable: boolean }) {
  const { t_i18n } = useFormatter();
  const statusConfig = EVALUATION_STATUS_CONFIG[run.status];
  const StatusIcon = statusConfig?.icon;
  // A completed run was scored by the metric suite, so it always shows the recorded
  // version or an explicit unknown. Unscored runs get no chip.
  const showsMetricSuite = run.status === "completed";
  const hasVersionChips =
    showsMetricSuite ||
    run.persona_version_number != null ||
    Object.keys(run.agent_config_versions || {}).length > 0 ||
    Object.keys(run.prompt_versions || {}).length > 0 ||
    Object.keys(run.pinned_dataset_versions || {}).length > 0;

  return (
    <EntityPageHeader
      backTo={`/evaluations/${run.evaluation_id}/activity`}
      backLabel="Back to Activity"
      icon={RunGlyph}
      title={t_i18n("Run Detail")}
      badges={
        <>
              <PlaceboArmTag run={run} />
              {run.placebo_comparison_id && (
                <InfoLabel
                  content={t_i18n(EVALUATION_TERMS.placeboTrial, { n: (run.trial_index ?? 0) + 1 })}
                  className="content-caption text-default-secondary"
                >
                  {t_i18n("Trial {n}", { n: (run.trial_index ?? 0) + 1 })}
                </InfoLabel>
              )}
              <div className="flex items-center gap-1 content-base text-default-secondary">
                {run.flow_id ? <Icon name="workflow" className="h-3.5 w-3.5" /> : <Icon name="bot" className="h-3.5 w-3.5" />}
                {evaluationSubjectPath(run) ? (
                  <span className="inline-flex items-center gap-1">
                    <span>{run.agent_name || run.agent_slug}</span>
                    <Tip content={t_i18n(run.flow_id ? "Open flow {name} in a new tab" : "Open agent {name} in a new tab", { name: run.agent_name || run.agent_slug })}>
                      <a
                        href={withBasePath(evaluationSubjectPath(run) ?? "")}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center hover:text-default-primary transition-colors"
                        aria-label={t_i18n(run.flow_id ? "Open flow {name} in a new tab" : "Open agent {name} in a new tab", { name: run.agent_name || run.agent_slug })}
                      >
                        <Icon name="external-link" className="h-2.5 w-2.5 opacity-70" />
                      </a>
                    </Tip>
                  </span>
                ) : (
                  <span>{run.agent_name || run.agent_slug}</span>
                )}
              </div>
              <span className="text-default-secondary">·</span>
              <div className="flex items-center gap-1 content-base text-default-secondary">
                <Cpu className="h-3.5 w-3.5" />
                {run.model_id === MODEL_INDEPENDENT ? (
                  <InfoLabel content={t_i18n(EVALUATION_TERMS.modelIndependent)}>{formatModelLabel(run.model_id, t_i18n)}</InfoLabel>
                ) : (
                  <span>{formatModelLabel(run.model_id, t_i18n)}</span>
                )}
                {run.is_default_model && (
                  <InfoLabel content={t_i18n(EVALUATION_TERMS.agentDefaultModel)} className="content-caption text-accent">
                    {t_i18n("(default)")}
                  </InfoLabel>
                )}
              </div>
              {statusConfig && (
                <Badge variant={statusConfig.badge}>
                  {StatusIcon && <StatusIcon className={cn("h-3 w-3 mr-1", run.status === "running" && "animate-spin")} />}
                  {t_i18n(statusConfig.label)}
                </Badge>
              )}
              {run.held_reason && <HeldBadge reason={run.held_reason} />}
              <InfoLabel content={t_i18n(triggerNote(run.trigger_reason))}>
                <Badge variant="outline" className="content-caption">
                  {t_i18n(EVALUATION_TRIGGER_LABELS[run.trigger_reason] || run.trigger_reason)}
                </Badge>
              </InfoLabel>
              <RunModeBadge run={run} className="content-caption" />
              <PromptGuardBadge run={run} className="content-caption" />
              <ToolApprovalBadge run={run} className="content-caption" />
              <PlatformErrorBadge run={run} className="content-caption" />
        </>
      }
      /* Version provenance on its own line, so the header row stays
         legible: what ran above, which versions below. */
      links={
            (hasVersionChips || reviewable) && (
            <div className="flex items-center gap-x-3 gap-y-1 flex-wrap">
            {hasVersionChips && (
            <div className="flex items-center gap-1 flex-wrap">
                <RunVersionChips run={run} />
                {!!run.pinned_dataset_versions && Object.keys(run.pinned_dataset_versions).length > 0 && (
                  <InfoLabel
                    content={t_i18n(
                      run.has_dataset_drift
                        ? "Pinned dataset version {versions}: the dataset snapshot this run was scored against. The dataset has changed since."
                        : "Pinned dataset version {versions}: the dataset snapshot this run was scored against.",
                      { versions: Object.values(run.pinned_dataset_versions).map((v) => `v${v}`).join(", ") },
                    )}
                    className={cn(
                      "inline-flex items-center gap-0.5 content-caption font-mono-plex rounded-sm px-1 py-0.5 leading-none border",
                      run.has_dataset_drift
                        ? "bg-feedback-alert-primary/10 text-feedback-warning-tertiary border-feedback-alert-primary/20"
                        : "bg-accent/10 text-accent border-accent/20",
                    )}
                  >
                    <Icon name="history" className="h-2.5 w-2.5" />{Object.entries(run.pinned_dataset_versions).map(([, v]) => `v${v}`).join(",")}
                  </InfoLabel>
                )}
                {/* Metric suite version. A null on a completed run shows
                    as an explicit unknown: the run predates the record, and its
                    scores cannot be attributed to a suite version. */}
                {showsMetricSuite && (
                  <InfoLabel
                    content={run.metric_suite_version
                      ? t_i18n("The version of the metric suite that computed this run's quality and performance metrics. Judge Quality does not come from it.")
                      : t_i18n("The metric suite version was not recorded for this run, so its quality and performance metrics cannot be tied to a version.")}
                    className={cn(
                      "inline-flex items-center gap-0.5 content-caption font-mono-plex rounded-sm px-1 py-0.5 leading-none border",
                      run.metric_suite_version
                        ? "bg-accent/10 text-accent/80 border-accent/20"
                        : "bg-elevation-highlight text-default-secondary border-elevation-subtle-soft",
                    )}
                  >
                    <Icon name="scale" className="h-2.5 w-2.5" />
                    {run.metric_suite_version ? `v${run.metric_suite_version}` : t_i18n("unknown")}
                  </InfoLabel>
                )}
            </div>
            )}
            {/* A completed STIX bundle run opens in the run review: its figures over
                every report, then each report object by object. */}
            {reviewable && (
              <Link
                to={`/evaluations/review?run=${run.id}`}
                className="inline-flex items-center gap-1.5 rounded-sm content-compact font-medium text-accent hover:underline focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-focus"
              >
                <Icon name="file-search" size={16} />
                {t_i18n("Review this run")}
              </Link>
            )}
            </div>
            )
      }
      /* items-stretch, not items-center: cells differ in height (N/A vs a
         full score), and centring them misaligns the column labels. */
      actions={
        <div className="flex items-stretch pr-4">
          <div className="w-[150px] text-center border-l border-elevation-subtle-soft px-2.5 py-2.5">
            <p className="content-caption font-medium text-default-secondary uppercase tracking-wider whitespace-nowrap mb-1">
              <InfoLabel content={t_i18n(judgeHeadline(run).note)}>{t_i18n(judgeHeadline(run).label)}</InfoLabel>
            </p>
            {(() => {
              const val = run.score;
              const color = headlineColorClass(val);
              if (run.status === "running") {
                return <div className="flex justify-center mt-1.5 text-default-secondary"><Spinner size="sm" tone="inherit" label={t_i18n("Running")} /></div>;
              }
              if (val != null) {
                return (
                  <>
                    <span className={cn("text-lg font-bold font-sans-geologica", color)}>{val}</span>
                    <span className="content-caption text-default-secondary ml-0.5">/100</span>
                  </>
                );
              }
              if (run.status === "completed") {
                return (
                  <InfoLabel content={t_i18n(...judgeNaNote(run))} className="content-base leading-7 text-default-secondary italic font-sans-geologica">
                    {t_i18n("N/A")}
                  </InfoLabel>
                );
              }
              return <span className="text-lg font-bold font-sans-geologica text-default-secondary">—</span>;
            })()}
          </div>
          {/* Overall Quality: composed from the agent family's
              deterministic quality metrics, so its N/A reason is about those
              metrics, not the judge, which has its own headline. */}
          <div className="w-[150px] text-center border-l border-elevation-subtle-soft px-2.5 py-2.5">
            <p className="content-caption font-medium text-default-secondary uppercase tracking-wider whitespace-nowrap mb-1">
              <InfoLabel content={t_i18n(qualityHeadline(run).note)}>{t_i18n(qualityHeadline(run).label)}</InfoLabel>
            </p>
            {(() => {
              const q = qualityHeadline(run);
              if (run.status === "running") {
                return <div className="flex justify-center mt-1.5 text-default-secondary"><Spinner size="sm" tone="inherit" label={t_i18n("Running")} /></div>;
              }
              const coverage = partialCoverage(run);
              if (q.value !== null) {
                return (
                  <>
                    <InfoLabel
                      content={headlineTip(q, t_i18n)}
                      className={cn("text-lg font-bold font-sans-geologica", headlineColorClass(q.value))}
                    >
                      {q.value}
                    </InfoLabel>
                    <span className="content-caption text-default-secondary ml-0.5">/100</span>
                    {coverage && (
                      <p className="content-caption leading-tight text-feedback-warning-primary">
                        <InfoLabel content={<CoverageReasons leftOut={coverage.left_out} />}>
                          {t_i18n("all metrics on {counted} of {entries} entries", { counted: coverage.counted, entries: coverage.entries })}
                        </InfoLabel>
                      </p>
                    )}
                  </>
                );
              }
              if (run.status === "completed") {
                return (
                  <InfoLabel
                    content={coverage ? <CoverageReasons leftOut={coverage.left_out} /> : t_i18n(naReason("quality", run.status, run))}
                    className="content-base leading-7 text-default-secondary italic font-sans-geologica"
                  >
                    {t_i18n("N/A")}
                  </InfoLabel>
                );
              }
              return <span className="text-lg font-bold font-sans-geologica text-default-secondary">—</span>;
            })()}
          </div>
          {/* Overall Performance: comparative within this evaluation,
              100 means "fastest of these runs", as the tooltip says. */}
          <div className="w-[150px] text-center border-l border-elevation-subtle-soft px-2.5 py-2.5">
            {(() => {
              const perf = performanceHeadline(run);
              return (
                <>
                  <p className="content-caption font-medium text-default-secondary uppercase tracking-wider whitespace-nowrap mb-1">
                    <InfoLabel content={t_i18n(perf.note)}>{t_i18n(perf.label)}</InfoLabel>
                  </p>
                  {run.status === "running" ? (
                    <div className="flex justify-center mt-1.5 text-default-secondary"><Spinner size="sm" tone="inherit" label={t_i18n("Running")} /></div>
                  ) : perf.value != null ? (
                    <InfoLabel content={headlineTip(perf, t_i18n)}>
                      <span className={cn("text-lg font-bold font-sans-geologica", headlineColorClass(perf.value))}>{perf.value}</span>
                      <span className="content-caption text-default-secondary ml-0.5">/100</span>
                    </InfoLabel>
                  ) : run.status === "completed" ? (
                    <InfoLabel
                      content={t_i18n(naReason("performance", run.status, run))}
                      className="content-base leading-7 text-default-secondary italic font-sans-geologica"
                    >
                      {t_i18n("N/A")}
                    </InfoLabel>
                  ) : (
                    <span className="text-lg font-bold font-sans-geologica text-default-secondary">—</span>
                  )}
                </>
              );
            })()}
          </div>
          <div className="w-[150px] text-center border-l border-elevation-subtle-soft px-2.5 py-2.5">
            <p className="content-caption font-medium text-default-secondary uppercase tracking-wider whitespace-nowrap mb-1">
              <InfoLabel content={t_i18n(EVALUATION_TERMS.runDuration)}>{t_i18n("Duration")}</InfoLabel>
            </p>
            {run.duration_seconds != null ? (
              <>
                <span className="text-lg font-bold text-default-primary font-sans-geologica">{run.duration_seconds.toFixed(1)}</span>
                <span className="content-caption text-default-secondary ml-0.5">s</span>
              </>
            ) : (
              <span className="text-lg font-bold font-sans-geologica text-default-secondary">—</span>
            )}
          </div>
        </div>
      }
    />
  );
}
