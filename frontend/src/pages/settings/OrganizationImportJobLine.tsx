// SPDX-License-Identifier: Apache-2.0

import { TruncatedText } from "@/components/ui/truncated-text";
import type { ImportJobProgress, OrganizationImportJob } from "@/hooks/api/useOrganizationContextApi";
import { useFormatter } from "@/i18n";
import { formatList } from "@/lib/format-list";
import { formatCount } from "@/lib/number-format";
import { IMPORT_SOURCE_NAMES } from "@/lib/organization-profile";
import { formatTimeAgoLine } from "@/lib/relative-time";
import { cn } from "@/lib/utils";
import { Spinner } from "@filigran/design-system";

/** What each phase of a platform read is called on the row (#5216); a phase not listed is shown as "Reading". @i18n-keys */
const PHASE_LABELS = {
  devices: "Reading devices",
  software: "Reading software",
  vulnerabilities: "Reading vulnerabilities",
  owners: "Reading device owners",
} as const;

/**
 * Why a run failed, in each language (UX r1 B4 on #5221): the API answers a code, its detail (English, the platform's
 * own words) goes to the tooltip only. @i18n-keys
 */
const FAILURE_LABELS = {
  timeout: "Stopped at its time limit",
  interrupted: "Interrupted by a server restart",
  unreachable: "{platform} unreachable",
  refused: "Refused by {platform}",
  unexpected: "Unexpected error",
} as const satisfies Record<NonNullable<OrganizationImportJob["error_code"]>, string>;

/** The counts of a finished run, each said only when it is not zero (UX r1 A2 on #5221). @i18n-keys */
const COUNT_LABELS = {
  new: "{count} new",
  updated: "{count} updated",
  removed: "{count} removed",
  skipped: "{count} skipped",
} as const;

type ImportJobTone = "neutral" | "error" | "warning";

/** A background import in one line (the Last run cell), its whole wording in the tooltip, and the tone it is drawn in. */
interface ImportJobSummary {
  text: string;
  tip?: string;
  tone: ImportJobTone;
  busy: boolean;
}

/**
 * The background import of a row in words (#5216; UX r1 B2 to B4 on #5221): running with its progress, done with its
 * non-zero counts, failed with its reason; numbers compact and grouped by locale, relative times as the neighbour rows.
 */
export function useImportJobSummary() {
  const { t_i18n, locale, intl } = useFormatter();

  const duration = (seconds: number): string =>
    seconds < 60
      ? t_i18n("{count, plural, one {# second} other {# seconds}}", { count: Math.max(0, Math.round(seconds)) })
      : t_i18n("{count, plural, one {# minute} other {# minutes}}", { count: Math.round(seconds / 60) });

  const progressLine = (progress: ImportJobProgress | null): string => {
    if (!progress || (progress.pages === 0 && progress.total_rows === 0)) return t_i18n("Starting");
    return t_i18n("{phase}: {rowCount, plural, one {{rows} row} other {{rows} rows}}, {pageCount, plural, one {{pages} page} other {{pages} pages}}", {
      phase: t_i18n(progress.phase in PHASE_LABELS ? PHASE_LABELS[progress.phase as keyof typeof PHASE_LABELS] : "Reading"),
      rowCount: progress.rows,
      rows: formatCount(locale, progress.rows),
      pageCount: progress.pages,
      pages: formatCount(locale, progress.pages),
    });
  };

  return (job: OrganizationImportJob): ImportJobSummary => {
    if (job.state === "queued") return { text: t_i18n("Import queued"), tone: "neutral", busy: true };
    if (job.state === "running") return { text: progressLine(job.progress), tone: "neutral", busy: true };

    const ended = job.ended_at ? Date.parse(job.ended_at) : Number.NaN;
    const platform = IMPORT_SOURCE_NAMES[job.source] ?? job.source;
    if (job.state === "failed") {
      const reason = t_i18n(FAILURE_LABELS[job.error_code ?? "unexpected"], { platform });
      const text = formatTimeAgoLine(intl, ended, {
        line: (when) => t_i18n("Import failed {when}: {reason}", { when, reason }),
        justNow: () => t_i18n("Import failed just now: {reason}", { reason }),
        fallback: "",
      });
      return { text, tip: job.error ?? undefined, tone: "error", busy: false };
    }

    const result = job.result ?? {};
    const parts = (Object.keys(COUNT_LABELS) as (keyof typeof COUNT_LABELS)[])
      .filter((key) => (result[key] ?? 0) > 0)
      .map((key) => t_i18n(COUNT_LABELS[key], { count: formatCount(locale, result[key] ?? 0) }));
    const counts = parts.length > 0 ? formatList(parts, locale) : t_i18n("no change");
    const took = duration(result.duration_seconds ?? 0);
    const text = formatTimeAgoLine(intl, ended, {
      line: (when) => t_i18n("Imported {when}: {counts} in {duration}", { when, counts, duration: took }),
      justNow: () => t_i18n("Imported just now: {counts} in {duration}", { counts, duration: took }),
      fallback: "",
    });
    return { text, tip: result.warning || undefined, tone: result.warning ? "warning" : "neutral", busy: false };
  };
}

const TONE_CLASSES: Record<ImportJobTone, string> = {
  neutral: "text-default-secondary",
  error: "text-feedback-error-primary",
  warning: "text-feedback-warning-primary light:text-feedback-warning-tertiary",
};

/**
 * The background import of a row in the Last run column (#5216; UX r1 B2 on #5221): ONE line, cut with its whole
 * wording and the platform's detail in the tooltip, a spinner while it runs. Retry is in the row's actions menu.
 */
export function OrganizationImportJobLine({ job }: { job: OrganizationImportJob }) {
  const { t_i18n } = useFormatter();
  const summary = useImportJobSummary()(job);
  return (
    <span className="flex w-max max-w-[12rem] items-center gap-1.5" aria-live={summary.busy ? "polite" : undefined} data-testid={`organization-sources.import-${job.state}`}>
      {summary.busy && <Spinner size="sm" tone="inherit" label={t_i18n("Import running")} />}
      <TruncatedText text={summary.text} tip={summary.tip} className={cn("min-w-0", TONE_CLASSES[summary.tone])} />
    </span>
  );
}
