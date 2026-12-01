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
 * A decision agent's labels (`Agent.config.decision`), as the General card
 * edits them: read the stored settings into a draft, check the draft with the
 * server's rules (`backend/app/services/decision_agent.py`), and write it back
 * into the agent's config without touching its other keys.
 */

/** `Agent.llm_model_source` of an agent whose every turn is one choice question to the decision model. */
export const DECISION_MODEL_SOURCE = "decision";
/** The key of `Agent.config` a decision agent reads. */
const DECISION_CONFIG_KEY = "decision";
const MIN_DECISION_LABELS = 2;
export const MAX_DECISION_LABELS = 16;
const MAX_DECISION_DESCRIPTION_CHARS = 1000;
/** A label is the value callers branch on: short, no spaces, stable in JSON. */
const LABEL_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;
/** The answer under the confidence floor, so never a label. */
const UNCERTAIN = "uncertain";

interface DecisionChoiceDraft {
  label: string;
  description: string;
}

export interface DecisionDraft {
  choices: DecisionChoiceDraft[];
  /** The number input's text: empty = no floor. */
  confidenceFloor: string;
}

/** Why a draft cannot be saved, read by `t_i18n(DECISION_ERROR_MESSAGES[code], values)`. @i18n-keys */
export const DECISION_ERROR_MESSAGES = {
  count: "A decision agent decides between {min} and {max} labels.",
  empty: "Every label needs a name.",
  invalid: "Label \"{label}\" is not valid: 1 to 64 letters, digits, _, - or ., starting with a letter or a digit.",
  uncertain: "\"uncertain\" is the answer under the confidence floor: give the label another name.",
  duplicate: "Label \"{label}\" is declared twice.",
  description: "The description of label \"{label}\" is over {max} characters.",
  floor: "The confidence floor is a number between 0 and 1.",
} as const;

export interface DecisionDraftError {
  code: keyof typeof DECISION_ERROR_MESSAGES;
  values?: Record<string, string | number>;
  /** The row the error is about; none for the whole list or the floor. */
  index?: number;
}

type JsonMap = Record<string, unknown>;

function storedDecision(config: JsonMap | null | undefined): JsonMap | null {
  const raw = config?.[DECISION_CONFIG_KEY];
  return raw && typeof raw === "object" && !Array.isArray(raw) ? (raw as JsonMap) : null;
}

/** The draft of an agent's stored decision settings; two empty rows when it has none. */
export function decisionDraftFromConfig(config: JsonMap | null | undefined): DecisionDraft {
  const raw = storedDecision(config);
  const items = Array.isArray(raw?.choices) ? (raw.choices as unknown[]) : [];
  const choices = items
    .filter((item): item is JsonMap => !!item && typeof item === "object")
    .map((item) => ({
      label: typeof item.label === "string" ? item.label : "",
      description: typeof item.description === "string" ? item.description : "",
    }));
  const floor = raw?.confidence_floor;
  return {
    choices: choices.length > 0 ? choices : [{ label: "", description: "" }, { label: "", description: "" }],
    confidenceFloor: typeof floor === "number" && Number.isFinite(floor) ? String(floor) : "",
  };
}

function parsedFloor(text: string): number | null {
  const trimmed = text.trim();
  return trimmed ? Number(trimmed) : null;
}

/** What the server would refuse in this draft, in its words; empty when it can be saved. */
export function decisionDraftErrors(draft: DecisionDraft): DecisionDraftError[] {
  const errors: DecisionDraftError[] = [];
  const seen = new Set<string>();
  draft.choices.forEach((choice, index) => {
    const label = choice.label.trim();
    if (!label) {
      errors.push({ code: "empty", index });
    } else if (!LABEL_RE.test(label)) {
      errors.push({ code: "invalid", values: { label }, index });
    } else if (label.toLowerCase() === UNCERTAIN) {
      errors.push({ code: "uncertain", index });
    } else if (seen.has(label)) {
      errors.push({ code: "duplicate", values: { label }, index });
    }
    seen.add(label);
    if (choice.description.trim().length > MAX_DECISION_DESCRIPTION_CHARS) {
      errors.push({ code: "description", values: { label, max: MAX_DECISION_DESCRIPTION_CHARS }, index });
    }
  });
  if (draft.choices.length < MIN_DECISION_LABELS || draft.choices.length > MAX_DECISION_LABELS) {
    errors.push({ code: "count", values: { min: MIN_DECISION_LABELS, max: MAX_DECISION_LABELS } });
  }
  const floor = parsedFloor(draft.confidenceFloor);
  if (floor !== null && !(Number.isFinite(floor) && floor >= 0 && floor <= 1)) {
    errors.push({ code: "floor" });
  }
  return errors;
}

/**
 * The agent's config with its `decision` key replaced by the draft. Every
 * other config key stays as stored, and so do the decision keys the card does
 * not edit (`model`, `provider_id`).
 */
export function configWithDecision(config: JsonMap | null | undefined, draft: DecisionDraft): JsonMap {
  const decision: JsonMap = {
    ...(storedDecision(config) ?? {}),
    choices: draft.choices.map((choice) => ({ label: choice.label.trim(), description: choice.description.trim() })),
  };
  const floor = parsedFloor(draft.confidenceFloor);
  if (floor === null) delete decision.confidence_floor;
  else decision.confidence_floor = floor;
  return { ...(config ?? {}), [DECISION_CONFIG_KEY]: decision };
}
