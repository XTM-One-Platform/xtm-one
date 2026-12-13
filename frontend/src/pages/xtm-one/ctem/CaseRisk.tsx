// SPDX-License-Identifier: Apache-2.0

/**
 * "Risk" on a case page (#3068, one card with the treatment plan since #5346): what risk quantification priced for
 * the case before the fix, the treatment plan's simulated after, the figure
 * re-priced once the re-test passed, and the loss avoided, in the one currency
 * OpenCRQ priced them in (never relabelled). A viewer who does not read
 * OpenCRQ sees that figures exist, not which. Left out of the page while
 * nothing is priced, unless OpenCRQ is not connected.
 */
import { Icon } from "@filigran/design-system";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CompactFigure } from "@/components/ui/compact-figure";
import type { CtemCaseRisk, CtemCaseTreatmentPlan } from "@/hooks/api/useCtemCasesApi";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { safeExternalUrl } from "@/lib/utils";
import { CASE_SECTION_ICON, CaseCardTitleText } from "./case-icons";
import { CaseSectionReason, useHideEmptySection } from "./CaseSectionReason";
import { CaseTreatmentPlan } from "./CaseTreatmentPlan";

function Figure({ label, value, exact, hint, testId }: { label: string; value: string; exact: string; hint: string | null; testId: string }) {
  return (
    <div className="flex min-w-0 flex-col gap-1" data-testid={testId}>
      <span className="content-compact text-default-secondary">{label}</span>
      <CompactFigure exact={exact} className="text-lg font-semibold">
        {value}
      </CompactFigure>
      {hint && <span className="content-compact text-default-secondary">{hint}</span>}
    </div>
  );
}

export function CaseRisk({ risk, plan }: { risk: CtemCaseRisk | null | undefined; plan?: CtemCaseTreatmentPlan | null }) {
  const { t_i18n, intl } = useFormatter();
  const currency = risk && !risk.restricted ? risk.currency : undefined;
  const fmt = useNumberFormat(currency || "USD");
  if (useHideEmptySection(!risk && !plan, "opencrq")) return null;

  const priced = risk && !risk.restricted ? risk : null;
  const repriced = priced?.expected_loss_after != null;
  const after = repriced ? priced?.expected_loss_after : priced?.expected_loss_planned;
  const href = priced ? safeExternalUrl(priced.scenario_url ?? undefined) : undefined;

  return (
    <Card data-testid="ctem-case-risk">
      <CardHeader>
        <CardTitle>
          <CaseCardTitleText icon={CASE_SECTION_ICON.risk}>{t_i18n("Risk")}</CaseCardTitleText>
        </CardTitle>
      </CardHeader>
      <CardContent className="content-base flex flex-col gap-3">
        <CaseTreatmentPlan plan={plan} />
        {!risk && plan ? null : !risk ? (
          <CaseSectionReason
            own={t_i18n("The expected loss risk quantification prices for the case before the fix, after its treatment plan and once the re-test passed.")}
            source="opencrq"
            icon={CASE_SECTION_ICON.risk}
            testId="ctem-case-risk-empty"
          />
        ) : !priced ? (
          <span className="text-default-secondary" data-testid="ctem-case-risk-restricted">
            {t_i18n("Expected loss figures exist in OpenCRQ: restricted to OpenCRQ readers")}
          </span>
        ) : (
          <>
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
              <Figure
                label={t_i18n("Before the fix")}
                value={fmt.money(priced.expected_loss_before)}
                exact={fmt.exactMoney(priced.expected_loss_before)}
                hint={priced.expected_loss_before == null ? t_i18n("Not priced yet") : null}
                testId="ctem-case-risk-before"
              />
              <Figure
                label={repriced ? t_i18n("After the re-test") : t_i18n("After the plan (simulated)")}
                value={fmt.money(after)}
                exact={fmt.exactMoney(after)}
                hint={
                  repriced && priced.repriced_at
                    ? t_i18n("Re-priced on {date}", { date: intl.formatDate(priced.repriced_at, { dateStyle: "medium" }) })
                    : after == null
                      ? t_i18n("Known once a treatment plan is simulated")
                      : null
                }
                testId="ctem-case-risk-after"
              />
              <Figure
                label={t_i18n("Loss avoided")}
                value={fmt.money(priced.loss_avoided)}
                exact={fmt.exactMoney(priced.loss_avoided)}
                hint={priced.loss_avoided == null ? t_i18n("Known once the re-test passes and the scenarios are re-priced") : null}
                testId="ctem-case-risk-avoided"
              />
            </div>
            <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-1">
              <span className="text-default-secondary" data-testid="ctem-case-risk-currency">{t_i18n("In {currency}, as OpenCRQ priced them", { currency: priced.currency ?? "" })}</span>
              {href && (
                <a
                  href={href}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 font-medium hover:underline"
                  data-testid="ctem-case-risk-scenario-link"
                >
                  {t_i18n("Open the scenario in OpenCRQ")}
                  <Icon name="external-link" size={16} className="shrink-0" />
                </a>
              )}
            </div>
          </>
        )}
      </CardContent>
    </Card>
  );
}
