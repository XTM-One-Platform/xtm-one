// SPDX-License-Identifier: Apache-2.0

/**
 * The pieces of a destination card (#5267, Sam 13 Dec 2026: compact, stats, mini charts, actions in the menu, errors
 * behind a button): the KPI tiles with their run bars, the skipped reasons as one stacked bar, the chips, the dialog of
 * a failed run and the dialog that purges or restores a source. One set for every destination module.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { InfoTip } from "@/components/ui/info-tip";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, settingsFieldLabelId } from "@/components/ui/settings-form";
import { Tip } from "@/components/ui/tooltip";
import { useToast } from "@/components/ui/toast";
import { useEveryCtemAddedSource, usePurgeDestinationSource, type DestinationModuleView, type DestinationRun, type DestinationRunPoint } from "@/hooks/api/useCtemSignalsApi";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { moduleName, skipReasonLabel } from "./destination-labels";
import { providerDisplayName } from "./signals-sources-model";

/** The colour of each skip reason in the stacked bar, in the order of the bar (largest first). */
const SKIP_TONES = [
  "var(--color-accent)",
  "var(--color-feedback-info-primary)",
  "var(--color-feedback-warning-primary)",
  "var(--color-feedback-alert-primary)",
  "var(--color-feedback-neutral-primary)",
  "var(--color-default-secondary)",
] as const;

/**
 * One bar per past run, scaled on the largest: the trend of a tile at a glance (aria-hidden, the tile's figure is the
 * accessible value). Fewer than two runs draw nothing.
 */
function RunBars({ values, tone, testId }: { values: number[]; tone: string; testId?: string }) {
  if (values.length < 2) return null;
  const max = Math.max(1, ...values);
  return (
    <div className="flex h-5 items-end gap-px" aria-hidden="true" data-testid={testId}>
      {values.map((v, i) => (
        <span
          key={i}
          className="min-w-0 flex-1 rounded-[1px]"
          style={{ height: `${Math.max(v > 0 ? 12 : 4, (v / max) * 100)}%`, background: tone, opacity: v > 0 ? 1 : 0.25 }}
        />
      ))}
    </div>
  );
}

/** A KPI tile: the figure, its short label, an optional explanation and the bars of the last runs. */
export function StatTile({
  label,
  value,
  tone = "neutral",
  info,
  infoLabel,
  history,
  barTone = "var(--color-accent)",
  testId,
}: {
  label: string;
  value: string;
  tone?: "neutral" | "error";
  info?: string;
  infoLabel?: string;
  history?: number[];
  barTone?: string;
  testId?: string;
}) {
  return (
    <div className="flex min-w-0 flex-col gap-1 rounded-md border border-elevation-subtle px-2.5 py-2" data-testid={testId} data-tone={tone}>
      <div className="flex min-w-0 items-center gap-1">
        <span className="min-w-0 break-words content-caption text-default-secondary">{label}</span>
        {info && <InfoTip content={info} label={infoLabel ?? label} className="[&_svg]:size-3.5" />}
      </div>
      <span className={cn("title-xs tabular-nums", tone === "error" && "text-feedback-error-primary")}>{value}</span>
      {history && <RunBars values={history} tone={barTone} testId={testId ? `${testId}-bars` : undefined} />}
    </div>
  );
}

