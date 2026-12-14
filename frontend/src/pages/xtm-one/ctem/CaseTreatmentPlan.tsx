// SPDX-License-Identifier: Apache-2.0

/**
 * The treatment plan line of the case's Risk card (CTEM-18-UI, #1068; one card since #5346): the OpenCRQ plan
 * the remediation decision created for the case, its name and a link to OpenCRQ. A viewer who does not read
 * OpenCRQ sees that a plan exists, not which. Nothing while no plan is attached: the Risk card says what fills it.
 */
import { Icon } from "@filigran/design-system";
import { TruncatedText } from "@/components/ui/truncated-text";
import type { CtemCaseTreatmentPlan } from "@/hooks/api/useCtemCasesApi";
import { useFormatter } from "@/i18n";
import { safeExternalUrl } from "@/lib/utils";

export function CaseTreatmentPlan({ plan }: { plan: CtemCaseTreatmentPlan | null | undefined }) {
  const { t_i18n, intl } = useFormatter();
  if (!plan) return null;
  const href = !plan.restricted ? safeExternalUrl(plan.url ?? undefined) : undefined;
  const name = !plan.restricted ? plan.name || t_i18n("Unnamed plan") : null;

  return (
    <div className="flex min-w-0 flex-wrap items-baseline gap-x-2" data-testid="ctem-case-treatment-plan">
      <span className="text-default-secondary">{t_i18n("Treatment plan")}</span>
      {plan.restricted ? (
        <span className="text-default-secondary">{t_i18n("A plan exists in OpenCRQ: restricted to OpenCRQ readers")}</span>
      ) : href ? (
        <a
          href={href}
          target="_blank"
          rel="noopener noreferrer"
          className="inline-flex min-w-0 items-center gap-1 font-medium hover:underline"
          data-testid="ctem-case-treatment-plan-link"
        >
          <TruncatedText text={name ?? ""} />
          <Icon name="external-link" size={16} className="shrink-0" />
          <span className="sr-only">{t_i18n("Open in OpenCRQ")}</span>
        </a>
      ) : (
        <TruncatedText text={name ?? ""} className="font-medium" />
      )}
      {plan.at && (
        <span className="text-default-secondary">
          {t_i18n("Attached on {date}", { date: intl.formatDate(plan.at, { dateStyle: "medium" }) })}
        </span>
      )}
    </div>
  );
}
