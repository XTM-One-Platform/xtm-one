// SPDX-License-Identifier: Apache-2.0

/**
 * The finding behind one row of the case asset table (#6338), in a panel over the case page: opened from the row's
 * state badge, so the reader sees why the device is in its state without leaving the case (Sam, 20 Dec 2026). One
 * section per source that reports the case product on the device, then the other products a source reports there,
 * each with the finding's link at its source and its own page. On a case no version closes (#6581) the check that
 * speaks for the asset comes first. Everything comes from the case read: no second request.
 */
import type * as React from "react";
import { Link as RouterLink } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { SlideOver } from "@/components/ui/slide-over";
import { ToneBadge } from "@/components/ui/tone-badge";
import type { CtemCaseAssetCheck, CtemCaseAssetRow, CtemCaseAssetSource } from "@/hooks/api/useCtemCasesApi";
import { findingPath } from "@/hooks/api/useCtemSignalsApi";
import { useFormatter } from "@/i18n";
import { formatList } from "@/lib/format-list";
import { signalProviderName } from "@/lib/signal-provider-name";
import { CHECK_RESULT_LABEL, ROW_STATE_LABEL, ROW_STATE_TONE, SOURCE_STATE_TONE, sourceStateLabel, sourcesByState, stateReason } from "./case-asset-rows";
import { safeHref } from "./finding-detail";
import { INVENTORY_PATH } from "./inventory";
import { SourceLogo } from "./inventory-icons";

const linkClass = "font-medium text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus rounded-sm";

function Fact({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex min-w-0 flex-col gap-0.5">
      <dt className="content-compact text-default-secondary">{label}</dt>
      <dd className="min-w-0 break-words">{children}</dd>
    </div>
  );
}

/** One finding of a source on the device: what it names, its state and its dates, its links. */
function SourceFinding({ source, product }: { source: CtemCaseAssetSource; product: string | null }) {
  const { t_i18n, intl } = useFormatter();
  const name = signalProviderName(source.provider, t_i18n);
  const when = (at: string | null | undefined) => (at ? intl.formatDate(at, { dateStyle: "medium", timeStyle: "short" }) : null);
  const atSource = safeHref(source.source_link);
  const shown = source.product || product;
  const facts: [string, string | null][] = [
    [t_i18n("Product"), shown],
    [t_i18n("Version seen"), source.installed_version ?? null],
    [t_i18n("Fixed version"), source.fixed_version ?? null],
    [t_i18n("First seen"), when(source.first_seen)],
    // When the source last listed the finding, never when the device was last seen (#6688).
    [t_i18n("Last listed"), when(source.last_seen)],
    [t_i18n("Fixed at the source"), when(source.fixed_at)],
  ];
  return (
    <section className="flex flex-col gap-2 rounded-sm border border-elevation-subtle p-3" data-testid="ctem-case-asset-drawer-source" data-source={source.provider} aria-label={name}>
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <SourceLogo source={source.provider} />
        <span className="content-base font-medium">{name}</span>
        <ToneBadge tone={SOURCE_STATE_TONE[source.state]}>{t_i18n(sourceStateLabel(source))}</ToneBadge>
      </div>
      {source.title && <p className="content-compact break-words">{source.title}</p>}
      <dl className="grid grid-cols-1 gap-x-6 gap-y-2 sm:grid-cols-2">
        {facts
          .filter(([, value]) => value)
          .map(([label, value]) => (
            <Fact key={label} label={label}>
              {value}
            </Fact>
          ))}
      </dl>
      {(atSource || source.finding_id) && (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
          {atSource && (
            <a href={atSource} target="_blank" rel="noreferrer noopener" className={`inline-flex items-center gap-1 ${linkClass}`} data-testid="ctem-case-asset-drawer-at-source">
              {t_i18n("Open in {source}", { source: name })}
              <Icon name="external-link" size={16} aria-hidden />
            </a>
          )}
          {source.finding_id && (
            <RouterLink to={findingPath(source.finding_id)} className={linkClass} data-testid="ctem-case-asset-drawer-finding-page">
              {t_i18n("Open the finding page")}
            </RouterLink>
          )}
        </div>
      )}
    </section>
  );
}

