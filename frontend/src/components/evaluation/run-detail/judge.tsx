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

// The judge's side of an entry: replaying its judgement and the dialog showing one model or tool call of the chain.

import { Icon, Slider, type IconName } from "@filigran/design-system";
import { useState } from "react";
import { downloadEvaluationRunResultTrace, useReplayJudgeResult } from "@/hooks/api/useEvaluationApi";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Tip } from "@/components/ui/tooltip";
import { InfoLabel } from "@/components/ui/info-tip";
import { useFormatter } from "@/i18n";
import type { EvaluationResult } from "@/types";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { AiDisabledTip } from "@/components/ui/ai-disabled";
import { Cpu, Hash } from "./glyphs";
import { CopyButton } from "./entry-output";
import { RUN_PAGE_NOTES, stopReasonNote } from "./notes";

const JUDGE_PARSE_FAILURE_PREFIX = "Failed to parse judge response";
const JUDGE_TRUNCATION_PREFIX = "Judge output was truncated at max_tokens";
const JUDGE_FAILURE_PREFIX = "Judge failure:";

// Hard cap enforced by the backend replay schema
// (ReplayJudgeRequest.judge_max_tokens, le=131072).
const REPLAY_JUDGE_MAX_TOKENS_CAP = 131_072;

function inferModelMaxOutputTokens(modelId: string | null | undefined): number | null {
  if (!modelId) return null;
  // Strip gateway/vendor prefixes (openrouter/openai/gpt-6-astra) and variant
  // suffixes (gpt-6-astra:free) so the family checks below match. Mirrors the
  // backend's _normalize_family_key() in model_limits.py.
  const lowered = modelId.toLowerCase().trim();
  const mid = (lowered.includes("/") ? lowered.slice(lowered.lastIndexOf("/") + 1) : lowered).split(":")[0];

  // Best-effort local mapping, no network call. It bounds the judge_max_tokens
  // slider, a completion limit, so it mirrors the backend's
  // _FAMILY_MAX_OUTPUT_TOKENS floors, not the context windows.
  if (mid.startsWith("gpt-6") || mid.startsWith("gpt-5")) return 128_000;
  if (mid.startsWith("gpt-4.1")) return 32_768;
  if (mid.startsWith("gpt-4o")) return 16_384;
  if (mid.startsWith("o1") || mid.startsWith("o3") || mid.startsWith("o4")) return 100_000;
  // Claude 5 generation (fable / opus-5 / sonnet-5) supports 128k output;
  // earlier Claude models keep the conservative 64k floor.
  if (mid.includes("claude-fable-") || mid.includes("claude-opus-5") || mid.includes("claude-sonnet-5")) return 128_000;
  if (mid.includes("claude")) return 64_000;
  // includes(), not startsWith(): dot-prefixed ids survive normalization
  // (Bedrock us.anthropic.claude-..., azure-style deployments).
  if (mid.includes("gemini-2.5") || mid.includes("gemini-3")) return 65_536;
  if (mid.includes("grok-")) return 32_768;

  return null;
}

export function ReplayJudgeButton({ runId, result }: { runId: string; result: EvaluationResult }) {
  const traces = result.execution_details?.traces || [];
  const judgeTrace = [...traces].reverse().find((t) => typeof t === "object" && t !== null && t.type === "judge");
  const judgeFailed = judgeTrace?.is_judge_failure === true;

  const reasoning = (result.evaluator_reasoning || "").trim();
  const isParseFailure =
    judgeFailed ||
    result.is_judge_failure === true ||
    reasoning.startsWith(JUDGE_FAILURE_PREFIX) ||
    reasoning.startsWith(JUDGE_PARSE_FAILURE_PREFIX) ||
    reasoning.startsWith(JUDGE_TRUNCATION_PREFIX);
  if (!isParseFailure) return null;
  return <ReplayJudgePanel runId={runId} result={result} />;
}