/** The findings in scope that stayed home, as one stacked bar with its legend, largest reason first (#5062). */
export function SkippedBar({ skipped }: { skipped: [string, number][] }) {
  const { t_i18n } = useFormatter();
  const n = useNumberFormat();
  const total = skipped.reduce((sum, [, count]) => sum + count, 0);
  if (total === 0) return null;
  return (
    <div className="space-y-1.5" data-testid="ctem-destination-skipped">
      <div className="content-caption text-default-secondary">{t_i18n("Findings skipped, by reason")}</div>
      <div className="flex h-2 w-full overflow-hidden rounded-full bg-elevation-hover" aria-hidden="true">
        {skipped.map(([reason, count], i) => (
          <span key={reason} style={{ width: `${(count / total) * 100}%`, background: SKIP_TONES[i % SKIP_TONES.length] }} />
        ))}
      </div>
      <ul className="flex flex-wrap gap-x-3 gap-y-0.5 content-caption">
        {skipped.map(([reason, count], i) => (
          <li key={reason} className="flex min-w-0 items-center gap-1.5" data-reason={reason}>
            <span className="size-2 shrink-0 rounded-full" style={{ background: SKIP_TONES[i % SKIP_TONES.length] }} aria-hidden="true" />
            <span className="min-w-0 break-words text-default-secondary">{t_i18n(skipReasonLabel(reason))}</span>
            <span className="tabular-nums">{n.count(count)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** A small rounded label (a source, the scope, a warning); `tip` explains it on hover and focus. */
export function Chip({ children, tone = "neutral", tip, testId }: { children: React.ReactNode; tone?: "neutral" | "warning"; tip?: string; testId?: string }) {
  const chip = (
    <span
      className={cn(
        "inline-flex max-w-full items-center gap-1 rounded-sm border px-2 py-0.5 content-caption",
        tone === "warning" ? "border-alert-warning bg-alert-warning text-default-primary" : "border-elevation-subtle text-default-secondary",
        tip && "cursor-help focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-focus",
      )}
      tabIndex={tip ? 0 : undefined}
      data-testid={testId}
    >
      {tone === "warning" && <Icon name="triangle-alert" size={16} className="size-3.5" aria-hidden />}
      <span className="truncate">{children}</span>
    </span>
  );
  return tip ? <Tip content={tip}>{chip}</Tip> : chip;
}

/** The cause of a failed run by its kind, said in the person's language; null when the kind is not known. */
function errorCause(kind: DestinationRun["error_kind"], t_i18n: (key: string) => string): string | null {
  switch (kind) {
    case "timeout":
      return t_i18n("The module did not answer in time.");
    case "overload":
      return t_i18n("The module refused the load.");
    case "auth":
      return t_i18n("The module refused the token.");
    case "connection":
      return t_i18n("The module could not be reached.");
    default:
      return null;
  }
}

/** The label of the button of a failed run: the failed bundles of the total when the module pushes by bundle. */
export function failedRunLabel(run: DestinationRun, t_i18n: (key: string, values?: Record<string, string | number>) => string, count: (v: number) => string): string {
  if (typeof run.bundles_failed === "number" && typeof run.bundles_total === "number" && run.bundles_total > 0) {
    return t_i18n("Last run failed: {failed, plural, one {# bundle} other {# bundles}} of {total}", { failed: run.bundles_failed, total: count(run.bundles_total) });
  }
  return t_i18n("Last run failed");
}

/**
 * The failed run, behind its button: the cause by kind, the fix in Integrations only for an authentication or
 * connection error (an administrator's), then each failed bundle with its time and the module's own answer.
 */
export function RunErrorDialog({ module, run, admin, onClose }: { module: string; run: DestinationRun; admin: boolean; onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const name = moduleName(module);
  const cause = errorCause(run.error_kind, t_i18n);
  const fixable = admin && (run.error_kind === "auth" || run.error_kind === "connection");
  const bundles = run.bundle_errors ?? [];
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent size="lg" data-testid="ctem-destination-error-dialog">
        <DialogHeader>
          <DialogTitle>{t_i18n("The last run to {module} failed.", { module: name })}</DialogTitle>
          {run.last_run_at && (
            <DialogDescription>
              <DateTimeCell value={run.last_run_at} />
            </DialogDescription>
          )}
        </DialogHeader>
        <DialogBody className="space-y-3 content-base">
          {cause && <p data-testid="ctem-destination-error-cause">{cause}</p>}
          {fixable && (
            <p className="flex flex-wrap items-center gap-x-3 gap-y-1" data-testid="ctem-destination-error-fix">
              <span>{t_i18n("The last run to {module} failed: check its Base URL and token in Integrations.", { module: name })}</span>
              <Link to="/integrations" className="text-accent hover:underline">
                {t_i18n("Open Integrations")}
              </Link>
            </p>
          )}
          {bundles.length > 0 ? (
            <ul className="rounded-md border border-elevation-subtle" data-testid="ctem-destination-bundle-errors">
              {bundles.map((b, i) => (
                <li key={`${b.bundle}-${i}`} className="space-y-0.5 px-3 py-2 [&+&]:border-t [&+&]:border-elevation-subtle-soft">
                  <div className="flex flex-wrap items-baseline justify-between gap-2 content-compact">
                    <span className="font-medium">{t_i18n("Bundle {bundle}", { bundle: b.bundle })}</span>
                    {b.at && (
                      <span className="text-default-secondary">
                        <DateTimeCell value={b.at} />
                      </span>
                    )}
                  </div>
                  <p className="break-words content-compact text-default-secondary">{b.error}</p>
                </li>
              ))}
            </ul>
          ) : (
            run.error && <p className="break-words rounded-md bg-elevation-hover px-3 py-2 content-compact text-default-secondary">{run.error}</p>
          )}
        </DialogBody>
        <DialogFooter>
          <Button variant="secondary" onClick={onClose}>
            {t_i18n("Close")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/**
 * Purge a source from a destination, or restore one (UX r1 B3 on #4816: the providers of the added sources by display
 * name, never free text): the sources purged with Restore, then the picker, the consequence and Purge.
 */
export function PurgeSourceDialog({ view, onClose }: { view: DestinationModuleView; onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const purge = usePurgeDestinationSource();
  const sources = useEveryCtemAddedSource();
  const [provider, setProvider] = useState("");
  const run = view.destination;
  if (!run) return null;
  const purged = new Set(run.purged_providers.map((p) => p.toLowerCase()));
  const choices = [...new Set((sources.data ?? []).map((s) => s.provider.toLowerCase()))].filter((p) => !purged.has(p));
  const fieldId = `ctem-destination-purge-${view.module}`;
  const write = (p: string, restore: boolean) =>
    purge.mutate(
      { syncId: run.sync_id, provider: p, restore },
      {
        onSuccess: () => {
          toast({ title: restore ? t_i18n("Source restored") : t_i18n("Source purged"), variant: "success" });
          if (!restore) onClose();
        },
        onError: (err) => toast({ title: t_i18n("The destination was not changed"), description: err.message, variant: "error" }),
      },
    );
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent size="md" data-testid="ctem-destination-purge-dialog">
        <DialogHeader>
          <DialogTitle>{t_i18n("Purge a source from {module}", { module: moduleName(view.module) })}</DialogTitle>
          <DialogDescription>{t_i18n("Its findings are withdrawn at the next run.")}</DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-4">
          {run.purged_providers.length > 0 && (
            <div className="space-y-1" data-testid="ctem-destination-purged">
              <div className="content-caption text-default-secondary">{t_i18n("Purged sources")}</div>
              <ul className="space-y-1">
                {run.purged_providers.map((p) => (
                  <li key={p} className="flex items-center justify-between gap-2 content-base">
                    <span className="truncate">{providerDisplayName(p)}</span>
                    <Button size="sm" variant="secondary" onClick={() => write(p, true)} disabled={purge.isPending}>
                      {t_i18n("Restore")}
                    </Button>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {choices.length > 0 && (
            <SettingsField id={fieldId} label={t_i18n("Source")}>
              <SearchableSelect
                id={fieldId}
                aria-labelledby={settingsFieldLabelId(fieldId)}
                searchable="auto"
                value={provider}
                onValueChange={setProvider}
                placeholder={t_i18n("Choose a source")}
                options={choices.map((p) => ({ value: p, label: providerDisplayName(p) }))}
              />
            </SettingsField>
          )}
        </DialogBody>
        <DialogFooter className="flex flex-wrap justify-end gap-2">
          <Button variant="secondary" onClick={onClose}>
            {t_i18n("Cancel")}
          </Button>
          <Button variant="destructive" disabled={!provider || purge.isPending} onClick={() => write(provider, false)} data-testid="ctem-destination-purge-submit">
            {t_i18n("Purge")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** The runs of a history as the series of one count. */
export function series(history: DestinationRunPoint[] | undefined, key: "pushed" | "rejected" | "withdrawn"): number[] {
  return (history ?? []).map((point) => point[key]);
}
