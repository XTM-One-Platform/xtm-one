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

// One entry of the run: its answer, expected answer, scores, metrics and execution chain.

import { Link } from "react-router-dom";
import { Icon, type IconName } from "@filigran/design-system";
import { useState, useMemo } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkBreaks from "remark-breaks";
import { Badge } from "@/components/ui/badge";
import { FallbackEntryBadge } from "@/components/evaluation/run-mode-badge";
import { NeededApprovalBadge } from "@/components/evaluation/tool-approval-badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Tip } from "@/components/ui/tooltip";
import { InfoLabel } from "@/components/ui/info-tip";
import { EVALUATION_TERMS } from "@/lib/evaluation-glossary";
import { cn } from "@/lib/utils";
import { useFormatter } from "@/i18n";
import { EVALUATION_SUB_SCORES, REUSE_BADGE_CONFIG, headlineColorClass } from "@/lib/constants";
import { type EvaluationResult, type JsonFieldAccuracyDetail, type ExtractedPrediction, type ExtractionFailure, EXTRACTION_FAILED_KEY } from "@/types";
import { Hash, Gavel } from "./glyphs";
import { AgentOutput, CopyButton, DownloadButton, ExtractedPredictionPanel, SubScoreBar } from "./entry-output";
import { detectOutputFormat } from "./output-format";
import { JsonFieldBreakdown } from "./json-field-breakdown";
import { JudgeTraceDialog, ReplayJudgeButton } from "./judge";
import type { TraceForDialog } from "./judge";
import { RUN_PAGE_NOTES } from "./notes";
import { ExtractionFailureNotice, QualityNotes } from "./quality-notes";
import { ResultMetricsStrip } from "./result-metrics-strip";

