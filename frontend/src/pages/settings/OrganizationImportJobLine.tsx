// SPDX-License-Identifier: Apache-2.0

import { Button } from "@/components/ui/button";
import { Tip } from "@/components/ui/tooltip";
import type { ImportJobProgress, OrganizationImportJob } from "@/hooks/api/useOrganizationContextApi";
import { useFormatter } from "@/i18n";
import { formatTimeAgo } from "@/lib/relative-time";
import { Spinner } from "@filigran/design-system";

/** What each phase of a platform read is called on the row (#5216); a phase not listed is shown as "Reading". */
const PHASE_LABELS: Record<string, string> = {
  devices: "Reading devices",
  software: "Reading software",
  vulnerabilities: "Reading vulnerabilities",
  owners: "Reading device owners",
};

/** How long a run took, in words: "42 seconds", "3 minutes". */
function useDuration() {
  const { t_i18n } = useFormatter();
  return (seconds: number): string =>
    seconds < 60
      ? t_i18n("{count, plural, one {# second} other {# seconds}}", { count: Math.max(0, Math.round(seconds)) })
      : t_i18n("{count, plural, one {# minute} other {# minutes}}", { count: Math.round(seconds / 60) });
}

/** The progress of a running import in one line: "Reading software: 12,400 rows, 3 pages". */
function useProgressLine() {
  const { t_i18n } = useFormatter();
  return (progress: ImportJobProgress | null): string => {
    if (!progress || (progress.pages === 0 && progress.total_rows === 0)) return t_i18n("Starting");
    const phase = t_i18n(PHASE_LABELS[progress.phase] ?? "Reading");
    return t_i18n("{phase}: {rows, plural, one {# row} other {# rows}}, {pages, plural, one {# page} other {# pages}}", {
      phase,
      rows: progress.rows,
      pages: progress.pages,
    });
  };
}

interface Props {
  job: OrganizationImportJob;
  /** Shown on a failed run when the person may start it again (administrators). */
  onRetry?: () => void;
  retrying?: boolean;
}

/**
 * The background import of a source row (#5216): running with its progress, done with its counts and duration,
 * failed with its reason and Retry. A run that ended more than a day ago is no longer listed by the API.
 */
export function OrganizationImportJobLine({ job, onRetry, retrying = false }: Props) {
  const { t_i18n, intl } = useFormatter();
  const progressLine = useProgressLine();
  const duration = useDuration();

  if (job.state === "queued" || job.state === "running") {
    return (
      <span className="flex items-center gap-1.5 content-compact text-default-secondary" aria-live="polite" data-testid="organization-sources.import-running">
        <Spinner size="sm" tone="inherit" label={t_i18n("Import running")} />
        <span className="min-w-0">
          {job.state === "queued" ? t_i18n("Import queued") : t_i18n("Importing")}
          {job.state === "running" && <span className="block">{progressLine(job.progress)}</span>}
        </span>
      </span>
    );
  }

  const when = job.ended_at ? formatTimeAgo(intl, job.ended_at) : "";
  if (job.state === "failed") {
    return (
      <span className="flex flex-wrap items-center gap-x-2 gap-y-1 content-compact" data-testid="organization-sources.import-failed">
        <Tip content={job.error ?? t_i18n("The import failed.")}>
          <span className="line-clamp-2 max-w-[16rem] text-feedback-error-primary" tabIndex={0}>
            {t_i18n("Import failed {when}: {reason}", { when, reason: job.error ?? t_i18n("no reason given") })}
          </span>
        </Tip>
        {onRetry && (
          <Button variant="secondary" size="sm" onClick={onRetry} disabled={retrying} data-testid="organization-sources.import-retry">
            {t_i18n("Retry")}
          </Button>
        )}
      </span>
    );
  }

  const result = job.result ?? {};
  const counts = t_i18n("{added} new, {updated} updated, {removed} removed, {skipped} skipped", {
    added: result.new ?? 0,
    updated: result.updated ?? 0,
    removed: result.removed ?? 0,
    skipped: result.skipped ?? 0,
  });
  const line = t_i18n("Imported {when}: {counts} in {duration}", { when, counts, duration: duration(result.duration_seconds ?? 0) });
  return result.warning ? (
    <Tip content={result.warning}>
      <span className="block max-w-[16rem] line-clamp-2 content-compact text-feedback-warning-primary light:text-feedback-warning-tertiary" tabIndex={0} data-testid="organization-sources.import-done">
        {line}
      </span>
    </Tip>
  ) : (
    <span className="block max-w-[16rem] line-clamp-2 content-compact text-default-secondary" data-testid="organization-sources.import-done">
      {line}
    </span>
  );
}
