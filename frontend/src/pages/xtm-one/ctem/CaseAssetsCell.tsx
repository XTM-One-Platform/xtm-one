// SPDX-License-Identifier: Apache-2.0

/** The Assets cell of the cases list (#7240): "2 of 29", its tooltip saying what the two exact numbers count. */
import { TIP_WRAP_FOCUS_RING, Tip } from "@/components/ui/tooltip";
import { useTriggerTabIndex } from "@/components/ui/row-target-context";
import type { CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { exactCount, formatCount } from "@/lib/number-format";
import { cn } from "@/lib/utils";
import { openCaseAssets } from "./case-open-assets";

export function CaseAssetsCell({ kase }: { kase: CtemCaseSummary }) {
  const { t_i18n, intl } = useFormatter();
  const tabIndex = useTriggerTabIndex();
  const open = openCaseAssets(kase);
  const total = formatCount(intl.locale, kase.asset_count);
  if (open === null || open === kase.asset_count) return <>{total}</>;
  const shown = formatCount(intl.locale, open);
  return (
    <Tip
      content={t_i18n("{count, plural, one {{shown} device still open on this case, of {total}} other {{shown} devices still open on this case, of {total}}}", {
        count: open,
        shown: exactCount(intl.locale, open),
        total: exactCount(intl.locale, kase.asset_count),
      })}
    >
      <span tabIndex={tabIndex} className={cn("whitespace-nowrap", TIP_WRAP_FOCUS_RING)} data-testid="ctem-case-open-assets">
        {t_i18n("{shown} of {total}", { shown, total })}
      </span>
    </Tip>
  );
}
