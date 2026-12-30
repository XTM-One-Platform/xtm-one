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
 * An answer that needs an agent while AI may not run (#7346). The server decides it per decision
 * (`answer_blocked` on the inbox, the answer link and the work item; `detail.code` on a refused answer), since a
 * decision that only records a person's choice stays answerable: a surface never derives it from the AI state alone.
 */
import type { useFormatter } from "@/i18n";

type Translate = ReturnType<typeof useFormatter>["t_i18n"];

/** Why a decision cannot be answered now, as the server serves it (`decision_ai_gate.AnswerBlock`). */
export interface AnswerBlocked {
  code: "ai_disabled" | "license_required";
  /** `group`: AI is off for the reader's group, on for the platform. */
  scope: "platform" | "group";
}

/** The reason and what brings the answer back, for the card's read-only note. Pure. */
export function answerBlockedNote(t_i18n: Translate, blocked: AnswerBlocked): string {
  if (blocked.code === "license_required") {
    return t_i18n("Answering this starts an agent, and agents need Enterprise Edition. You can answer once Enterprise Edition is active.");
  }
  if (blocked.scope === "group") {
    return t_i18n("Answering this starts an agent, and AI is disabled for your group. Ask an administrator if you need it.");
  }
  return t_i18n(
    "Answering this starts an agent, and AI is disabled on this platform. You can answer once an administrator enables AI.",
  );
}

/** The same reason read from a refused answer (403, `detail.code`); null for any other failure. Pure. */
export function answerBlockedRefusal(t_i18n: Translate, error: unknown): string | null {
  const detail = (error as { detail?: { code?: unknown; scope?: unknown } } | null)?.detail;
  const code = detail?.code;
  if (code !== "ai_disabled" && code !== "license_required") return null;
  return answerBlockedNote(t_i18n, { code, scope: detail?.scope === "group" ? "group" : "platform" });
}
