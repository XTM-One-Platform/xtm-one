// SPDX-License-Identifier: Apache-2.0

/**
 * How old the device list of a case page is (#6303). The page shows the last list read, dated, while a newer one is
 * read behind, so what is on screen is never taken for the present: this line says when the list was read, that it is
 * being updated, or that the last update failed. On a first open the list may still be read: the card says so in place
 * of the table, and the page fills it by itself.
 */
import { Spinner } from "@filigran/design-system";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DateTimeCell } from "@/components/ui/date-time-cell";
import { Skeleton } from "@/components/ui/skeleton";
import type { CtemCaseDeviceList } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";

/** When the list was read, and whether a newer one is on its way. Nothing on an API that does not date it. */
export function CaseDeviceListStatus({ list }: { list?: CtemCaseDeviceList }) {
  const { t_i18n } = useFormatter();
  if (!list?.as_of) return null;
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 content-compact text-default-secondary" data-testid="ctem-case-device-list-status">
      <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
        <span>{t_i18n("Updated")}</span>
        <DateTimeCell value={list.as_of} testId="ctem-case-device-list-as-of" />
      </span>
      {/* Always mounted, so a screen reader hears its text arrive; empty, it gives back the gap and the date ends at the card's edge. */}
      <span role="status" className="inline-flex items-center empty:-ml-3">
        {list.state === "updating" && (
          <span className="inline-flex items-center gap-1.5 whitespace-nowrap" data-testid="ctem-case-device-list-updating">
            <Spinner size="sm" tone="inherit" className="text-accent" />
            {t_i18n("Refreshing...")}
          </span>
        )}
        {list.state === "failed" && (
          <span className="whitespace-nowrap text-feedback-warning-primary" data-testid="ctem-case-device-list-failed">
            {t_i18n("The last update failed, trying again")}
          </span>
        )}
      </span>
    </div>
  );
}

/** The Assets card of a case whose device list is not read yet, or whose first read failed. */
export function CaseAssetsPendingCard({ list }: { list: CtemCaseDeviceList }) {
  const { t_i18n } = useFormatter();
  const failed = list.state === "failed";
  return (
    <Card data-testid="ctem-case-assets-pending">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.affected_assets}>{t_i18n("Assets (case asset table)")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="flex flex-col gap-3 content-base">
        <p role="status" className={failed ? "text-feedback-warning-primary" : "text-default-secondary"}>
          {failed ? t_i18n("The devices of this case could not be read, trying again") : t_i18n("Reading the devices of this case")}
        </p>
        {!failed && [0, 1, 2].map((row) => <Skeleton key={row} className="h-10 w-full" />)}
      </CardContent>
    </Card>
  );
}
