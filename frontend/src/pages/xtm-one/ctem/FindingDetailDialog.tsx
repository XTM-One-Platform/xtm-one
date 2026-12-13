// SPDX-License-Identifier: Apache-2.0

/**
 * One exposure finding opened in a dialog (#5293): a click on the whole row of any findings table (the asset page,
 * the asset group page, a signal source page) shows every field of the finding in one place. The title is what the
 * finding is (its CVE, software and version), the facts follow in reading order: the software, the advisory with its
 * public record, the risk (severity, CVSS, EPSS, KEV, fix), the weaknesses, the state, where it was read (the source
 * and its link, the trigger path), where it is (the asset and its identity keys), when (first and last seen, fixed)
 * and the case it joined. A field the row does not carry is left out; the asset and the case are links, never ids.
 */
import type * as React from "react";
import { Link as RouterLink } from "react-router-dom";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { useFormatter } from "@/i18n";
import { exactPercent } from "@/lib/number-format";
import type { CtemCaseState } from "@/hooks/api/useCtemCasesApi";
import { caseDetailPath } from "./cases-kanban";
import { CASE_STATE_LABEL, CaseStateChip } from "./cases-shared";
import { severityLabelKey } from "./ctem-viz";
import { FindingStateChip } from "./finding-state-chip";
import { advisoryHref, type FindingDetailFields, identityKeys, safeHref, scoreText, softwareName } from "./finding-detail";
import { findingCaption, findingValue } from "./finding-value";
import { INVENTORY_PATH, sourceLabel } from "./inventory";
import { SourceLogo } from "./inventory-icons";
import { findingKindOneLabel } from "./loop/signals-sources-model";

interface FindingDetailDialogProps {
  /** The finding shown; null closes the dialog. */
  finding: FindingDetailFields | null;
  onClose: () => void;
  /** The name of a trigger path id, as the page names its paths; without it the fact is left out. */
  pathLabel?: (pathId: string) => string;
}

/** One fact: its label, then its value. */
function Fact({ label, testId, children }: { label: string; testId: string; children: React.ReactNode }) {
  return (
    <div className="flex min-w-0 flex-col gap-0.5" data-testid={testId}>
      <dt className="content-compact text-default-secondary">{label}</dt>
      <dd className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 break-words">{children}</dd>
    </div>
  );
}

/** A group of facts under a heading; nothing at all when none of its facts has a value. */
function Group({ title, testId, children }: { title: string; testId: string; children: React.ReactNode[] }) {
  const facts = children.filter(Boolean);
  if (facts.length === 0) return null;
  return (
    <section className="flex flex-col gap-2" aria-label={title} data-testid={testId}>
      <h4 className="content-compact font-medium">{title}</h4>
      <dl className={facts.length > 1 ? "grid grid-cols-1 gap-x-6 gap-y-3 sm:grid-cols-2" : "grid grid-cols-1 gap-y-3"}>{facts}</dl>
    </section>
  );
}

const linkClass = "font-medium text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus rounded-sm";

