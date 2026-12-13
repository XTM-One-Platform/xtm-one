// SPDX-License-Identifier: Apache-2.0

/**
 * One finding's state at its source as a status chip (#5287): orange Open, green Fixed, each with its DS icon; the
 * tooltip says since when the source stopped reporting it. Never the case state: a case keeps its own chip.
 */
import { Icon, type IconName } from "@filigran/design-system";
import { useTriggerTabIndex } from "@/components/ui/row-target-context";
import { type HotTone, ToneBadge } from "@/components/ui/tone-badge";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { useFormatter } from "@/i18n";
import { FINDING_STATE_LABEL, type FindingState, type FindingStateFields, isFindingState } from "./finding-state-model";

const FINDING_STATE_TONE: Record<FindingState, HotTone> = { open: "orange", fixed: "green" };
const FINDING_STATE_ICON: Record<FindingState, IconName> = { open: "circle-alert", fixed: "circle-check" };

export function FindingStateChip({ finding }: { finding: FindingStateFields }) {
  const { t_i18n, intl } = useFormatter();
  const tabIndex = useTriggerTabIndex();
  if (!isFindingState(finding.state)) return <span className="whitespace-nowrap">{finding.state}</span>;
  const state = finding.state;
  const tip =
    state === "fixed"
      ? finding.fixed_at
        ? t_i18n("Fixed at the source on {date}", { date: intl.formatDate(finding.fixed_at, { dateStyle: "medium" }) })
        : t_i18n("Fixed at the source")
      : t_i18n("Still reported by its source");
  return (
    <Tip content={tip}>
      <span tabIndex={tabIndex} className={`inline-flex shrink-0 ${TIP_WRAP_FOCUS_RING}`} data-testid="ctem-finding-state" data-state={state}>
        <ToneBadge tone={FINDING_STATE_TONE[state]} icon={<Icon name={FINDING_STATE_ICON[state]} size={16} aria-hidden />}>
          {t_i18n(FINDING_STATE_LABEL[state])}
        </ToneBadge>
      </span>
    </Tip>
  );
}