function ReplayJudgePanel({ runId, result }: { runId: string; result: EvaluationResult }) {
  const { t_i18n, intl } = useFormatter();
  const replayJudge = useReplayJudgeResult();
  const aiOff = useAiActionDisabled();
  const [open, setOpen] = useState(false);

  const traces = result.execution_details?.traces || [];
  const judgeTrace = [...traces].reverse().find((t) => t.type === "judge");
  const judgeModel = judgeTrace?.model || null;
  // `judge_max_tokens` is not part of the declared shape, so it is read structurally.
  const recordedLimit = Number(
    (result.execution_details as unknown as Record<string, unknown> | null)?.judge_max_tokens,
  );
  const currentLimit = recordedLimit > 0 ? recordedLimit : 2048;
  const inferredMaxOutput = inferModelMaxOutputTokens(judgeModel);
  const sliderMax = Math.min(inferredMaxOutput ?? currentLimit * 3, REPLAY_JUDGE_MAX_TOKENS_CAP);
  const sliderMin = currentLimit;
  const sliderStep = 256;
  const defaultValue = Math.min(sliderMax, Math.max(sliderMin, currentLimit * 2));
  const [tokenWindow, setTokenWindow] = useState(defaultValue);

  const replay = async () => {
    await replayJudge.mutateAsync({
      runId,
      resultId: result.id,
      judgeMaxTokens: tokenWindow,
    });
    setOpen(false);
  };

  return (
    <>
      <Tip content={t_i18n("Replay the LLM judge on this entry with a larger output budget.")}>
        <Button aria-label={t_i18n("Replay the LLM judge with a larger output budget")} variant="ghost" size="sm" className="h-6 w-6 p-0" onClick={() => setOpen(true)}>
          <Icon name="rotate-ccw" className="h-3 w-3 text-feedback-warning-primary" />
        </Button>
      </Tip>

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-w-xl">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Icon name="rotate-ccw" className="h-4 w-4 text-feedback-warning-primary" />
              {t_i18n("Replay Judge")}
            </DialogTitle>
          </DialogHeader>

          <div className="space-y-4">
            <p className="content-base text-default-secondary">
              {t_i18n("Calls the LLM judge again on this entry's stored answer with a larger output budget. The new verdict and score replace the current ones, and the run's overall scores are recomputed.")}
            </p>

            <div className="rounded-sm border border-elevation-subtle-soft bg-elevation-hover p-3 space-y-3">
              <div className="flex items-center justify-between">
                <span className="content-compact font-medium uppercase tracking-wider text-default-secondary">{t_i18n("Judge Output Budget")}</span>
                <Badge variant="outline" className="content-caption">{t_i18n("{count} tokens", { count: tokenWindow })}</Badge>
              </div>
              <Slider
                aria-label={t_i18n("Judge Output Budget")}
                min={sliderMin}
                max={sliderMax}
                step={sliderStep}
                value={[tokenWindow]}
                onValueChange={([value]) => setTokenWindow(value)}
              />
              <div className="flex items-center justify-between text-[11px] text-default-secondary">
                <span>{t_i18n("Current: {count}", { count: currentLimit })}</span>
                <span>{t_i18n("Max: {count}", { count: sliderMax })}</span>
              </div>
            </div>

            {inferredMaxOutput ? (
              <p className="content-compact text-accent">
                {t_i18n("Estimated model output limit (best-effort, local): {count} tokens.", { count: intl.formatNumber(inferredMaxOutput) })}
              </p>
            ) : (
              <div className="rounded-sm border border-feedback-alert-primary/30 bg-feedback-alert-primary/10 p-3 content-compact text-feedback-warning-tertiary">
                <p className="flex items-start gap-2">
                  <Icon name="triangle-alert" className="h-3.5 w-3.5 mt-0.5 shrink-0" />
                  {t_i18n("The judge model's output limit is not known here, so the slider stops at 3 times the current budget. Check the model's real output limit before choosing a higher value.")}
                </p>
              </div>
            )}

            <div className="flex items-center justify-end gap-2">
              <Button variant="outline" onClick={() => setOpen(false)} disabled={replayJudge.isPending}>{t_i18n("Cancel")}</Button>
              <AiDisabledTip>
                <Button onClick={replay} disabled={replayJudge.isPending || aiOff}>
                  {replayJudge.isPending ? t_i18n("Replaying...") : t_i18n("Replay Judge")}
                </Button>
              </AiDisabledTip>
            </div>
          </div>
        </DialogContent>
      </Dialog>
    </>
  );
}

export type TraceForDialog = {
  type?: string;
  description?: string;
  model?: string;
  provider?: string;
  tool_name?: string;
  phase?: string;
  tool_input?: string;
  tool_output?: string;
  stop_reason?: string | null;
  usage?: Record<string, number>;
  system_prompt?: string;
  user_prompt?: string;
  raw_response?: string;
  result_id?: string;
  trace_index?: number;
};

