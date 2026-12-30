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
 * The one decision inbox (#842, S5; dev-docs/human-gates.md section 4):
 * `GET /decisions/waiting` lists every open decision of the reader whatever
 * asked it, `POST /decisions/{id}/answer` answers any of them.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { AnswerBlocked } from "@/components/decisions/answer-blocked";
import type { AnswerOutcome, HeldAnswer } from "@/components/decisions/held-answer";
import { api } from "@/lib/api";
import { REFETCH_INTERVAL_STANDARD } from "@/lib/constants";
import type { DecisionArtifact } from "@/types";

/** Where a decision comes from (the `decisions.source_type` column). */
type DecisionSourceType = "run" | "flow_run" | "work_item";

/** The ask a decision carries (`decision_ask.normalize_ask`). */
interface DecisionAsk {
  question?: string;
  context?: string;
  /** The whole context when the card's cap cut `context` (#2800). */
  context_full?: string | null;
  /** How often the platform widened what the card asks (#7131): an answer sends back the one it was read at. */
  revision?: number;
  options?: { key: string; label: string; effect?: string | null }[];
  recommendation?: string | null;
  deadline?: string | null;
  links?: { label: string; url: string }[];
}

/** One row of the inbox: the columns of section 4 and what the card needs. */
export interface WaitingDecision {
  id: string;
  source_type: DecisionSourceType;
  source_id: string;
  /** `past_due`: the reader's ownerless work item open past its due date, nothing to answer: the row opens the item (#6243). */
  kind: "hitl" | "tool_approval" | "flow_ask" | "work_item" | "past_due";
  question: string;
  ask: DecisionAsk;
  origin: string | null;
  agent: string | null;
  asked_at: string | null;
  deadline: string | null;
  link: string;
  /** False on a fleet read for a decision addressed to someone else: shown read only (#1493). */
  can_answer?: boolean;
  /** Why nobody can answer it now: the answer starts an agent and AI may not run (#7346). Read only, with the reason. */
  answer_blocked?: AnswerBlocked | null;
  /** Whether the reader may end a blocked decision without answering it. */
  can_dismiss?: boolean;
  /** The drafted rules a work item decision approves, shown as artifacts on its card (#5742). */
  artifacts?: DecisionArtifact[];
  /** The answer the platform recorded and holds, shown instead of the options (#6580). */
  held_answer?: HeldAnswer | null;
}

export interface WaitingDecisions {
  /** False while the read switch is off: the per-engine views stay. */
  enabled: boolean;
  reason: string | null;
  items: WaitingDecision[];
}

const WAITING_DECISIONS_KEY = ["decisions", "waiting"] as const;

/**
 * @param fleetId the fleet's Approval tab (#1493): only the decisions that fleet raised, under
 *   the same query key root so an answer anywhere refreshes it.
 */
export function useWaitingDecisions(enabled = true, fleetId?: string) {
  return useQuery<WaitingDecisions>({
    queryKey: fleetId ? [...WAITING_DECISIONS_KEY, { fleet: fleetId }] : WAITING_DECISIONS_KEY,
    queryFn: () =>
      fleetId ? api.get(`/decisions/waiting?fleet=${encodeURIComponent(fleetId)}&limit=200`) : api.get("/decisions/waiting"),
    enabled,
    refetchInterval: REFETCH_INTERVAL_STANDARD,
    // A failed read stays on its surface (an inline line), never the page error boundary.
    throwOnError: false,
    retry: 1,
  });
}

/** End one decision without answering it (#7346): it starts nothing, so it works with AI off. The caller toasts. */
export function useDismissDecision() {
  const qc = useQueryClient();
  return useMutation<{ id: string; status: string }, Error, string>({
    mutationFn: (id) => api.post(`/decisions/${encodeURIComponent(id)}/dismiss`),
    meta: { suppressGlobalErrorToast: true },
    onSettled: async () => {
      await Promise.all([
        qc.invalidateQueries({ queryKey: WAITING_DECISIONS_KEY }),
        qc.invalidateQueries({ queryKey: ["work-items"] }),
      ]);
    },
  });
}

/**
 * Answer one decision from the inbox (surface `inbox`). The card toasts a
 * failure itself with a translated hint, so the global toast stays quiet.
 */
export function useAnswerDecision() {
  const qc = useQueryClient();
  return useMutation<AnswerOutcome, Error, { id: string; option?: string; text?: string; ask_revision?: number }>({
    mutationFn: ({ id, ...body }) => api.post(`/decisions/${encodeURIComponent(id)}/answer`, { ...body, surface: "inbox" }),
    meta: { suppressGlobalErrorToast: true },
    // Refused too: the card may ask more than the one that was read (#7131), so it is read again.
    onSettled: async () => {
      await Promise.all([
        qc.invalidateQueries({ queryKey: WAITING_DECISIONS_KEY }),
        qc.invalidateQueries({ queryKey: ["work-items"] }),
      ]);
    },
  });
}
