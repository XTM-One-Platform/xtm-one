// SPDX-License-Identifier: Apache-2.0

/**
 * The facts of one exposure finding (#5293, #5596), shared by its page and its dialog: the software, the risk, the
 * detection, the location and every case it joined, in reading order. A field the row does not carry is left out; the
 * asset and the cases are links, never ids.
 */
import type * as React from "react";
import { Link as RouterLink } from "react-router-dom";
import { OpenInLink } from "@/components/ui/module-pivot-link";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useFormatter } from "@/i18n";
import { exactPercent } from "@/lib/number-format";
import type { CtemCaseState } from "@/hooks/api/useCtemCasesApi";
import { caseDetailPath } from "./cases-kanban";
import { CASE_STATE_LABEL, CaseStateChip } from "./cases-shared";
import { severityLabelKey } from "./ctem-viz";
import { advisoryHref, type FindingDetailFields, identityKeys, scoreText, softwareName } from "./finding-detail";
import { findingCaption } from "./finding-value";
import { INVENTORY_PATH, sourceLabel } from "./inventory";
import { SourceLogo } from "./inventory-icons";
import { findingKindOneLabel } from "./loop/signals-sources-model";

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
function Group({ title, testId, wide, children }: { title: string; testId: string; wide?: boolean; children: React.ReactNode[] }) {
  const facts = children.filter(Boolean);
  if (facts.length === 0) return null;
  const grid = facts.length > 1 ? `grid grid-cols-1 gap-x-6 gap-y-3 sm:grid-cols-2${wide ? " xl:grid-cols-4" : ""}` : "grid grid-cols-1 gap-y-3";
  return (
    <section className="flex flex-col gap-2" aria-label={title} data-testid={testId}>
      <h4 className="content-compact font-medium">{title}</h4>
      <dl className={grid}>{facts}</dl>
    </section>
  );
}

const findingLinkClass =
  "font-medium text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus rounded-sm";

/** The asset a finding sits on as people read it: the inventory asset's name, else the source's own key. */
export function findingAssetName(f: Pick<FindingDetailFields, "asset_name" | "asset_key">): string {
  return (f.asset_name ?? "").trim() || (f.asset_key ?? "").trim();
}

/** Every case a finding joined: `cases` when the read carries it, else the one `case` of a table row. */
function findingCases(f: Pick<FindingDetailFields, "case" | "cases">): { id: string; title: string; state: string }[] {
  if (f.cases && f.cases.length > 0) return f.cases;
  return f.case ? [f.case] : [];
}

export function FindingFacts({
  finding: f,
  pathLabel,
  onNavigate,
  wide,
}: {
  finding: FindingDetailFields;
  /** The name of a trigger path id, as the page names its paths; without it the fact is left out. */
  pathLabel?: (pathId: string) => string;
  /** Called when a link inside leaves the view (the dialog closes on it). */
  onNavigate?: () => void;
  /** The page: four facts a row on a wide screen. */
  wide?: boolean;
}) {
  const { t_i18n, intl } = useFormatter();
  const when = (at: string | null | undefined) => (at ? intl.formatDate(at, { dateStyle: "medium", timeStyle: "short" }) : "");
  const software = softwareName(f);
  const advisory = advisoryHref(f.finding_key);
  const source = sourceLabel(t_i18n, f.source_provider);
  const keys = identityKeys(f);
  const cvss = scoreText(f.cvss);
  // EPSS is a 0-1 probability: the exact rate to one decimal, never a compact figure.
  const epss = typeof f.epss === "number" && Number.isFinite(f.epss) ? exactPercent(intl.locale, f.epss) : "";
  const caption = findingCaption(f);
  const assetName = findingAssetName(f);
  const assetHref = f.asset_id ? `${INVENTORY_PATH}/assets/${f.asset_id}` : null;
  const cases = findingCases(f);
  const yesNo = (value: boolean) => t_i18n(value ? "Yes" : "No");

  return (
    <>
      <Group title={t_i18n("Affected software")} testId="ctem-finding-detail-software" wide={wide}>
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

      <Group title={t_i18n("Risk")} testId="ctem-finding-detail-risk" wide={wide}>
        {[
          advisory && (
            <Fact key="advisory" label={t_i18n("Security advisory")} testId="ctem-finding-detail-advisory">
              <a href={advisory} target="_blank" rel="noreferrer noopener" className={`${findingLinkClass} font-mono`}>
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
      <Group title={t_i18n("Detection")} testId="ctem-finding-detail-source" wide={wide}>
        {[
          <Fact key="source" label={t_i18n("Source")} testId="ctem-finding-detail-provider">
            <span className="inline-flex items-center gap-1.5">
              <SourceLogo source={f.source_provider} />
              {source}
              {/* #7485: the finding where it comes from, or the page of its device when its source gives no other. */}
              <OpenInLink
                href={f.source_page?.url}
                label={f.source_page?.opens === "device" ? t_i18n("Open the device in {source}", { source }) : t_i18n("Open in {source}", { source })}
                iconOnly
                // The 24 px target keeps the line of its neighbours.
                className="-my-1"
                testId="ctem-finding-open-at-source"
              />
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
          f.ended_at && (f.state === "ignored" || f.state === "deleted") && (
            <Fact key="ended-at" label={f.state === "ignored" ? t_i18n("Ignored on") : t_i18n("Deleted on")} testId="ctem-finding-detail-ended-at">
              <span>{when(f.ended_at)}</span>
            </Fact>
          ),
        ]}
      </Group>

      <Group title={t_i18n("Location")} testId="ctem-finding-detail-asset" wide={wide}>
        {[
          assetName && (
            <Fact key="asset" label={t_i18n("Asset")} testId="ctem-finding-detail-asset-name">
              {assetHref ? (
                <RouterLink to={assetHref} className={findingLinkClass} onClick={onNavigate}>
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
          // #5596: every case the finding's signals joined, each a link with its own state.
          cases.length > 0 && (
            <Fact key="case" label={t_i18n(cases.length > 1 ? "Cases" : "Case")} testId="ctem-finding-detail-case">
              <ul className="flex min-w-0 flex-col gap-1">
                {cases.map((c) => (
                  // UX round 1 on #5602, B2: the state chip first, then the title cut on one line, so every row keeps
                  // one layout whatever the title's length.
                  <li key={c.id} className="flex min-w-0 flex-nowrap items-center gap-2" data-testid="ctem-finding-detail-case-link">
                    {c.state in CASE_STATE_LABEL && <CaseStateChip state={c.state as CtemCaseState} />}
                    <RouterLink to={caseDetailPath(c.id)} className={`${findingLinkClass} min-w-0`} onClick={onNavigate}>
                      <TruncatedText text={c.title} className="block" />
                    </RouterLink>
                  </li>
                ))}
              </ul>
            </Fact>
          ),
        ]}
      </Group>
    </>
  );
}