export function FindingDetailDialog({ finding, onClose, pathLabel }: FindingDetailDialogProps) {
  const { t_i18n, intl } = useFormatter();
  // Mounted only while a finding is open: the content always holds its title (an accessible name).
  if (!finding) return null;
  const f = finding;
  const when = (at: string | null | undefined) => (at ? intl.formatDate(at, { dateStyle: "medium", timeStyle: "short" }) : "");
  const software = softwareName(f);
  const advisory = advisoryHref(f.finding_key);
  const sourceLink = safeHref(f.source_link);
  const keys = identityKeys(f);
  const cvss = scoreText(f.cvss);
  // EPSS is a 0-1 probability: the exact rate to one decimal, never a compact figure.
  const epss = typeof f.epss === "number" && Number.isFinite(f.epss) ? exactPercent(intl.locale, f.epss) : "";
  const caption = findingCaption(f);
  const assetName = (f.asset_name ?? "").trim() || (f.asset_key ?? "").trim();
  const assetHref = f.asset_id ? `${INVENTORY_PATH}/assets/${f.asset_id}` : null;
  const yesNo = (value: boolean) => t_i18n(value ? "Yes" : "No");

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent size="md" data-testid="ctem-finding-detail-dialog">
        <DialogHeader>
          <DialogTitle className="min-w-0 break-words">{findingValue(f)}</DialogTitle>
          <DialogDescription>{caption || t_i18n(findingKindOneLabel(f.kind))}</DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-5 content-base">
          <div className="flex flex-wrap items-center gap-2" data-testid="ctem-finding-detail-chips">
            <FindingStateChip finding={f} />
          </div>

          <Group title={t_i18n("Affected software")} testId="ctem-finding-detail-software">
            {[
              software && (
                <Fact key="software" label={t_i18n("Product")} testId="ctem-finding-detail-product">
                  <span>{software}</span>
                </Fact>
              ),
              f.software_ecosystem && (
                <Fact key="ecosystem" label={t_i18n("Ecosystem")} testId="ctem-finding-detail-ecosystem">
                  <span>{f.software_ecosystem}</span>
                </Fact>
              ),
              f.software_purl && (
                <Fact key="purl" label={t_i18n("Package URL")} testId="ctem-finding-detail-purl">
                  <span className="font-mono break-all">{f.software_purl}</span>
                </Fact>
              ),
              f.installed_version && (
                <Fact key="installed" label={t_i18n("Installed version")} testId="ctem-finding-detail-installed">
                  <span className="font-mono">{f.installed_version}</span>
                </Fact>
              ),
              f.fixed_version && (
                <Fact key="fixed" label={t_i18n("Fixed version")} testId="ctem-finding-detail-fixed-version">
                  <span className="font-mono">{f.fixed_version}</span>
                </Fact>
              ),
            ]}
          </Group>

          <Group title={t_i18n("Risk")} testId="ctem-finding-detail-risk">
            {[
              advisory && (
                <Fact key="advisory" label={t_i18n("Security advisory")} testId="ctem-finding-detail-advisory">
                  <a href={advisory} target="_blank" rel="noreferrer noopener" className={`${linkClass} font-mono`}>
                    {f.finding_key.toUpperCase()}
                  </a>
                </Fact>
              ),
              // The description names the kind when the finding has no caption: never twice (UX r1 B3 on #5299).
              caption && (
                <Fact key="kind" label={t_i18n("Kind")} testId="ctem-finding-detail-kind">
                  <span>{t_i18n(findingKindOneLabel(f.kind))}</span>
                </Fact>
              ),
              f.severity && (
                <Fact key="severity" label={t_i18n("Severity")} testId="ctem-finding-detail-severity">
                  <span>{t_i18n(severityLabelKey(f.severity))}</span>
                </Fact>
              ),
              cvss && (
                <Fact key="cvss" label={t_i18n("CVSS")} testId="ctem-finding-detail-cvss">
                  <span>{cvss}</span>
                </Fact>
              ),
              epss && (
                <Fact key="epss" label={t_i18n("EPSS")} testId="ctem-finding-detail-epss">
                  <span>{epss}</span>
                </Fact>
              ),
              typeof f.kev === "boolean" && (
                <Fact key="kev" label={t_i18n("KEV")} testId="ctem-finding-detail-kev">
                  <span>{yesNo(f.kev)}</span>
                </Fact>
              ),
              typeof f.fix_available === "boolean" && (
                <Fact key="fix" label={t_i18n("Fix available")} testId="ctem-finding-detail-fix">
                  <span>{yesNo(f.fix_available)}</span>
                </Fact>
              ),
              (f.cwes ?? []).length > 0 && (
                <Fact key="cwes" label={t_i18n("Weaknesses (CWE)")} testId="ctem-finding-detail-cwes">
                  <span>{(f.cwes ?? []).join(", ")}</span>
                </Fact>
              ),
            ]}
          </Group>

          {/* Group headings never repeat a fact's label (UX r1 B3 on #5299). */}
          <Group title={t_i18n("Detection")} testId="ctem-finding-detail-source">
            {[
              <Fact key="source" label={t_i18n("Source")} testId="ctem-finding-detail-provider">
                <span className="inline-flex items-center gap-1.5">
                  <SourceLogo source={f.source_provider} />
                  {sourceLink ? (
                    <a href={sourceLink} target="_blank" rel="noreferrer noopener" className={linkClass}>
                      {sourceLabel(t_i18n, f.source_provider)}
                    </a>
                  ) : (
                    sourceLabel(t_i18n, f.source_provider)
                  )}
                </span>
              </Fact>,
              f.trigger_path && pathLabel && (
                <Fact key="path" label={t_i18n("Trigger path")} testId="ctem-finding-detail-path">
                  <span>{pathLabel(f.trigger_path)}</span>
                </Fact>
              ),
              f.first_seen_at && (
                <Fact key="first" label={t_i18n("First seen")} testId="ctem-finding-detail-first-seen">
                  <span>{when(f.first_seen_at)}</span>
                </Fact>
              ),
              f.last_seen_at && (
                <Fact key="last" label={t_i18n("Last seen")} testId="ctem-finding-detail-last-seen">
                  <span>{when(f.last_seen_at)}</span>
                </Fact>
              ),
              f.fixed_at && (
                <Fact key="fixed-at" label={t_i18n("Fixed on")} testId="ctem-finding-detail-fixed-at">
                  <span>{when(f.fixed_at)}</span>
                </Fact>
              ),
            ]}
          </Group>

          <Group title={t_i18n("Location")} testId="ctem-finding-detail-asset">
            {[
              assetName && (
                <Fact key="asset" label={t_i18n("Asset")} testId="ctem-finding-detail-asset-name">
                  {assetHref ? (
                    <RouterLink to={assetHref} className={linkClass} onClick={onClose}>
                      {assetName}
                    </RouterLink>
                  ) : (
                    <span>{assetName}</span>
                  )}
                </Fact>
              ),
              keys.length > 0 && (
                <Fact key="keys" label={t_i18n("Identity keys")} testId="ctem-finding-detail-identity">
                  <span className="break-all">{keys.join(", ")}</span>
                </Fact>
              ),
              f.case && (
                <Fact key="case" label={t_i18n("Case")} testId="ctem-finding-detail-case">
                  <RouterLink to={caseDetailPath(f.case.id)} className={linkClass} onClick={onClose}>
                    {f.case.title}
                  </RouterLink>
                  {f.case.state in CASE_STATE_LABEL && <CaseStateChip state={f.case.state as CtemCaseState} />}
                </Fact>
              ),
            ]}
          </Group>
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
