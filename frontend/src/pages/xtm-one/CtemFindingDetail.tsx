// SPDX-License-Identifier: Apache-2.0

/**
 * One exposure finding, its own page `/ctem/findings/:id` (#5596): a link anyone can share, opened from every findings
 * table (the asset page, the asset group page, a signal source page) and from a case's Findings section. The header
 * says what the finding is and its state; the facts follow in reading order (`FindingFacts`): the software, the risk,
 * the detection, the asset it sits on and every case its signals joined, each a link.
 */
import { useNavigate, useParams } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Card } from "@/components/ui/card";
import { EntityPageHeader, EntityPageHeaderSkeleton } from "@/components/ui/entity-page-header";
import { ModulePivotLink } from "@/components/ui/module-pivot-link";
import { NotFoundState } from "@/components/ui/not-found-state";
import { ListSkeleton } from "@/components/ui/skeleton";
import { useExposureFinding } from "@/hooks/api/useCtemSignalsApi";
import { useFormatter } from "@/i18n";
import { FindingFacts } from "./ctem/FindingFacts";
import { FindingStateChip } from "./ctem/finding-state-chip";
import { findingCaption, findingValue } from "./ctem/finding-value";
import { findingKindOneLabel } from "./ctem/loop/signals-sources-model";

/** Where the back link returns when the page was opened from a shared link: the Findings of CTEM. */
const FINDINGS_HOME = "/ctem/signals/configuration/paths";

/* The library glyph handed to NotFoundState (no direct lucide-react import, src/no-direct-lucide-import.test.ts). */
const FindingGlyph = ({ className }: { className?: string }) => <Icon name="bug" size={16} className={className} />;

export default function CtemFindingDetail() {
  const { id } = useParams<{ id: string }>();
  const { t_i18n } = useFormatter();
  const navigate = useNavigate();
  const { data, isError } = useExposureFinding(id);

  if (isError && !data) {
    return (
      <NotFoundState
        icon={FindingGlyph}
        title="Finding not found"
        description="This finding is gone: its source no longer reports it, or it was never read here."
        actionLabel="Back"
        onAction={() => navigate(FINDINGS_HOME)}
        backTo={FINDINGS_HOME}
        backLabel="Back"
      />
    );
  }

  const backTo = window.history.length > 1 ? -1 : FINDINGS_HOME;

  // UX round 1 on #5602, B4: while the finding loads, the header's own boxes and a card skeleton, as every sibling page.
  if (!data) {
    return (
      <div className="space-y-4" aria-busy="true" data-testid="ctem-finding-page-loading">
        <EntityPageHeaderSkeleton backTo={backTo} backLabel="Back" descriptionLines={1} />
        <ListSkeleton label={t_i18n("Loading…")} variant="card" rows={3} />
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <EntityPageHeader
        backTo={backTo}
        backLabel="Back"
        icon={<Icon name="bug" size={20} className="text-default-secondary" aria-hidden />}
        title={findingValue(data)}
        description={findingCaption(data) || t_i18n(findingKindOneLabel(data.kind))}
        badges={<FindingStateChip finding={data} />}
        actions={
          data.opencrq?.url || data.openaev?.url ? (
            /* The same finding in the other products: the icon-only "Open in <Module>" pivot every counterpart of
               XTM One uses (a case row, a signal, a CVE), one per product that holds it, centred on the 32 px title line. */
            <span className="flex min-h-8 items-center gap-1" data-testid="ctem-finding-header-actions-line">
              <ModulePivotLink module="opencrq" baseUrl={null} id={null} href={data.opencrq?.url} iconOnly testId="ctem-finding-open-in-opencrq" />
              <ModulePivotLink module="openaev" baseUrl={null} id={null} href={data.openaev?.url} iconOnly testId="ctem-finding-open-in-openaev" />
            </span>
          ) : undefined
        }
      />
      <Card className="space-y-5 p-4 content-base" data-testid="ctem-finding-page">
        <FindingFacts finding={data} wide />
      </Card>
    </div>
  );
}
