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

// The run detail's explanations, keyed by what the backend records (stop reasons, output kinds, page notes).

/** Why a model call stopped, by the canonical `stop_reason` every provider maps onto
 * (`backend/app/llm/base.py`, `ChatResponse.stop_reason`), read by `t_i18n`. @i18n-keys */
const STOP_REASON_NOTES = {
  end_turn: "The model finished its answer.",
  tool_use: "The model stopped to call one or more tools.",
  max_tokens: "The model stopped at its output limit, so its answer may be cut.",
  finalize_tool: "A tool configured to end the turn returned its result, so no further model call was made.",
  waiting_on_tasks: "The agent stopped waiting for the background tasks it started before they finished; this is not a complete answer.",
  budget_exhausted: "The run's budget cut the answer short; this is not a complete answer.",
  degenerate_repetition: "The model got stuck repeating the same text, so the run was stopped; this is not a complete answer.",
  cancelled: "The call was cancelled.",
  timeout: "The call timed out.",
  unknown: "The reason the provider gave for stopping.",
} as const;

export function stopReasonNote(reason: string): string {
  return Object.prototype.hasOwnProperty.call(STOP_REASON_NOTES, reason)
    ? STOP_REASON_NOTES[reason as keyof typeof STOP_REASON_NOTES]
    : STOP_REASON_NOTES.unknown;
}

/** The run page's own explanations, read by `t_i18n`: concepts no other page
 * shows. A concept shared with other pages lives in `lib/evaluation-glossary.ts`. @i18n-keys */
export const RUN_PAGE_NOTES = {
  phase:
    "The step of the agent's pipeline this tool call ran in: prepare runs before the model answers, finalize after it.",
  waiting: "Time the agent spent waiting for the tasks it started to finish.",
  inputTokens: "Tokens the model read for this step.",
  outputTokens: "Tokens the model wrote for this step.",
  maxTokensBadge: "The model stopped at its output limit on this step. Open the step for what it means.",
  stepDetails: "Opens this step's prompts, answer, token usage and stop reason, when the run recorded them.",
  extracted:
    "What the evaluation's extractor took from the agent's answer. The quality metrics scored this value, not the raw answer.",
  outputFormat:
    "The format this page recognises in the text, to display it. It is not a setting of the agent or the dataset.",
  perFieldScoring:
    "How each field of the expected answer scored under Field Accuracy: its comparison mode, weight, score and result.",
  exactMatch: "Every compared field matches: none is missing, extra or incorrect.",
  fieldWeight: "This field's weight in Field Accuracy's weighted average; fields without a mark weigh 1.",
  fieldNotCompared: "Not compared, so it neither adds to nor lowers the score.",
  metricLeftOut:
    "This metric has no value on this entry, so the entry does not count in the metric's value for the run.",
  parameters:
    "The conditions this run was recorded under, one value per key, for comparing runs. A key set in several places keeps one value: given at launch, else the evaluation's, else captured automatically.",
} as const;

/** What the extractor's final value is, by its `output_kind`
 * (`services/evaluation/extraction/spec.py`), read by `t_i18n`. @i18n-keys */
const OUTPUT_KIND_NOTES = {
  object: "The extractor produced a JSON object.",
  array: "The extractor produced a JSON list.",
  label_set: "The extractor produced a set of labels, without duplicates and in a fixed order.",
  unknown: "The kind of value the extractor produced.",
} as const;

export function outputKindNote(kind: string): string {
  return Object.prototype.hasOwnProperty.call(OUTPUT_KIND_NOTES, kind)
    ? OUTPUT_KIND_NOTES[kind as keyof typeof OUTPUT_KIND_NOTES]
    : OUTPUT_KIND_NOTES.unknown;
}