export function ResultRow({ runId, result, index, judgeEnabled, evaluationSlug, runDate, bundleReview = false, entryKey }: { runId: string; result: EvaluationResult; index: number; judgeEnabled: boolean; evaluationSlug: string; runDate: string; bundleReview?: boolean; entryKey?: string }) {
  const { t_i18n, intl } = useFormatter();
  const [expanded, setExpanded] = useState(false);
  const [showJudge, setShowJudge] = useState(false);
  const [judgeTrace, setJudgeTrace] = useState<TraceForDialog | null>(null);
  const subScores = result.sub_scores as Record<string, number>;
  const executionDetails = result.execution_details;
  const executionTraces = executionDetails?.traces ?? [];
  const hasExecutionTimeline = executionTraces.length > 0 || executionDetails?.agent_duration_ms != null;

  // Read only from a `scored` outcome: an `unavailable` or `skipped` one carries no
  // fields, and an empty breakdown would suggest the answer was measured.
  const fieldAccuracyDetail = useMemo<JsonFieldAccuracyDetail | null>(() => {
    const outcome = result.execution_details?.metric_results?.["json.field_accuracy"];
    if (!outcome || outcome.status !== "scored") return null;
    return (outcome.detail as JsonFieldAccuracyDetail | undefined) ?? null;
  }, [result.execution_details]);

  // The model calls the provider refused although an answer came: a platform error whose
  // answer is still judged and scored, for information only.
  const refusedCalls = result.execution_anomaly_kind === "platform_error" ? (result.execution_details?.refused_model_calls ?? null) : null;

  // One of three mutually exclusive anomaly badges (confirmation-seeking,
  // platform error, transient error), or none.
  const anomalyBadge = useMemo(() => {
    if (!result.is_execution_anomaly) return null;
    if (refusedCalls) {
      const refused = Object.values(refusedCalls.causes).reduce((sum, n) => sum + n, 0);
      return {
        label: t_i18n("For information only"),
        tooltip: t_i18n(
          "{refused} of the {total} model calls of this run were refused (a rejected key, a spent budget, quota or licence), so the answer measures that refusal, not the model. Excluded from run scores and comparisons; its scores are shown for information only.",
          { refused, total: refusedCalls.model_calls },
        ),
      };
    }
    if (result.execution_anomaly_kind === "confirmation_seeking") {
      return {
        label: t_i18n("Confirmation-seeking"),
        tooltip: judgeEnabled
          ? t_i18n("The agent asked for confirmation or offered options instead of completing the task autonomously. This result is still judged and counted toward run scores.")
          : t_i18n("The agent asked for confirmation or offered options instead of completing the task autonomously. This result still counts toward run scores (judging is off for this run)."),
      };
    }
    if (result.execution_anomaly_kind === "platform_error") {
      return {
        label: t_i18n("Anomaly"),
        tooltip: t_i18n("The platform could not run the agent (configuration, licence, quota or a platform error), so the entry says nothing about the agent. Excluded from run scores."),
      };
    }
    return {
      label: t_i18n("Anomaly"),
      tooltip: t_i18n("A transient execution or provider error surfaced as the output (timeout, tool crash). Excluded from run scores."),
    };
  }, [result.is_execution_anomaly, result.execution_anomaly_kind, refusedCalls, judgeEnabled, t_i18n]);

  // Shown in the collapsed row header too: a failed extraction with no marker
  // reads like "not scored yet" or a genuine zero. The extracted value is
  // what was scored, so a surprising score can be traced to the answer or to the
  // extraction chain.
  const extractedPrediction = useMemo<ExtractedPrediction | null>(
    () => result.execution_details?.extracted_prediction ?? null,
    [result.execution_details],
  );

  const extractionFailure = useMemo<ExtractionFailure | null>(
    () =>
      (result.execution_details?.metric_results?.[EXTRACTION_FAILED_KEY]
        ?.error as ExtractionFailure | undefined) ?? null,
    [result.execution_details],
  );

  return (
    <Card className="layer-1 bg-elevation-default backdrop-blur-sm border-elevation-subtle-soft">
      <CardContent className="p-4">
        {/* The toggle is a button, so the entry opens from the keyboard; the badges
            stay outside it, each a tab stop of its own. */}
        <div className="flex items-center gap-3">
          <button
            type="button"
            onClick={() => setExpanded(!expanded)}
            aria-expanded={expanded}
            className="flex min-w-0 flex-1 items-center gap-3 text-left rounded-sm focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-focus"
          >
            {expanded ? (
              <Icon name="chevron-down" className="h-4 w-4 text-default-secondary shrink-0" />
            ) : (
              <Icon name="chevron-right" className="h-4 w-4 text-default-secondary shrink-0" />
            )}
            <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-sm bg-elevation-hover content-caption font-mono-plex text-default-secondary">{index + 1}</span>
            {result.files && result.files.length > 0 && (
              <span className="flex items-center gap-1 shrink-0">
                {result.files.map((f) => (
                  <span key={f.id} className="inline-flex items-center gap-1 rounded-sm border border-transparent bg-elevation-hover px-2 py-0.5 text-[11px] text-default-secondary">
                    <Icon name="paperclip" className="h-2.5 w-2.5" />
                    <span className="max-w-[100px] truncate">{f.filename}</span>
                  </span>
                ))}
              </span>
            )}
            <span className="min-w-0 content-base line-clamp-1">{result.description || result.input_prompt}</span>
          </button>
          <div className="flex shrink-0 items-center gap-2">
            {/* A STIX bundle answer opens in the bundle review, object by object: on the
                entry's own line, so no entry has to be unfolded to find it. */}
            {bundleReview && (
              <Link
                to={entryKey ? `/evaluations/review?run=${runId}&entry=${encodeURIComponent(entryKey)}` : `/evaluations/review?results=${result.id}`}
                className="inline-flex items-center gap-1.5 rounded-sm content-compact font-medium text-accent hover:underline focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-focus"
              >
                <Icon name="file-search" size={16} />
                {t_i18n("Review bundle")}
              </Link>
            )}
            {result.fell_back_to_llm_only && <FallbackEntryBadge />}
            <NeededApprovalBadge tools={result.execution_details?.approval_required_tools} />
            {result.is_reused && (
              <InfoLabel content={t_i18n(EVALUATION_TERMS.reusedEntry)}>
                <Badge className={cn("shrink-0 gap-1 text-[9px]", REUSE_BADGE_CONFIG.reused.color, REUSE_BADGE_CONFIG.reused.bg)}>
                  <Icon name="repeat" className="h-2.5 w-2.5" />
                  {t_i18n("Reused")}
                </Badge>
              </InfoLabel>
            )}
            {anomalyBadge && (
              <InfoLabel content={anomalyBadge.tooltip}>
                <Badge className="shrink-0 gap-1 text-[9px] text-feedback-warning-tertiary bg-feedback-alert-primary/10">
                  <Icon name="triangle-alert" className="h-2.5 w-2.5" />
                  {anomalyBadge.label}
                </Badge>
              </InfoLabel>
            )}
            {result.is_judge_failure && (
              <InfoLabel content={t_i18n("The LLM judge did not return a complete, gradeable verdict (parse failure, truncation, or missing sub-score). Excluded from run scores.")}>
                <Badge className="shrink-0 gap-1 text-[9px] text-feedback-error-primary bg-feedback-error-primary/10">
                  <Gavel className="h-2.5 w-2.5" />
                  {t_i18n("Judge failure")}
                </Badge>
              </InfoLabel>
            )}
            {extractionFailure && (
              <InfoLabel content={t_i18n("The configured extractor could not produce something to score. When the agent's answer caused it, the entry's quality metrics score 0; when the extractor's configuration did, the entry is left out of Overall Quality. Unfold the entry for the reason and the operation that failed.")}>
                <Badge className="shrink-0 gap-1 text-[9px] text-feedback-warning-tertiary bg-feedback-alert-primary/10">
                  <Icon name="triangle-alert" className="h-2.5 w-2.5" />
                  {t_i18n("Extraction failed")}
                </Badge>
              </InfoLabel>
            )}
          </div>
          {/* An entry shows only what was measured on it. Overall
              Quality and Overall Performance aggregate across entries (and,
              for performance, across runs), so they have no per-entry value. */}
          <div className="flex items-stretch shrink-0">
            <div className="w-[120px] text-center border-l border-elevation-subtle-soft px-2.5 py-2.5">
              <p className="content-caption font-medium text-default-secondary uppercase tracking-wider mb-1">
                <InfoLabel content={t_i18n(EVALUATION_TERMS.entryJudgeScore)}>{t_i18n("Judge Score")}</InfoLabel>
              </p>
              {(() => {
                // `evaluation_results.score` is NOT NULL, so a judge-off entry
                // stores 0.0, which must not print as a real zero. `judgeEnabled`
                // is the run's own state: a rescore can turn the judge off.
                // An answer scored for information only shows its verdict, marked so.
                const excluded =
                  result.is_judge_failure ||
                  result.execution_anomaly_kind === "transient_error" ||
                  (result.execution_anomaly_kind === "platform_error" && !refusedCalls);
                const val = excluded || !judgeEnabled ? null : result.score;
                const reason = excluded
                  ? t_i18n("Excluded from scoring: see the badge on this entry.")
                  : !judgeEnabled
                    ? t_i18n("The LLM judge was not enabled for this run.")
                    : t_i18n("Not measured for this entry.");
                return (
                  <>
                    {val == null ? (
                      <InfoLabel content={reason} className="content-base leading-7 text-default-secondary italic font-sans-geologica">
                        {t_i18n("N/A")}
                      </InfoLabel>
                    ) : refusedCalls ? (
                      <InfoLabel content={t_i18n("For information only: not counted in the run's scores.")}>
                        <span className="text-lg font-bold font-sans-geologica text-default-secondary">({val})</span>
                        <span className="content-caption text-default-secondary ml-0.5">/100</span>
                      </InfoLabel>
                    ) : (
                      <>
                        <span className={cn("text-lg font-bold font-sans-geologica", headlineColorClass(val))}>{val}</span>
                        <span className="content-caption text-default-secondary ml-0.5">/100</span>
                      </>
                    )}
                  </>
                );
              })()}
            </div>
            <div className="w-[120px] text-center border-l border-elevation-subtle-soft px-2.5 py-2.5">
              <p className="content-caption font-medium text-default-secondary uppercase tracking-wider mb-1">
                <InfoLabel content={t_i18n(EVALUATION_TERMS.entryDuration)}>{t_i18n("Duration")}</InfoLabel>
              </p>
              {/* Elapsed seconds, not a score: performance is normalised
                  across runs, so an entry has no 0-100 rank. */}
              {result.duration_seconds != null ? (
                <>
                  <span className="text-lg font-bold text-default-primary font-sans-geologica">{result.duration_seconds.toFixed(1)}</span>
                  <span className="content-caption text-default-secondary ml-0.5">s</span>
                </>
              ) : (
                <span className="text-lg font-bold font-sans-geologica text-default-secondary">—</span>
              )}
            </div>
          </div>
        </div>

        {expanded && (
          <div className="mt-4 space-y-4 pl-14">
            {result.is_reused && (
              <div className="flex items-start gap-3 rounded-sm border border-feedback-success-primary/30 bg-feedback-success-primary/[0.06] px-3 py-2">
                <Icon name="repeat" className="h-3.5 w-3.5 text-feedback-success-primary shrink-0 mt-0.5" />
                <div className="min-w-0 content-compact">
                  <p className="font-medium text-feedback-success-primary">{t_i18n("Reused prediction")}</p>
                  <p className="text-feedback-success-primary/70 mt-0.5 break-words">
                    {t_i18n(EVALUATION_TERMS.reusedEntry)}
                    {result.reused_from_result_id && (
                      <>
                        {" "}{t_i18n("Source result:")}{" "}
                        <code className="font-mono-plex text-feedback-success-primary/90">{result.reused_from_result_id}</code>
                      </>
                    )}
                  </p>
                </div>
              </div>
            )}
            <ExtractionFailureNotice
              failure={extractionFailure}
              metricResults={result.execution_details?.metric_results ?? null}
            />
            <QualityNotes
              metricResults={result.execution_details?.metric_results ?? null}
              runId={runId}
              resultId={result.id}
            />
            <ResultMetricsStrip
              runId={runId}
              resultId={result.id}
              metricResults={result.execution_details?.metric_results ?? null}
            />
            {/* Raw output, extracted value and ground truth side by side: it tells
                an author whether to reprompt the agent or repair the chain. */}
            <div
              className={cn(
                "grid gap-4 items-stretch",
                extractedPrediction ? "grid-cols-1 lg:grid-cols-3" : "grid-cols-2",
              )}
            >
              <div className="flex flex-col">
                <div className="flex items-center justify-between mb-1">
                  <h4 className="content-compact font-medium text-default-secondary uppercase tracking-wider">{t_i18n("Agent Output")}</h4>
                  <div className="flex items-center gap-2">
                    <InfoLabel content={t_i18n(RUN_PAGE_NOTES.outputFormat)}>
                      <Badge variant="outline" className="text-[9px]">
                        {detectOutputFormat(result.agent_output).toUpperCase()}
                      </Badge>
                    </InfoLabel>
                    <DownloadButton text={result.agent_output} format={detectOutputFormat(result.agent_output)} filename={`${evaluationSlug}_${runDate}_agent-output-${index + 1}`} />
                    <CopyButton text={result.agent_output} />
                  </div>
                </div>
                <div className="flex-1"><AgentOutput text={result.agent_output} /></div>
              </div>
              {extractedPrediction && (
                <ExtractedPredictionPanel
                  extracted={extractedPrediction}
                  filename={`${evaluationSlug}_${runDate}_extracted-${index + 1}`}
                />
              )}
              <div className="flex flex-col">
                <div className="flex items-center justify-between mb-1">
                  <h4 className="content-compact font-medium text-default-secondary uppercase tracking-wider">
                    <InfoLabel content={t_i18n(EVALUATION_TERMS.expectedAnswer)}>{t_i18n("Expected Answer")}</InfoLabel>
                  </h4>
                  <div className="flex items-center gap-2">
                    {result.expected_answer && (
                      <>
                        <InfoLabel content={t_i18n(RUN_PAGE_NOTES.outputFormat)}>
                          <Badge variant="outline" className="text-[9px]">
                            {detectOutputFormat(result.expected_answer).toUpperCase()}
                          </Badge>
                        </InfoLabel>
                        <DownloadButton text={result.expected_answer} format={detectOutputFormat(result.expected_answer)} filename={`${evaluationSlug}_${runDate}_expected-answer-${index + 1}`} />
                        <CopyButton text={result.expected_answer} />
                      </>
                    )}
                  </div>
                </div>
                <div className="flex-1">
                  {result.expected_answer ? (
                    <AgentOutput text={result.expected_answer} />
                  ) : (
                    <div className="bg-elevation-hover rounded-sm p-3 content-base text-default-secondary">—</div>
                  )}
                </div>
              </div>
            </div>

            {/* Per-field JSON breakdown: which field cost the points. */}
            <JsonFieldBreakdown detail={fieldAccuracyDetail} />

            <div className="space-y-2">
              <h4 className="content-compact font-medium text-default-secondary uppercase tracking-wider">
                <InfoLabel content={t_i18n(EVALUATION_TERMS.judgeSubScores)}>{t_i18n("Sub-Scores")}</InfoLabel>
              </h4>
              {EVALUATION_SUB_SCORES.map((s) => (
                <SubScoreBar key={s.key} subScoreKey={s.key} label={t_i18n(s.label)} value={subScores[s.key]} color={s.color} />
              ))}
            </div>
            {result.evaluator_reasoning && (
              <div>
                <div className="flex items-center justify-between mb-1">
                  <h4 className="content-compact font-medium text-default-secondary uppercase tracking-wider">{t_i18n("Judge Reasoning")}</h4>
                  <div className="flex items-center gap-1">
                    <Tip content={t_i18n("Open the judge reasoning in a larger view")}>
                      <Button aria-label={t_i18n("Open the judge reasoning in a larger view")} variant="ghost" size="sm" className="h-6 w-6 p-0" onClick={() => setShowJudge(true)}>
                        <Icon name="scale" className="h-3 w-3" />
                      </Button>
                    </Tip>
                    <ReplayJudgeButton runId={runId} result={result} />
                    <CopyButton text={result.evaluator_reasoning} />
                  </div>
                </div>
                <div className="bg-elevation-hover rounded-sm p-3 max-h-48 overflow-auto prose prose-invert prose-sm max-w-none prose-p:text-default-secondary prose-p:my-2 prose-p:whitespace-pre-line prose-headings:text-default-primary prose-headings:mt-3 prose-headings:mb-1 prose-strong:text-default-primary prose-li:text-default-secondary prose-li:whitespace-pre-line prose-ul:my-2 prose-ol:my-2">
                  <ReactMarkdown remarkPlugins={[remarkGfm, remarkBreaks]}>{result.evaluator_reasoning}</ReactMarkdown>
                </div>
              </div>
            )}

            {/* Execution Timing: only on a result that recorded a timeline or an agent duration */}
            {executionDetails && hasExecutionTimeline && (() => {
              const d = executionDetails;
              const traces = executionTraces;
              const TRACE_COLORS: Record<string, { bg: string; text: string; glyph: IconName }> = {
                llm: { bg: "bg-accent/20", text: "text-accent", glyph: "brain" },
                tool: { bg: "bg-feedback-alert-primary/20", text: "text-feedback-warning-primary", glyph: "wrench" },
                judge: { bg: "bg-filigran-ia-primary/20", text: "text-filigran-ia-primary", glyph: "zap" },
                // The judge did not run on the entry: judge-side, never the agent's.
                judge_skipped: { bg: "bg-filigran-ia-primary/20", text: "text-filigran-ia-primary", glyph: "zap" },
                // The agent held on the tasks it spawned: no call, so no details.
                wait: { bg: "bg-elevation-hover", text: "text-default-secondary", glyph: "hourglass" },
              };

              return (
                <div className="space-y-3">
                  {/* Summary KPIs */}
                  <div className="flex items-center gap-4">
                    <h4 className="content-compact font-medium text-default-secondary uppercase tracking-wider">{t_i18n("Execution")}</h4>
                    <div className="flex items-center gap-3 content-caption">
                      <InfoLabel content={t_i18n(EVALUATION_TERMS.agentTime)} className="flex items-center gap-1 text-accent"><Icon name="clock" className="h-3 w-3" /> {t_i18n("Agent: {duration}s", { duration: ((d.agent_duration_ms ?? 0) / 1000).toFixed(2) })}</InfoLabel>
                      {d.judge_duration_ms != null && <InfoLabel content={t_i18n(EVALUATION_TERMS.judgeTime)} className="flex items-center gap-1 text-filigran-ia-primary"><Icon name="clock" className="h-3 w-3" /> {t_i18n("Judge: {duration}s", { duration: (d.judge_duration_ms / 1000).toFixed(2) })}</InfoLabel>}
                      <InfoLabel content={t_i18n(EVALUATION_TERMS.totalTime)} className="text-default-secondary">{t_i18n("Total: {duration}s", { duration: ((d.total_duration_ms ?? 0) / 1000).toFixed(2) })}</InfoLabel>
                      {d.ttft_ms != null && <InfoLabel content={t_i18n(EVALUATION_TERMS.ttft)} className="flex items-center gap-1 text-feedback-success-primary"><Icon name="zap" className="h-3 w-3" /> {t_i18n("TTFT: {duration}ms", { duration: d.ttft_ms })}</InfoLabel>}
                    </div>
                  </div>

                  {/* Gantt diagram */}
                  <div className="rounded-sm border border-elevation-subtle-soft bg-elevation-hover p-3">
                    {/* Pointer-only on purpose: every segment is a step the Timeline below
                        lists, keyboard-reachable, with the same description and duration. */}
                    <div className="flex h-6 rounded-sm overflow-hidden" aria-hidden="true">
                      {(() => {
                        const agentTraces = traces.filter((t) => t.type !== "judge" && t.type !== "judge_skipped");
                        const agentTotal = agentTraces.reduce((s, t) => s + t.duration_ms, 0) || 1;
                        return agentTraces.map((t, i) => {
                          const pct = Math.max(1, (t.duration_ms / agentTotal) * 100);
                          const cfg = TRACE_COLORS[t.type] || TRACE_COLORS.llm;
                          return (
                            <Tip key={i} content={`${t.description} — ${t.duration_ms}ms`}>
                              <div className={cn("h-full transition-opacity hover:opacity-80 border-r border-elevation-subtle-soft last:border-0", cfg.bg)} style={{ width: `${pct}%` }} />
                            </Tip>
                          );
                        });
                      })()}
                    </div>
                    {/* Legend */}
                    <div className="flex items-center gap-3 mt-2">
                      <div className="flex items-center gap-1"><div className="w-3 h-2 rounded-sm bg-accent/20" /><span className="text-[9px] text-default-secondary">{t_i18n("LLM")}</span></div>
                      <div className="flex items-center gap-1"><div className="w-3 h-2 rounded-sm bg-feedback-alert-primary/20" /><span className="text-[9px] text-default-secondary">{t_i18n("Tool")}</span></div>
                      {traces.some((t) => t.type === "wait") && (
                        <div className="flex items-center gap-1"><div className="w-3 h-2 rounded-sm bg-elevation-hover" /><InfoLabel content={t_i18n(RUN_PAGE_NOTES.waiting)} className="text-[9px] text-default-secondary">{t_i18n("Waiting")}</InfoLabel></div>
                      )}
                    </div>
                  </div>

                  {/* Timeline detail list */}
                  <div className="space-y-2">
                    <h5 className="content-caption font-medium text-default-secondary uppercase tracking-wider">{t_i18n("Timeline")}</h5>
                    <div className="space-y-2">
                      {(() => {
                        let elapsed = 0;
                        return traces.map((t, i) => {
                          const cfg = TRACE_COLORS[t.type] || TRACE_COLORS.llm;
                          const traceUsage = (t.usage || {}) as Record<string, number>;
                          const inTok = traceUsage.input_tokens ?? traceUsage.prompt_tokens ?? null;
                          const outTok = traceUsage.output_tokens ?? traceUsage.completion_tokens ?? null;
                          const isMaxTok = t.stop_reason === "max_tokens";
                          const hasDetails = !!(t.system_prompt || t.user_prompt || t.raw_response || t.tool_input || t.tool_output || inTok != null || outTok != null || t.stop_reason);
                          const canOpenDetails = t.type === "llm" || t.type === "tool" || hasDetails;
                          const startedAtMs = elapsed;
                          elapsed += t.duration_ms || 0;
                          const phase = t.phase ? String(t.phase).toUpperCase() : null;
                          const openDetails = () =>
                            setJudgeTrace({
                              ...(t as TraceForDialog),
                              result_id: result.id,
                              trace_index: i,
                            });
                          return (
                            // A click anywhere on the row opens its details, as before; the
                            // Details button inside is the keyboard's way to it.
                            <div
                              key={i}
                              onClick={
                                canOpenDetails
                                  ? (e) => {
                                      // Not from a control or an explanation inside the row (its
                                      // tooltip is a React child too), nor the end of a text selection.
                                      const target = e.target as Element;
                                      if (target.closest('button, a, [tabindex="0"], [role="tooltip"]')) return;
                                      if (window.getSelection()?.toString()) return;
                                      openDetails();
                                    }
                                  : undefined
                              }
                              className={cn(
                                "rounded-sm border border-elevation-subtle-soft bg-elevation-hover p-2.5",
                                canOpenDetails && "cursor-pointer hover:bg-elevation-highlight transition-colors",
                                isMaxTok && "border-feedback-alert-primary/20"
                              )}
                            >
                              <div className="flex items-start gap-2">
                                <span className="mt-0.5 inline-flex h-5 min-w-5 items-center justify-center rounded-sm bg-elevation-hover px-1 content-caption font-mono-plex text-default-secondary">
                                  {i + 1}
                                </span>
                                <span className={cn("mt-0.5 flex h-5 w-5 items-center justify-center rounded-sm shrink-0", cfg.bg)}>
                                  <Icon name={cfg.glyph} className={cn("h-3 w-3", cfg.text)} />
                                </span>
                                <div className="min-w-0 flex-1">
                                  <p className="content-compact text-default-primary leading-snug break-words">{t.description}</p>
                                  <div className="mt-1 flex flex-wrap items-center gap-1.5">
                                    <InfoLabel content={t_i18n(EVALUATION_TERMS.stepStart)}>
                                      <Badge variant="outline" className="text-[9px]">T+{startedAtMs}ms</Badge>
                                    </InfoLabel>
                                    <Badge variant="outline" className="text-[9px]">{t.duration_ms}ms</Badge>
                                    {phase && (
                                      <InfoLabel content={t_i18n(RUN_PAGE_NOTES.phase)}>
                                        <Badge variant="outline" className="text-[9px] text-accent border-accent/30">{phase}</Badge>
                                      </InfoLabel>
                                    )}
                                    {t.tool_name && <Badge variant="outline" className="text-[9px]">{t.tool_name}</Badge>}
                                    {t.model && <Badge variant="outline" className="text-[9px]">{t.model}</Badge>}
                                    {inTok != null && (
                                      <InfoLabel content={t_i18n(RUN_PAGE_NOTES.inputTokens)}>
                                        <Badge variant="outline" className="text-[9px] text-accent border-accent/30"><Hash className="h-2.5 w-2.5 mr-0.5" />{t_i18n("{count} in", { count: intl.formatNumber(inTok) })}</Badge>
                                      </InfoLabel>
                                    )}
                                    {outTok != null && (
                                      <InfoLabel content={t_i18n(RUN_PAGE_NOTES.outputTokens)}>
                                        <Badge variant="outline" className={cn("text-[9px]", isMaxTok ? "text-feedback-warning-primary border-feedback-alert-primary/30" : "text-feedback-success-primary border-feedback-success-primary/30")}><Hash className="h-2.5 w-2.5 mr-0.5" />{t_i18n("{count} out", { count: intl.formatNumber(outTok) })}</Badge>
                                      </InfoLabel>
                                    )}
                                    {isMaxTok && (
                                      <InfoLabel content={t_i18n(RUN_PAGE_NOTES.maxTokensBadge)}>
                                        <Badge variant="outline" className="text-[9px] text-feedback-warning-primary border-feedback-alert-primary/30 flex items-center gap-0.5"><Icon name="circle-stop" className="h-2.5 w-2.5" />max_tokens</Badge>
                                      </InfoLabel>
                                    )}
                                    {canOpenDetails && (
                                      <Tip content={t_i18n(RUN_PAGE_NOTES.stepDetails)}>
                                        <button
                                          type="button"
                                          onClick={openDetails}
                                          className="rounded-sm border border-filigran-ia-primary/30 px-1.5 text-[9px] font-medium text-filigran-ia-primary hover:bg-elevation-highlight focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-focus"
                                        >
                                          {t_i18n("Details")}
                                        </button>
                                      </Tip>
                                    )}
                                  </div>
                                </div>
                              </div>
                            </div>
                          );
                        });
                      })()}
                    </div>
                  </div>
                </div>
              );
            })()}
          </div>
        )}
      </CardContent>

      <JudgeTraceDialog runId={runId} trace={judgeTrace} open={!!judgeTrace} onClose={() => setJudgeTrace(null)} />

      <Dialog open={showJudge} onOpenChange={setShowJudge}>
        <DialogContent className="max-w-3xl max-h-[90vh] flex flex-col overflow-hidden">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Icon name="scale" className="h-4 w-4" />
              {t_i18n("Judge Reasoning")}
            </DialogTitle>
          </DialogHeader>
          {result.evaluator_reasoning && (
            <div className="flex-1 overflow-y-auto prose prose-invert prose-sm max-w-none prose-p:text-default-secondary prose-p:my-1 prose-p:whitespace-pre-line prose-headings:text-default-primary prose-headings:mt-3 prose-headings:mb-1 prose-strong:text-default-primary prose-li:text-default-secondary prose-ul:my-1 prose-ol:my-1">
              <ReactMarkdown remarkPlugins={[remarkGfm, remarkBreaks]}>{result.evaluator_reasoning}</ReactMarkdown>
            </div>
          )}
        </DialogContent>
      </Dialog>
    </Card>
  );
}
