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
 * A flow agent's settings (`Agent.config.flow`), as the General card edits
 * them: read the stored settings into a draft, check the draft with the
 * server's rules (`backend/app/services/flow_agent.py`), and write it back
 * into the agent's config without touching its other keys.
 */

/** `Agent.llm_model_source` of an agent whose every turn runs a flow. */
export const FLOW_MODEL_SOURCE = "flow";
/** The key of `Agent.config` a flow agent reads. */
const FLOW_CONFIG_KEY = "flow";
const DEFAULT_FLOW_TIMEOUT_SECONDS = 900;
export const MIN_FLOW_TIMEOUT_SECONDS = 10;
/** The server's ceiling is the flow run deadline (a day by default). */
export const MAX_FLOW_TIMEOUT_SECONDS = 86400;

export interface FlowDraft {
  flowId: string;
  /** Whether a turn waits for the run and answers its output. */
  wait: boolean;
  /** The number input's text. */
  timeoutSeconds: string;
}

export type FlowDraftError = { code: "flow" } | { code: "timeout"; values: { min: number; max: number } };

/** The i18n message of each draft error. */
export const FLOW_ERROR_MESSAGES: Record<FlowDraftError["code"], string> = {
  flow: "Pick the flow this agent runs.",
  timeout: "Enter a whole number of seconds from {min} to {max}.",
};

function section(config: Record<string, unknown> | null | undefined): Record<string, unknown> {
  const value = config?.[FLOW_CONFIG_KEY];
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

export function flowDraftFromConfig(config: Record<string, unknown> | null | undefined): FlowDraft {
  const stored = section(config);
  const timeout = stored.timeout_seconds;
  return {
    flowId: typeof stored.flow_id === "string" ? stored.flow_id : "",
    wait: stored.wait !== false,
    timeoutSeconds: typeof timeout === "number" ? String(timeout) : String(DEFAULT_FLOW_TIMEOUT_SECONDS),
  };
}

function parsedTimeout(text: string): number | null {
  const trimmed = text.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const value = Number(trimmed);
  return value >= MIN_FLOW_TIMEOUT_SECONDS && value <= MAX_FLOW_TIMEOUT_SECONDS ? value : null;
}

export function flowDraftErrors(draft: FlowDraft): FlowDraftError[] {
  const errors: FlowDraftError[] = [];
  if (!draft.flowId) errors.push({ code: "flow" });
  if (draft.wait && parsedTimeout(draft.timeoutSeconds) === null) {
    errors.push({ code: "timeout", values: { min: MIN_FLOW_TIMEOUT_SECONDS, max: MAX_FLOW_TIMEOUT_SECONDS } });
  }
  return errors;
}

/** *config* with `flow` set from *draft*; every other key as stored. */
export function configWithFlow(config: Record<string, unknown> | null | undefined, draft: FlowDraft): Record<string, unknown> {
  const flow: Record<string, unknown> = { flow_id: draft.flowId, wait: draft.wait };
  // Without a wait the timeout is unused, so an unusable one is written as the default.
  flow.timeout_seconds = parsedTimeout(draft.timeoutSeconds) ?? DEFAULT_FLOW_TIMEOUT_SECONDS;
  return { ...(config ?? {}), [FLOW_CONFIG_KEY]: flow };
}