/** The check of the case that speaks for the asset (#6581): who ran it, what it answered, when, under which reference. */
function CheckEvidence({ check }: { check: CtemCaseAssetCheck }) {
  const { t_i18n, intl } = useFormatter();
  const name = check.provider ? signalProviderName(check.provider, t_i18n) : t_i18n("Check");
  const cleared = check.result === "passed" || check.result === "not_exposed";
  return (
    <section className="flex flex-col gap-2 rounded-sm border border-elevation-subtle p-3" data-testid="ctem-case-asset-drawer-check" data-source={check.provider ?? undefined} aria-label={name}>
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        {check.provider && <SourceLogo source={check.provider} />}
        <span className="content-base font-medium">{name}</span>
        <ToneBadge tone={cleared ? "green" : check.result === "mitigated" ? "blue" : "orange"}>{t_i18n(CHECK_RESULT_LABEL[check.result])}</ToneBadge>
      </div>
      <dl className="grid grid-cols-1 gap-x-6 gap-y-2 sm:grid-cols-2">
        {check.at && <Fact label={t_i18n("Checked on (asset check)")}>{intl.formatDate(check.at, { dateStyle: "medium", timeStyle: "short" })}</Fact>}
        {check.ref && <Fact label={t_i18n("Reference")}>{check.ref}</Fact>}
      </dl>
    </section>
  );
}

export function CaseAssetFindingDrawer({ row, onClose }: { row: CtemCaseAssetRow | null; onClose: () => void }) {
  const { t_i18n, intl } = useFormatter();
  const reason = row
    ? stateReason(row, (p) => signalProviderName(p, t_i18n), (at) => intl.formatDate(at, { dateStyle: "medium" }), (items) => formatList(items, intl.locale))
    : null;
  const deviceHref = row?.in_inventory && row.asset_id ? `${INVENTORY_PATH}/assets/${encodeURIComponent(row.asset_id)}` : null;
  return (
    <SlideOver open={!!row} onClose={onClose} label={row?.by_check ? t_i18n("Check of this device") : t_i18n("Finding on this device")} width="w-full sm:w-[min(640px,90vw)]">
      {row && reason && (
        <div className="flex h-full min-h-0 flex-col" data-testid="ctem-case-asset-drawer">
          <div className="flex items-start justify-between gap-3 border-b border-elevation-subtle p-4">
            <div className="flex min-w-0 flex-col gap-1">
              <h2 className="title-sm break-words">{row.name}</h2>
              <span className="flex flex-wrap items-center gap-2">
                <ToneBadge tone={ROW_STATE_TONE[row.state]}>{t_i18n(ROW_STATE_LABEL[row.state])}</ToneBadge>
                <span className="min-w-0 break-words content-compact text-default-secondary" data-testid="ctem-case-asset-drawer-reason">
                  {t_i18n(reason.key, reason.values)}
                </span>
              </span>
              {deviceHref && (
                <RouterLink to={deviceHref} className={`self-start ${linkClass}`} data-testid="ctem-case-asset-drawer-device">
                  {t_i18n("Open the device page")}
                </RouterLink>
              )}
            </div>
            <Button variant="ghost" size="sm" onClick={onClose} data-testid="ctem-case-asset-drawer-close">
              <Icon name="x" size={16} aria-hidden />
              {t_i18n("Close")}
            </Button>
          </div>
          <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto p-4 content-base">
            {row.check && <CheckEvidence check={row.check} />}
            {!row.check && row.sources.length === 0 && (row.other_products ?? []).length === 0 && (
              <p className="content-compact text-default-secondary" data-testid="ctem-case-asset-drawer-no-finding">
                {/* The case's own signal reports the device: never "no source" under a header that says so (UX round 1 on #7086, B2). */}
                {row.signal_version
                  ? t_i18n("Beyond the signal of this case, no source reports a finding on this device.")
                  : t_i18n("No source reports a finding on this device.")}
              </p>
            )}
            {sourcesByState(row.sources).map((source) => (
              <SourceFinding key={`${source.provider}:${source.product ?? ""}`} source={source} product={null} />
            ))}
            {(row.other_products ?? []).length > 0 && (
              <h3 className="content-compact font-medium">{t_i18n("Other products on this device")}</h3>
            )}
            {(row.other_products ?? []).flatMap((other) =>
              sourcesByState(other.sources).map((source) => (
                <SourceFinding key={`other:${other.product ?? ""}:${source.provider}`} source={source} product={other.product} />
              )),
            )}
          </div>
        </div>
      )}
    </SlideOver>
  );
}
