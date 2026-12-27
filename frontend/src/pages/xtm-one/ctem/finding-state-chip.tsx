// SPDX-License-Identifier: Apache-2.0

/**
 * One finding's state at its source as a status chip (#5287): orange Open, green Fixed, grey Ignored and Deleted
 * (#6858), each with its DS icon; the tooltip says since when the source stopped reporting it. Never the case state: a
 * case keeps its own chip.
 */
import { Icon, type IconName } from "@filigran/design-system";
import { useTriggerTabIndex } from "@/components/ui/row-target-context";
import { type HotTone, ToneBadge } from "@/components/ui/tone-badge";
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { useFormatter } from "@/i18n";
import { FINDING_STATE_LABEL, type FindingState, type FindingStateFields, isFindingState } from "./finding-state-model";

const FINDING_STATE_TONE: Record<FindingState, HotTone> = { open: "orange", ignored: "neutral", deleted: "neutral", fixed: "green" };
const FINDING_STATE_ICON: Record<FindingState, IconName> = { open: "circle-alert", ignored: "eye-off", deleted: "trash-2", fixed: "circle-check" };

/** What ended a finding, dated or not. @i18n-keys */
const ENDED_TIP = {
  ignored: "Ignored at the source: no fix is proven",
  deleted: "Deleted at the source: no fix is proven",
  fixed: "Fixed at the source",
} as const satisfies Record<Exclude<FindingState, "open">, string>;
/** @i18n-keys */
const ENDED_ON_TIP = {
  ignored: "Ignored at the source on {date}: no fix is proven",
  deleted: "Deleted at the source on {date}: no fix is proven",
  fixed: "Fixed at the source on {date}",
} as const satisfies Record<Exclude<FindingState, "open">, string>;

export function FindingStateChip({ finding }: { finding: FindingStateFields }) {
  const { t_i18n, intl } = useFormatter();
  const tabIndex = useTriggerTabIndex();
  if (!isFindingState(finding.state)) return <span className="whitespace-nowrap">{finding.state}</span>;
  const state = finding.state;
  const ended = finding.ended_at ?? finding.fixed_at;
  const tip =
    state === "open"
      ? t_i18n("Still reported by its source")
      : ended
        ? t_i18n(ENDED_ON_TIP[state], { date: intl.formatDate(ended, { dateStyle: "medium" }) })
        : t_i18n(ENDED_TIP[state]);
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
