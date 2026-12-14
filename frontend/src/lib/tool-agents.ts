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
 * Who does a job one built-in tool provides: the pure half of
 * `useToolAgents`, tested by `tool-agents.test.ts`.
 *
 * A job is a suite id (`video_studio`) or, for a job that is one sub-area of a
 * merged group, the function it needs (`{ suite: "platform", fn: "create_fleet" }`)
 * or the functions, all of them, when it is a workflow across several: an agent
 * carries the group, and its allow list for the group must keep every one of them.
 */
import type { Agent } from "../types/index.ts";

/** A job: the suite to carry, and the function (or every function) of it the job needs, if any. */
export interface ToolJob {
  suite: string;
  fn?: string | readonly string[];
}

function asJob(job: string | ToolJob): ToolJob {
  return typeof job === "string" ? { suite: job } : job;
}

/**
 * Whether stored ids and allow lists carry *job*: the group, and the job's
 * functions kept by the group's allow list when it has one.
 */
export function carriesJob(
  ids: readonly string[] | null | undefined,
  allowed: Record<string, string[] | null> | null | undefined,
  job: string | ToolJob,
): boolean {
  const { suite, fn } = asJob(job);
  if (!(ids ?? []).includes(suite)) return false;
  const fns = fn === undefined ? [] : typeof fn === "string" ? [fn] : fn;
  const groupList = allowed?.[suite];
  return !groupList || fns.every((f) => groupList.includes(f));
}

/** The enabled chat agents carrying *job*, by name. */
export function agentsCarrying(agents: readonly Agent[], job: string | ToolJob): Agent[] {
  return agents
    .filter((a) => a.enabled && !a.disable_chat && carriesJob(a.builtin_tool_ids, a.builtin_allowed_tools, job))
    .sort((a, b) => a.name.localeCompare(b.name));
}

/**
 * The agent offered first among *toolAgents* - `null` when the answer is the
 * General Assistant (or nobody). The user's own default agent when it carries
 * the tool (their chat opens on it anyway); else the General Assistant when
 * offered - it carries the tool out of the box and its persona is general,
 * whereas the built-in agents carrying it are specialists; else a
 * company-managed agent carrying it; else any.
 */
export function firstToolAgent(
  toolAgents: readonly Agent[],
  explicitDefaultId: string | null,
  generalAssistantOffered: boolean,
): string | null {
  const explicit = explicitDefaultId ? toolAgents.find((a) => a.id === explicitDefaultId) : undefined;
  if (explicit) return explicit.id;
  if (generalAssistantOffered) return null;
  return (toolAgents.find((a) => a.is_company_managed) ?? toolAgents[0])?.id ?? null;
}
