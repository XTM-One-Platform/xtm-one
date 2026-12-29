// SPDX-License-Identifier: Apache-2.0

/**
 * The options of a remediation decision as cards (#4126), drawn only while the
 * decision is not decided and the viewer has no decision card to answer it on:
 * the option's label as the title (never its key), then its facts as labelled
 * fields, the flags as chips, the same structure for every option. Read from the
 * figure-free option lines of the case note (`parseRemediationOption`), so every
 * viewer reads the same options whatever their OpenCRQ access. A decided gate
 * never draws them: its record is one line naming the option picked.
 */
import { ToneBadge } from "@/components/ui/tone-badge";
import { useFormatter } from "@/i18n";
import { formatEndDay } from "@/lib/accepted-risk-end-day";
import { acceptanceEndOfDay } from "./case-acceptance";
import { OPTION_FACT_LABEL, OPTION_FLAG_LABEL, type RemediationOptionLine } from "./case-gates";
import { CaseIcon } from "./case-icons";

export function RemediationOptionCards({
  options,
  testId = "ctem-case-remediation-options",
}: {
  options: readonly RemediationOptionLine[];
  testId?: string;
}) {
  const { t_i18n, intl } = useFormatter();
  // The end date of an accept option (#7270), the day the decision card opens on; its note writes a day or "no end date".
  const endDay = (value: string) => (/^\d{4}-\d{2}-\d{2}$/.test(value) ? formatEndDay(intl, acceptanceEndOfDay(value)) : t_i18n("No end date"));
  if (options.length === 0) return null;
  return (
    <ul className="grid grid-cols-1 gap-2" aria-label={t_i18n("Remediation options")} data-testid={testId}>
      {options.map((option, index) => {
        const values = option.facts.filter((fact) => fact.value !== null);
        const flags = option.facts.filter((fact) => fact.value === null);
        return (
          <li
            key={`${option.key}-${index}`}
            className="flex min-w-0 flex-col gap-2 rounded-sm border border-elevation-subtle bg-elevation-default px-3 py-2"
            data-testid={`${testId}-card`}
            data-option={option.key || undefined}
          >
            <span className="min-w-0 break-words font-medium text-default-primary" data-testid={`${testId}-label`}>
              {option.label}
            </span>
            {values.length > 0 && (
              <dl className="grid grid-cols-1 gap-x-6 gap-y-1 sm:grid-cols-2">
                {values.map((fact, factIndex) => (
                  <div key={`${fact.kind}-${factIndex}`} className="flex min-w-0 flex-col" data-testid={`${testId}-fact`} data-fact={fact.kind}>
                    <dt className="content-compact text-default-secondary">{t_i18n(OPTION_FACT_LABEL[fact.kind as keyof typeof OPTION_FACT_LABEL])}</dt>
                    <dd className="min-w-0 break-words">{fact.kind === "accepted_until" ? endDay(fact.value ?? "") : fact.value}</dd>
                  </div>
                ))}
              </dl>
            )}
            {flags.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {flags.map((fact) => (
                  <ToneBadge key={fact.kind} tone="orange" icon={<CaseIcon name="triangle-alert" />} data-testid={`${testId}-flag`} data-fact={fact.kind}>
                    {t_i18n(OPTION_FLAG_LABEL[fact.kind as keyof typeof OPTION_FLAG_LABEL])}
                  </ToneBadge>
                ))}
              </div>
            )}
          </li>
        );
      })}
    </ul>
  );
}
