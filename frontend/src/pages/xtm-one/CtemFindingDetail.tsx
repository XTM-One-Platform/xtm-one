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
import { EntityPageHeader } from "@/components/ui/entity-page-header";
import { NotFoundState } from "@/components/ui/not-found-state";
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

  return (
    <div className="space-y-4">
      <EntityPageHeader
        backTo={window.history.length > 1 ? -1 : FINDINGS_HOME}
        backLabel="Back"
        icon={data ? <Icon name="bug" size={20} className="text-default-secondary" aria-hidden /> : undefined}
        title={data ? findingValue(data) : ""}
        description={data ? findingCaption(data) || t_i18n(findingKindOneLabel(data.kind)) : undefined}
        badges={data ? <FindingStateChip finding={data} /> : undefined}
      />
      {data && (
        <Card className="space-y-5 p-4 content-base" data-testid="ctem-finding-page">
          <FindingFacts finding={data} wide />
        </Card>
      )}
    </div>
  );
}
