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
 * After training, the held-out entries scored in an evaluation (#3873): one
 * card with the trained model's and its base's scores, one with a face for
 * the verdict. Contract: `dev-docs/training.md` > Held-out scoring.
 */
import { Link } from "react-router-dom";
import { Icon, Spinner } from "@filigran/design-system";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { useFormatter } from "@/i18n";
import {
  HELD_OUT_VERDICT_FACE,
  HELD_OUT_VERDICT_HINT,
  HELD_OUT_VERDICT_LABEL,
  HELD_OUT_VERDICT_TONE,
  formatScore,
  formatScoreDelta,
} from "@/lib/evaluation-training";
import type { HeldOutScoring } from "@/types";

const LINK =
  "inline-flex items-center gap-1.5 rounded-sm content-compact font-medium text-accent hover:underline focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-focus";

/** What the card says while there is no score yet. @i18n-keys */
const PENDING_TEXT = {
  waiting: "The trained model and its base answer the held-out entries once the training ends.",
  scoring: "The evaluation is scoring the answers.",
} as const;

function ScoreRow({ label, score, runId }: { label: string; score: number | null | undefined; runId?: string }) {
  const { t_i18n } = useFormatter();
  return (
    <div className="flex items-baseline justify-between gap-3">
      <dt className="text-default-secondary">{label}</dt>
      <dd className="flex items-baseline gap-2 tabular-nums">
        <span className="text-2xl font-bold text-default-primary">{formatScore(score)}</span>
        {runId && (
          <Link to={`/evaluations/runs/${runId}`} className={LINK} aria-label={t_i18n("Open the run: {name}", { name: label })}>
            <Icon name="external-link" size={16} aria-hidden />
          </Link>
        )}
      </dd>
    </div>
  );
}

function ScoresCard({ scoring }: { scoring: HeldOutScoring }) {
  const { t_i18n } = useFormatter();
  const { status, runs, comparison } = scoring;
  const cut = scoring.cut.fine_tuned + scoring.cut.base;
  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between gap-2 pb-2">
        <CardTitle className="content-base">{t_i18n("Held-out evaluation")}</CardTitle>
        <Link to={`/evaluations/${scoring.evaluation_id}`} className={LINK}>
          {scoring.evaluation_name ?? t_i18n("Deleted evaluation")}
          <Icon name="arrow-right" size={16} aria-hidden />
        </Link>
      </CardHeader>
      <CardContent className="space-y-3 content-compact">
        {(status === "waiting" || status === "scoring") && (
          <p className="flex items-center gap-2 text-default-secondary">
            {status === "scoring" && <Spinner size="sm" label={t_i18n("Loading")} />}
            {t_i18n(PENDING_TEXT[status])}
          </p>
        )}
        {(status === "unanswered" || status === "failed") && (
          <div className="space-y-1">
            <p className="font-semibold text-feedback-error-primary">
              {status === "unanswered" ? t_i18n("The held-out entries were not answered") : t_i18n("The scoring failed")}
            </p>
            {scoring.error && <p className="whitespace-pre-wrap text-default-primary">{scoring.error}</p>}
          </div>
        )}
        {runs && (
          <dl className="space-y-1">
            <ScoreRow label={t_i18n("Fine-tuned")} score={runs.fine_tuned.score} runId={runs.fine_tuned.id} />
            <ScoreRow label={t_i18n("Base model")} score={runs.base.score} runId={runs.base.id} />
          </dl>
        )}
        {comparison && (
          <p className="text-default-secondary">
            {t_i18n("Improved on {improved} and regressed on {regressed} of {entries, plural, one {# entry} other {# entries}}.", {
              improved: comparison.improved,
              regressed: comparison.regressed,
              entries: comparison.entries,
            })}
          </p>
        )}
        {status !== "waiting" && status !== "unanswered" && (
          <p className="text-default-secondary">
            {t_i18n("{answered} of {entries, plural, one {# held-out entry} other {# held-out entries}} answered.", {
              answered: Math.min(scoring.answered.fine_tuned, scoring.answered.base),
              entries: scoring.entries,
            })}
            {cut > 0 && ` ${t_i18n("{count, plural, one {# answer} other {# answers}} hit the length limit.", { count: cut })}`}
          </p>
        )}
      </CardContent>
    </Card>
  );
}

function MoodCard({ scoring }: { scoring: HeldOutScoring }) {
  const { t_i18n } = useFormatter();
  const comparison = scoring.comparison;
  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="content-base">{t_i18n("Verdict")}</CardTitle>
      </CardHeader>
      <CardContent className="flex items-center gap-4">
        <span className="text-6xl leading-none" role="img" aria-label={comparison ? t_i18n(HELD_OUT_VERDICT_LABEL[comparison.verdict]) : t_i18n("No verdict yet")}>
          {comparison ? HELD_OUT_VERDICT_FACE[comparison.verdict] : "⏳"}
        </span>
        <div className="min-w-0 space-y-0.5">
          {comparison ? (
            <>
              <p className={`text-xl font-bold ${HELD_OUT_VERDICT_TONE[comparison.verdict]}`}>
                {t_i18n(HELD_OUT_VERDICT_LABEL[comparison.verdict])}
                <span className="ml-2 tabular-nums">{t_i18n("{delta} pts", { delta: formatScoreDelta(comparison.mean_delta) })}</span>
              </p>
              <p className="content-compact text-default-secondary">{t_i18n(HELD_OUT_VERDICT_HINT[comparison.verdict])}</p>
            </>
          ) : (
            <p className="content-compact text-default-secondary">{t_i18n("The verdict appears once both answer sets are scored.")}</p>
          )}
        </div>
      </CardContent>
    </Card>
  );
}

/** Both cards; nothing when the job does not score its held-out entries. */
export function HeldOutScoringCards({ scoring }: { scoring: HeldOutScoring | null }) {
  if (!scoring) return null;
  return (
    <div className="grid gap-4 md:grid-cols-[2fr_1fr]">
      <ScoresCard scoring={scoring} />
      <MoodCard scoring={scoring} />
    </div>
  );
}
