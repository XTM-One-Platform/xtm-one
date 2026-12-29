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

// The run's tags, the baseline included.

import { Icon } from "@filigran/design-system";
import { useState } from "react";
import { useRunTags, usePatchRunTags } from "@/hooks/api/useEvaluationApi";
import { Badge } from "@/components/ui/badge";
import { CountBadge } from "@/components/ui/count-badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Tip } from "@/components/ui/tooltip";
import { useToast } from "@/components/ui/toast";
import { InfoLabel, InfoTip } from "@/components/ui/info-tip";
import { EVALUATION_TERMS } from "@/lib/evaluation-glossary";
import { useFormatter } from "@/i18n";
import { RUN_TAG_BASELINE_KEY } from "@/lib/constants";
import { useAiActionDisabled, useAiDisabledReason } from "@/hooks/useAiDisabled";

// Run Tags panel: mutable run-level tags. Baseline is agent-scoped, so it shows
// as a read-only indicator from the run's agent-derived `is_baseline`.
// ---------------------------------------------------------------------------

export function RunTagsPanel({
  runId,
  canManage,
  isBaseline = false,
  effectiveTags,
}: {
  runId: string;
  canManage: boolean;
  isBaseline?: boolean;
  effectiveTags?: Record<string, string>;
}) {
  const { t_i18n } = useFormatter();
  const { data } = useRunTags(runId);
  const patchTags = usePatchRunTags();
  const aiOff = useAiActionDisabled();
  const aiOffReason = useAiDisabledReason();
  const { toast } = useToast();
  const [open, setOpen] = useState(false);
  const [newKey, setNewKey] = useState("");
  const [newValue, setNewValue] = useState("");

  const tags = data?.tags || {};
  const entries = Object.entries(tags);
  const newKeyReserved = newKey.trim() === RUN_TAG_BASELINE_KEY;

  // Inherited tags: keys from the evaluation or agent level that the run does not
  // override. Read-only, apart from the editable run-level tags.
  const inheritedEntries = Object.entries(effectiveTags || {}).filter(
    ([key]) => !(key in tags),
  );

  const applyPatch = (patch: Record<string, string | null>) => {
    patchTags.mutate(
      { runId, tags: patch },
      { onError: (e) => toast({ title: t_i18n("Failed to update tags"), description: e.message, variant: "error" }) },
    );
  };

  const addTag = () => {
    const key = newKey.trim();
    if (!key || newKeyReserved) return;
    applyPatch({ [key]: newValue.trim() || "true" });
    setNewKey("");
    setNewValue("");
  };

  const removeTag = (key: string) => applyPatch({ [key]: null });

  return (
    <Card className="layer-1 bg-elevation-default backdrop-blur-sm border-elevation-subtle-soft">
      {/* Collapsible like Parameters and Metrics, which share its column.
          Never hidden when empty: it carries the editor that adds the first tag. */}
      {/* The toggle holds the title only: the explanations beside it are tab stops
          of their own, which a button cannot contain. */}
      <div className="flex items-center gap-2 px-4 py-3">
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
          className="flex items-center gap-2 text-left content-base font-semibold"
        >
          {open ? <Icon name="chevron-down" className="h-4 w-4 text-default-secondary" /> : <Icon name="chevron-right" className="h-4 w-4 text-default-secondary" />}
          <Icon name="tag" className="h-4 w-4 text-accent" />
          {t_i18n("Run Tags")}
          <CountBadge variant="outline">{entries.length + inheritedEntries.length}</CountBadge>
        </button>
        <InfoTip content={t_i18n(EVALUATION_TERMS.runTags)} label={t_i18n("What run tags are")} />
        {/* Baseline stays in the collapsed header: it qualifies the run
            itself, not its tags. */}
        {isBaseline && (
          <InfoLabel content={t_i18n(EVALUATION_TERMS.baselineRun)}>
            <Badge variant="outline" className="gap-1 content-caption border-feedback-alert-primary/30 text-feedback-warning-primary">
              <Icon name="star" className="h-2.5 w-2.5 fill-feedback-alert-primary text-feedback-warning-primary" />
              {t_i18n("Baseline")}
            </Badge>
          </InfoLabel>
        )}
      </div>
      {open && (
      <CardContent className="pt-0 space-y-3">
        {entries.length > 0 ? (
          <div className="flex flex-wrap gap-1.5">
            {entries.map(([key, value]) => (
              <Badge
                key={key}
                variant="outline"
                className="gap-1 content-caption font-mono-plex"
              >
                {`${key}: ${value}`}
                {canManage && (
                  <Tip content={aiOffReason ?? t_i18n("Remove tag {key}", { key })} wrap="auto">
                    <button
                      type="button"
                      onClick={() => removeTag(key)}
                      disabled={patchTags.isPending || aiOff}
                      className="hover:text-feedback-error-primary transition-colors"
                      aria-label={t_i18n("Remove tag {key}", { key })}
                    >
                      <Icon name="x" className="h-2.5 w-2.5" />
                    </button>
                  </Tip>
                )}
              </Badge>
            ))}
          </div>
        ) : (
          <p className="content-compact text-default-secondary">{t_i18n("No tags.")}</p>
        )}
        {inheritedEntries.length > 0 && (
          <div className="space-y-1.5">
            <span className="content-caption font-medium uppercase tracking-wider text-default-secondary">
              {t_i18n("Inherited")}
            </span>
            <div className="flex flex-wrap gap-1.5">
              {inheritedEntries.map(([key, value]) => (
                <InfoLabel key={key} content={t_i18n("Inherited from the evaluation or agent: edit at that level.")}>
                  <Badge
                    variant="outline"
                    className="gap-1 content-caption font-mono-plex border-dashed text-default-secondary"
                  >
                    {`${key}: ${value}`}
                  </Badge>
                </InfoLabel>
              ))}
            </div>
          </div>
        )}
        {canManage && (
          <div className="flex items-center gap-2">
            <Tip content={newKeyReserved ? t_i18n("\"baseline\" is reserved: set the baseline agent on the evaluation.") : undefined}>
              <Input aria-label={t_i18n("key")}
                value={newKey}
                onChange={(e) => setNewKey(e.target.value)}
                placeholder={t_i18n("key")}
                className="h-8 content-compact"
                invalidTone="alert"
                aria-invalid={newKeyReserved || undefined}
                onKeyDown={(e) => e.key === "Enter" && !aiOff && addTag()}
              />
            </Tip>
            <Input aria-label={t_i18n("value (optional)")}
              value={newValue}
              onChange={(e) => setNewValue(e.target.value)}
              placeholder={t_i18n("value (optional)")}
              className="h-8 content-compact"
              onKeyDown={(e) => e.key === "Enter" && !aiOff && addTag()}
            />
            <Tip content={aiOffReason ?? t_i18n("Add tag")} wrap="auto">
              <Button aria-label={t_i18n("Add tag")} size="sm" variant="outline" onClick={addTag} disabled={!newKey.trim() || newKeyReserved || patchTags.isPending || aiOff} className="h-8 shrink-0">
                <Icon name="plus" className="h-3.5 w-3.5" />
              </Button>
            </Tip>
          </div>
        )}
      </CardContent>
      )}
    </Card>
  );
}
