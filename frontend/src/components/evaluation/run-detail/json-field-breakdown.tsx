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

// The field-by-field breakdown of a JSON answer scored against its expected fields.

import { Icon } from "@filigran/design-system";
import { useState, type ReactNode } from "react";
import { Badge } from "@/components/ui/badge";
import { InfoLabel, InfoTip } from "@/components/ui/info-tip";
import { FIELD_STATUS_DESCRIPTIONS, fieldModeCopy } from "@/lib/evaluation-glossary";
import { cn } from "@/lib/utils";
import { useFormatter } from "@/i18n";
import type { JsonFieldAccuracyDetail, JsonFieldScore } from "@/types";
import { RUN_PAGE_NOTES } from "./notes";

/** Status → label for the per-field JSON breakdown, read by `t_i18n`: catalog
 * keys `validate-i18n` checks. @i18n-keys */
const FIELD_STATUS_LABELS = {
  correct: "Correct",
  incorrect: "Incorrect",
  missing: "Missing",
  extra: "Extra",
  excluded: "Excluded",
} as const;

/** Status → colour, kept apart from the labels above, whose every value is a catalog key.
 *
 * `excluded` is neutral, not red: a field left out by configuration is not the
 * agent's failure. */
const FIELD_STATUS_CLASSES: Record<keyof typeof FIELD_STATUS_LABELS, string> = {
  correct: "border-feedback-success-primary/30 text-feedback-success-primary",
  incorrect: "border-feedback-error-primary/30 text-feedback-error-primary",
  missing: "border-feedback-alert-primary/30 text-feedback-warning-primary",
  extra: "border-filigran-ia-primary/30 text-filigran-ia-primary",
  excluded: "border-elevation-subtle-soft text-default-secondary",
};

function isFieldStatus(bucket: string): bucket is keyof typeof FIELD_STATUS_LABELS {
  return Object.prototype.hasOwnProperty.call(FIELD_STATUS_LABELS, bucket);
}

/** Which of the five buckets a reported field belongs to.
 *
 * `matched` splits into correct/incorrect on the score: a partially-credited
 * free-text field is matched but not correct, and that is the case a reader looks for. */
function fieldBucket(field: JsonFieldScore): string {
  if (field.status !== "matched") return field.status;
  return field.score === 1 ? "correct" : "incorrect";
}

/** Percent text for a field score, never rounding a partial score to a perfect one.
 *
 * `Math.round` alone would print a token-F1 of 0.9975 as "100%" beside an
 * "Incorrect" badge. The number is clamped instead of loosening the bucket: 100%
 * means perfect and 0% means nothing earned, both exactly. */
function formatFieldScore(score: number): string {
  const percent = Math.round(score * 100);
  if (percent === 100 && score < 1) return "99%";
  if (percent === 0 && score > 0) return "1%";
  return `${percent}%`;
}

/** A field result's badge, which says what the result means on focus or hover. */
function FieldStatusBadge({ bucket, className, children }: { bucket: string; className?: string; children: ReactNode }) {
  const { t_i18n } = useFormatter();
  const badge = (
    <Badge variant="outline" className={cn("text-[9px]", isFieldStatus(bucket) && FIELD_STATUS_CLASSES[bucket], className)}>
      {children}
    </Badge>
  );
  if (!isFieldStatus(bucket)) return badge;
  return <InfoLabel content={t_i18n(FIELD_STATUS_DESCRIPTIONS[bucket])}>{badge}</InfoLabel>;
}

export function JsonFieldBreakdown({ detail }: { detail: JsonFieldAccuracyDetail | null }) {
  const { t_i18n } = useFormatter();
  const [open, setOpen] = useState(false);
  const fields = detail?.per_field ?? [];
  if (!detail || fields.length === 0) return null;

  const counts = ["correct", "incorrect", "missing", "extra", "excluded"]
    .map((bucket) => ({ bucket, n: fields.filter((f) => fieldBucket(f) === bucket).length }))
    .filter((c) => c.n > 0);

  return (
    <div className="rounded-sm border border-accent/20 bg-accent/[0.04] px-3 py-2 space-y-2">
      {/* The toggle holds the title only: the badges beside it explain themselves on
          focus, and a focusable element inside a button is unreachable. */}
      <div className="flex w-full flex-wrap items-center gap-2 content-base">
        <button
          type="button"
          onClick={() => setOpen(!open)}
          className="flex items-center gap-2"
          aria-expanded={open}
        >
          {open ? <Icon name="chevron-down" className="h-3 w-3" /> : <Icon name="chevron-right" className="h-3 w-3" />}
          <span className="text-accent font-medium">{t_i18n("Per-Field Scoring")}</span>
          <span className="text-default-secondary">—</span>
          <span className="text-default-primary font-bold">{fields.length}</span>
          <span className="content-caption text-default-secondary">
            {fields.length === 1 ? t_i18n("field") : t_i18n("fields")}
          </span>
        </button>
        <InfoTip content={t_i18n(RUN_PAGE_NOTES.perFieldScoring)} label={t_i18n("What Per-Field Scoring shows")} />
        {detail.exact_object_match && (
          <InfoLabel content={t_i18n(RUN_PAGE_NOTES.exactMatch)}>
            <Badge variant="outline" className="text-[9px] border-feedback-success-primary/30 text-feedback-success-primary">
              {t_i18n("Exact match")}
            </Badge>
          </InfoLabel>
        )}
        <div className="ml-auto flex items-center gap-1.5">
          {counts.map(({ bucket, n }) => (
            <FieldStatusBadge key={bucket} bucket={bucket}>
              {n} {isFieldStatus(bucket) ? t_i18n(FIELD_STATUS_LABELS[bucket]) : bucket}
            </FieldStatusBadge>
          ))}
        </div>
      </div>

      {open && (
        <div className="space-y-1 pt-1">
          {fields.map((field) => {
            const bucket = fieldBucket(field);
            const mode = fieldModeCopy(field.mode);
            return (
              <div
                key={field.pointer}
                className="flex items-center gap-2 rounded-sm border border-elevation-subtle-soft bg-elevation-hover px-2 py-1"
              >
                <span className="flex-1 truncate font-mono-plex text-[11px] text-default-primary">
                  {field.pointer}
                </span>
                {mode ? (
                  <InfoLabel content={t_i18n(mode.description)} className="content-caption whitespace-nowrap text-default-secondary">
                    {t_i18n(mode.label)}
                  </InfoLabel>
                ) : (
                  <span className="content-caption text-default-secondary">{field.mode}</span>
                )}
                {/* Only non-default weights show, so the changed ones stand out. */}
                {field.weight !== 1 && (
                  <InfoLabel content={t_i18n(RUN_PAGE_NOTES.fieldWeight)} className="content-caption font-mono-plex text-default-secondary">
                    ×{field.weight}
                  </InfoLabel>
                )}
                {/* `—`, never 0: a field that was not compared did not score zero. */}
                <span className="w-12 text-right font-mono-plex text-[11px] tabular-nums text-default-primary">
                  {field.score == null ? (
                    <InfoLabel content={t_i18n(RUN_PAGE_NOTES.fieldNotCompared)}>—</InfoLabel>
                  ) : (
                    formatFieldScore(field.score)
                  )}
                </span>
                <FieldStatusBadge bucket={bucket} className="shrink-0">
                  {isFieldStatus(bucket) ? t_i18n(FIELD_STATUS_LABELS[bucket]) : bucket}
                </FieldStatusBadge>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
