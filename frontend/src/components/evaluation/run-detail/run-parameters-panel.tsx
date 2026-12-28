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

// The parameters the run executed with, grouped by where each came from.

import { Icon } from "@filigran/design-system";
import { useState } from "react";
import { useRunParams } from "@/hooks/api/useEvaluationApi";
import { CountBadge } from "@/components/ui/count-badge";
import { Card, CardContent } from "@/components/ui/card";
import { InfoLabel, InfoTip } from "@/components/ui/info-tip";
import { cn } from "@/lib/utils";
import { useFormatter } from "@/i18n";
import { PARAM_SOURCE_COLORS, PARAM_SOURCE_LABELS } from "@/lib/constants";
import { RUN_PAGE_NOTES } from "./notes";

// Run Parameters panel: grouped by source
// ---------------------------------------------------------------------------

/** Where a run parameter came from (`services/evaluation/params.py`), read by `t_i18n`.
 * @i18n-keys */
const PARAM_SOURCE_NOTES = {
  manual: "Given when the run was launched, for example prediction reuse turned off by Re-run full. It replaces the same key from the evaluation or captured automatically.",
  evaluation: "The evaluation's custom parameters. They replace the same key captured automatically.",
  auto: "Captured by the platform from the run, its agent and its evaluation when the run started.",
} as const;

/** What a parameter key the platform captures records (`build_auto_params` in
 * `services/evaluation/params.py`), read by `t_i18n`. A key ending in `:` is a prefix
 * followed by an id or a setting name. A key not listed is the author's own. @i18n-keys */
const PARAM_KEY_NOTES = {
  model: "The model the run's agent answered with.",
  execution_mode: "The evaluation's execution mode: full_loop runs the agent as in chat, with its tools, handovers and knowledge bases; llm_only sends only its persona and the entry to the model.",
  quality_source: "What scored quality when the run started: judge for the LLM judge, f1 for the retired token-level F1.",
  evaluator_model: "The LLM judge's model; platform_default is the platform's default model.",
  reuse: "Whether prediction reuse was on for this run: on copies a stored answer when nothing that shapes it changed.",
  kb_count: "How many knowledge bases the agent had.",
  tool_count: "How many tool sources the agent had: MCP servers, custom tools and integrations, not the tools each provides.",
  persona_version: "The persona version the run used; 0 means the agent had no persona.",
  "dataset_version:": "The pinned version of the linked dataset with this id that the run was scored against.",
  "config_version:": "The version of this agent setting the run used. An empty value means the platform default.",
  "prompt_version:": "The version of the prompt with this id that the run used.",
} as const;

function paramKeyNote(key: string): string | null {
  if (Object.prototype.hasOwnProperty.call(PARAM_KEY_NOTES, key)) {
    return PARAM_KEY_NOTES[key as keyof typeof PARAM_KEY_NOTES];
  }
  const colon = key.indexOf(":");
  const prefix = colon > 0 ? key.slice(0, colon + 1) : null;
  return prefix && Object.prototype.hasOwnProperty.call(PARAM_KEY_NOTES, prefix)
    ? PARAM_KEY_NOTES[prefix as keyof typeof PARAM_KEY_NOTES]
    : null;
}

export function RunParametersPanel({ runId }: { runId: string }) {
  const { t_i18n } = useFormatter();
  const { data, isLoading } = useRunParams(runId);
  const [open, setOpen] = useState(false);

  const params = data?.params || [];
  if (isLoading || params.length === 0) return null;

  const order = ["manual", "evaluation", "auto"] as const;
  const grouped = order
    .map((source) => ({ source, items: params.filter((p) => p.source === source) }))
    .filter((g) => g.items.length > 0);

  return (
    <Card className="layer-1 bg-elevation-default backdrop-blur-sm border-elevation-subtle-soft">
      <div className="flex items-center gap-2 px-4 py-3">
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
          className="flex items-center gap-2 text-left content-base font-semibold"
        >
          {open ? <Icon name="chevron-down" className="h-4 w-4 text-default-secondary" /> : <Icon name="chevron-right" className="h-4 w-4 text-default-secondary" />}
          <Icon name="wrench" className="h-4 w-4 text-accent" />
          {t_i18n("Parameters")}
          <CountBadge variant="outline">{params.length}</CountBadge>
        </button>
        <InfoTip content={t_i18n(RUN_PAGE_NOTES.parameters)} label={t_i18n("What run parameters are")} />
      </div>
      {open && (
        <CardContent className="pt-0 space-y-4">
          {grouped.map(({ source, items }) => {
            return (
              <div key={source} className="space-y-1.5">
                <div className={cn("content-caption font-medium uppercase tracking-wider", PARAM_SOURCE_COLORS[source])}>
                  <InfoLabel content={t_i18n(PARAM_SOURCE_NOTES[source])}>{t_i18n(PARAM_SOURCE_LABELS[source])}</InfoLabel>
                </div>
                <div className="grid gap-1 sm:grid-cols-2">
                  {items.map((p) => (
                    <div
                      key={p.key}
                      className="flex items-baseline justify-between gap-2 rounded-sm border border-elevation-subtle-soft bg-elevation-hover px-2.5 py-1.5"
                    >
                      {paramKeyNote(p.key) ? (
                        <InfoLabel content={t_i18n(paramKeyNote(p.key) as string)} className="text-[11px] font-mono-plex text-default-secondary break-all">
                          {p.key}
                        </InfoLabel>
                      ) : (
                        <span className="text-[11px] font-mono-plex text-default-secondary break-all">{p.key}</span>
                      )}
                      <span className="text-[11px] font-mono-plex break-all text-right">{p.value ?? "—"}</span>
                    </div>
                  ))}
                </div>
              </div>
            );
          })}
        </CardContent>
      )}
    </Card>
  );
}