export function JudgeTraceDialog({ runId, trace, open, onClose }: { runId: string; trace: TraceForDialog | null; open: boolean; onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const [isDownloading, setIsDownloading] = useState(false);
  if (!trace) return null;
  const isTool = trace.type === "tool";
  const isJudge = !isTool && (trace.type === "judge" || !trace.type);
  const accentColor = isTool ? "text-feedback-warning-primary" : isJudge ? "text-filigran-ia-primary" : "text-accent";
  const titleGlyph: IconName = isTool ? "wrench" : isJudge ? "zap" : "brain";
  const titleLabel = isTool ? t_i18n("Tool Call Details") : isJudge ? t_i18n("Judge Execution Details") : t_i18n("LLM Call Details");

  // Token usage: OpenAI-style and Anthropic-style keys.
  const usage = trace.usage || {};
  const inputTokens = usage.input_tokens ?? usage.prompt_tokens ?? null;
  const outputTokens = usage.output_tokens ?? usage.completion_tokens ?? null;
  const totalTokens = usage.total_tokens ?? (inputTokens != null && outputTokens != null ? inputTokens + outputTokens : null);
  const hasUsage = inputTokens != null || outputTokens != null || totalTokens != null;
  const hasPromptPayload = !!(trace.system_prompt || trace.user_prompt || trace.raw_response);

  const isMaxTokens = trace.stop_reason === "max_tokens";

  return (
    <Dialog open={open} onOpenChange={onClose}>
      <DialogContent className="max-w-3xl max-h-[90vh] flex flex-col overflow-hidden">
        <DialogHeader>
          <DialogTitle className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-2">
              <Icon name={titleGlyph} className={`h-4 w-4 ${accentColor}`} />
              {titleLabel}
            </span>
            <Button
              variant="outline"
              size="sm"
              className="h-7"
              disabled={
                isDownloading ||
                !trace.result_id ||
                trace.trace_index == null ||
                trace.trace_index < 0
              }
              onClick={async () => {
                if (!trace.result_id || trace.trace_index == null || trace.trace_index < 0) return;
                try {
                  setIsDownloading(true);
                  await downloadEvaluationRunResultTrace(runId, trace.result_id, trace.trace_index);
                } finally {
                  setIsDownloading(false);
                }
              }}
            >
              <Icon name="download" className="h-3 w-3 mr-1" />
              {isDownloading ? t_i18n("Downloading...") : t_i18n("Download Full Trace")}
            </Button>
          </DialogTitle>
        </DialogHeader>
        <div className="flex-1 overflow-y-auto space-y-5 pr-1">
          {/* Model / Provider / Stop reason row */}
          <div className="flex flex-wrap items-center gap-3 rounded-sm border border-elevation-subtle-soft bg-elevation-hover px-4 py-3">
            <Cpu className={`h-4 w-4 ${accentColor} shrink-0`} />
            <div className="space-y-0.5">
              <p className="content-caption font-medium text-default-secondary uppercase tracking-wider">{isTool ? t_i18n("Tool") : t_i18n("Model")}</p>
              <p className="content-base font-mono-plex">{isTool ? (trace.tool_name || "—") : (trace.model || "—")}</p>
            </div>
            {isTool && trace.phase && (
              <>
                <div className="h-6 w-px bg-elevation-hover mx-2" />
                <div className="space-y-0.5">
                  <p className="content-caption font-medium text-default-secondary uppercase tracking-wider">
                    <InfoLabel content={t_i18n(RUN_PAGE_NOTES.phase)}>{t_i18n("Phase")}</InfoLabel>
                  </p>
                  <p className="content-base font-mono-plex text-accent">{trace.phase}</p>
                </div>
              </>
            )}
            {trace.provider && (
              <>
                <div className="h-6 w-px bg-elevation-hover mx-2" />
                <div className="space-y-0.5">
                  <p className="content-caption font-medium text-default-secondary uppercase tracking-wider">{t_i18n("Provider")}</p>
                  <p className={`content-base font-mono ${accentColor}`}>{trace.provider}</p>
                </div>
              </>
            )}
            {trace.stop_reason && (
              <>
                <div className="h-6 w-px bg-elevation-hover mx-2" />
                <div className="space-y-0.5">
                  <p className="content-caption font-medium text-default-secondary uppercase tracking-wider">{t_i18n("Stop Reason")}</p>
                  <p className={`content-base font-mono ${isMaxTokens ? "text-feedback-warning-primary" : "text-default-secondary"}`}>
                    <InfoLabel content={t_i18n(stopReasonNote(trace.stop_reason))} className="inline-flex items-center gap-1">
                      {isMaxTokens && <Icon name="circle-stop" className="h-3.5 w-3.5" />}
                      {trace.stop_reason}
                    </InfoLabel>
                  </p>
                </div>
              </>
            )}
          </div>

          {/* Max-tokens warning */}
          {isMaxTokens && (
            <div className="flex items-start gap-2 rounded-sm border border-feedback-alert-primary/30 bg-feedback-alert-primary/[0.06] px-4 py-3">
              <Icon name="triangle-alert" className="h-4 w-4 text-feedback-warning-primary shrink-0 mt-0.5" />
              <p className="content-compact text-feedback-warning-primary">
                <strong>{t_i18n("Hard limit reached.")}</strong>{" "}
                {isJudge
                  ? t_i18n("The LLM judge stopped at its output budget, so its verdict is cut and counts as a judge failure. Replay the judge with a larger output budget, or raise the evaluation's Judge Output Budget.")
                  : t_i18n("The model stopped at its output limit. The agent asks it to continue a cut answer up to 3 times, so the answer is cut only if its last step stopped here too.")}
              </p>
            </div>
          )}

          {/* Token usage */}
          {hasUsage && (
            <div className="rounded-sm border border-elevation-subtle-soft bg-elevation-hover px-4 py-3 space-y-2">
              <p className="content-caption font-medium text-default-secondary uppercase tracking-wider flex items-center gap-1"><Hash className="h-3 w-3" /> {t_i18n("Token Usage")}</p>
              <div className="flex flex-wrap gap-4">
                {inputTokens != null && (
                  <div className="space-y-0.5">
                    <p className="content-caption text-default-secondary">{t_i18n("Input")}</p>
                    <p className="content-base font-mono-plex text-accent">{inputTokens.toLocaleString()}</p>
                  </div>
                )}
                {outputTokens != null && (
                  <div className="space-y-0.5">
                    <p className="content-caption text-default-secondary">{t_i18n("Output")}</p>
                    <p className={`content-base font-mono ${isMaxTokens ? "text-feedback-warning-primary" : "text-feedback-success-primary"}`}>{outputTokens.toLocaleString()}</p>
                  </div>
                )}
                {totalTokens != null && (
                  <div className="space-y-0.5">
                    <p className="content-caption text-default-secondary">{t_i18n("Total")}</p>
                    <p className="content-base font-mono-plex">{totalTokens.toLocaleString()}</p>
                  </div>
                )}
              </div>
            </div>
          )}

          {!hasUsage && !hasPromptPayload && (
            <div className="rounded-sm border border-elevation-subtle-soft bg-elevation-hover px-4 py-3">
              <p className="content-compact text-default-secondary">
                {isTool
                  ? t_i18n("This tool call is clickable for diagnosis, but this run did not capture input/output payload for this step.")
                  : t_i18n("This LLM step is clickable for diagnosis, but this run did not capture full prompt/response or token payload for this specific intermediate step.")}
              </p>
            </div>
          )}

          {/* Tool Input */}
          {trace.tool_input && (
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <h4 className="content-compact font-medium text-default-secondary uppercase tracking-wider">{t_i18n("Tool Input")}</h4>
                <CopyButton text={trace.tool_input} />
              </div>
              <pre className="bg-elevation-hover rounded-sm p-3 max-h-64 overflow-auto content-compact text-default-secondary whitespace-pre-wrap break-words font-mono-plex">{trace.tool_input}</pre>
            </div>
          )}

          {/* Tool Output */}
          {trace.tool_output && (
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <h4 className="content-compact font-medium text-default-secondary uppercase tracking-wider">{t_i18n("Tool Output")}</h4>
                <CopyButton text={trace.tool_output} />
              </div>
              <pre className="bg-elevation-hover rounded-sm p-3 max-h-64 overflow-auto content-compact text-feedback-success-primary whitespace-pre-wrap break-words font-mono-plex">{trace.tool_output}</pre>
            </div>
          )}

          {/* System Prompt */}
          {trace.system_prompt && (
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <h4 className="content-compact font-medium text-default-secondary uppercase tracking-wider">{t_i18n("System Prompt")}</h4>
                <CopyButton text={trace.system_prompt} />
              </div>
              <pre className="bg-elevation-hover rounded-sm p-3 max-h-48 overflow-auto content-compact text-default-secondary whitespace-pre-wrap break-words font-mono-plex">{trace.system_prompt}</pre>
            </div>
          )}

          {/* User Prompt */}
          {trace.user_prompt && (
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <h4 className="content-compact font-medium text-default-secondary uppercase tracking-wider">{t_i18n("User Prompt")}</h4>
                <CopyButton text={trace.user_prompt} />
              </div>
              <pre className="bg-elevation-hover rounded-sm p-3 max-h-64 overflow-auto content-compact text-default-secondary whitespace-pre-wrap break-words font-mono-plex">{trace.user_prompt}</pre>
            </div>
          )}

          {/* Raw Response */}
          {trace.raw_response && (
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <h4 className="content-compact font-medium text-default-secondary uppercase tracking-wider">{t_i18n("Raw Response")}</h4>
                <CopyButton text={trace.raw_response} />
              </div>
              <pre className="bg-elevation-hover rounded-sm p-3 max-h-64 overflow-auto content-compact text-feedback-success-primary whitespace-pre-wrap break-words font-mono-plex">{trace.raw_response}</pre>
            </div>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}
