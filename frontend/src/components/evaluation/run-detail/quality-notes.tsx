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

// Why Overall Quality leaves entries out, and the notices an entry's extraction failure raises.

import { Icon } from "@filigran/design-system";
import { useResultMetrics } from "@/hooks/api/useEvaluationApi";
import { MetricName } from "@/components/evaluation/metric-name";
import { metricReasonLabel } from "@/lib/evaluation-headlines";
import { InfoLabel } from "@/components/ui/info-tip";
import { extractionFailureLabel } from "@/lib/evaluation-glossary";
import { useFormatter } from "@/i18n";
import { type ExtractionFailure, type PersistedMetricResult, EXTRACTION_FAILED_KEY } from "@/types";
import { RUN_PAGE_NOTES } from "./notes";

/** Why Overall Quality leaves entries out, one line per reason. */
export function CoverageReasons({ leftOut }: { leftOut: Record<string, number> }) {
  const { t_i18n } = useFormatter();
  return (
    <div className="space-y-0.5 text-left">
      <p>{t_i18n("Each metric is averaged over the entries where it has a value. These entries lack a value for at least one counted metric:")}</p>
      {Object.entries(leftOut).map(([reason, count]) => (
        <p key={reason}>
          {t_i18n("{count, plural, one {# entry} other {# entries}}: {reason}", {
            count,
            reason: reasonText(reason, t_i18n),
          })}
        </p>
      ))}
    </div>
  );
}

/**
 * Why an entry's quality metrics did not score, or scored 0: the reason and hint
 * stored with each outcome, which no other surface shows. Performance keys and the
 * extraction record have their own displays.
 */
export function QualityNotes({
  metricResults,
  runId,
  resultId,
}: {
  metricResults: Record<string, PersistedMetricResult> | null;
  /** The entry, to name its metrics as its Metrics strip does. */
  runId?: string;
  resultId?: string;
}) {
  const { t_i18n } = useFormatter();
  // The query the strip runs, shared: a metric not shown on the entry gets no note there
  // either (its reason is the shown metric's), and one with an entry name is named by it.
  const { data: entryMetrics } = useResultMetrics(runId ?? "", resultId);
  const onEntry = new Map((entryMetrics ?? []).map((m) => [m.key, m]));
  const notes = Object.entries(metricResults ?? {}).flatMap(([key, outcome]) => {
    if (!outcome || key.startsWith("performance.") || key === EXTRACTION_FAILED_KEY) return [];
    if (onEntry.get(key)?.shown_on_entry === false) return [];
    const detail = (outcome.detail ?? {}) as Record<string, unknown>;
    const reason = [detail.error_message, detail.message, detail.reason].find((text) => typeof text === "string");
    const hint = typeof detail.hint === "string" ? detail.hint : null;
    const notScored = outcome.status !== "scored";
    if (!notScored && outcome.value !== 0) return [];
    if (typeof reason !== "string" && !hint) return [];
    return [{ key, notScored, reason: typeof reason === "string" ? reason : null, hint }];
  });
  if (notes.length === 0) return null;
  return (
    <div className="rounded-sm border border-elevation-subtle-soft bg-elevation-hover p-3 content-compact space-y-1">
      <p className="font-medium text-default-secondary">{t_i18n("Quality notes")}</p>
      {notes.map((note) => (
        <p key={note.key}>
          <MetricName metricKey={note.key} entryLabel={onEntry.get(note.key)?.entry_label} className="font-medium" />
          {" — "}
          {note.notScored ? (
            <InfoLabel content={t_i18n(RUN_PAGE_NOTES.metricLeftOut)}>{t_i18n("left out")}</InfoLabel>
          ) : (
            t_i18n("scored 0")
          )}
          {note.reason && `: ${reasonText(note.reason, t_i18n)}`}
          {note.hint && <span className="block text-default-secondary">{note.hint}</span>}
        </p>
      ))}
    </div>
  );
}

/** A reason as the reader sees it: a code's translated label, else the backend's sentence. */
function reasonText(reason: string, t_i18n: (key: string) => string): string {
  const label = metricReasonLabel(reason);
  return label ? t_i18n(label) : reason;
}

/** A failed prediction extraction.
 *
 * Read from `execution_details.metric_results` directly, NOT from the metrics
 * endpoint: an `invalid` outcome writes no `EvaluationMetric` row, so the strip
 * below never receives it and a disclosure built there would be silently empty.
 */
export function ExtractionFailureNotice({
  failure,
  metricResults,
}: {
  failure: ExtractionFailure | null;
  metricResults: Record<string, PersistedMetricResult> | null;
}) {
  const { t_i18n } = useFormatter();
  if (!failure) return null;
  // The family's metrics say which side failed: scored 0 when the answer did. A
  // result recorded before those metrics existed stores none, so it says neither.
  const familyOutcomes = Object.entries(metricResults ?? {}).filter(
    ([key]) => !key.startsWith("performance.") && key !== EXTRACTION_FAILED_KEY,
  );
  const answerAtFault = familyOutcomes.some(([, outcome]) => outcome?.status === "scored");
  const where = failure.operation
    ? `${failure.operation}${failure.operation_index ? ` (step ${failure.operation_index})` : ""}`
    : null;
  return (
    <div className="rounded-sm border border-feedback-alert-primary/40 bg-feedback-alert-primary/5 p-3 content-base">
      <div className="flex items-start gap-2">
        <Icon name="triangle-alert" className="h-4 w-4 mt-0.5 shrink-0 text-feedback-warning-primary" />
        <div>
          <p className="font-medium">
            {t_i18n("Extraction failed")} — {extractionFailureLabel(failure.reason, t_i18n)}
          </p>
          <p className="text-default-secondary">{failure.message}</p>
          {where && (
            <p className="content-compact text-default-secondary mt-1">
              {t_i18n("Operation")}: {where}
              {failure.path ? ` · ${t_i18n("Path")}: ${failure.path}` : ""}
              {failure.expected_kind && failure.actual_kind
                ? ` · ${t_i18n("Expected {expected}, got {actual}", {
                    expected: failure.expected_kind,
                    actual: failure.actual_kind,
                  })}`
                : ""}
            </p>
          )}
          {familyOutcomes.length > 0 && (
            <p className="content-compact text-default-secondary mt-1">
              {answerAtFault
                ? t_i18n("The agent's answer could not be extracted, so the entry's quality metrics score 0 and count in the run's average.")
                : t_i18n("The extractor's configuration caused this, so the entry is left out of Overall Quality.")}
            </p>
          )}
        </div>
      </div>
    </div>
  );
}
