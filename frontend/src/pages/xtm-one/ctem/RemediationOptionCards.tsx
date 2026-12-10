// SPDX-License-Identifier: Apache-2.0

/**
 * The options of a remediation decision as cards (#4126): the option's label as
 * the title (never its key), then its facts as labelled fields, the flags as
 * chips, the same structure for every option. Read from the figure-free option
 * lines of the case note (`parseRemediationOption`), so every viewer reads the
 * same options whatever their OpenCRQ access. Once the decision is answered the
 * chosen option is marked and the others are dimmed; a free-text answer dims
 * them all, since none of them was picked.
 */
import { ToneBadge } from "@/components/ui/tone-badge";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { OPTION_FACT_LABEL, OPTION_FLAG_LABEL, type RemediationOptionLine } from "./case-gates";
import { CaseIcon } from "./case-icons";

export function RemediationOptionCards({
  options,
  chosenKey = null,
  chosenLabel = null,
  decided = false,
  testId = "ctem-case-remediation-options",
}: {
  options: readonly RemediationOptionLine[];
  /** The option the decision chose, when it chose one of them. */
  chosenKey?: string | null;
  /** The chosen option's label: an option written without its key (the markdown note, #4361) is matched by it. */
  chosenLabel?: string | null;
  /** The decision is answered or passed: options other than `chosenKey` are dimmed. */
  decided?: boolean;
  testId?: string;
}) {
  const { t_i18n } = useFormatter();
  if (options.length === 0) return null;
  const chosen = (option: RemediationOptionLine) =>
    option.key
      ? !!chosenKey && option.key.toLowerCase() === chosenKey.toLowerCase()
      : !!chosenLabel && option.label.toLowerCase() === chosenLabel.toLowerCase();
  return (
    <ul className="grid grid-cols-1 gap-2" aria-label={t_i18n("Remediation options")} data-testid={testId}>
      {options.map((option, index) => {
        const picked = chosen(option);
        const values = option.facts.filter((fact) => fact.value !== null);
        const flags = option.facts.filter((fact) => fact.value === null);
        return (
          <li
            key={`${option.key}-${index}`}
            className={cn(
              "flex min-w-0 flex-col gap-2 rounded-sm border px-3 py-2",
              picked ? "border-accent bg-accent/10" : "border-elevation-subtle bg-elevation-default",
              decided && !picked && "opacity-60",
            )}
            data-testid={`${testId}-card`}
            data-option={option.key || undefined}
            data-chosen={picked ? "true" : undefined}
            data-dimmed={decided && !picked ? "true" : undefined}
            aria-current={picked ? "true" : undefined}
          >
            <div className="flex min-w-0 items-start gap-2">
              <span className="min-w-0 flex-1 break-words font-medium text-default-primary" data-testid={`${testId}-label`}>
                {option.label}
              </span>
              {picked && (
                <ToneBadge tone="green" icon={<CaseIcon name="circle-check" />} className="shrink-0" data-testid={`${testId}-chosen`}>
                  {t_i18n("Chosen")}
                </ToneBadge>
              )}
            </div>
            {values.length > 0 && (
              <dl className="grid grid-cols-1 gap-x-6 gap-y-1 sm:grid-cols-2">
                {values.map((fact, factIndex) => (
                  <div key={`${fact.kind}-${factIndex}`} className="flex min-w-0 flex-col" data-testid={`${testId}-fact`} data-fact={fact.kind}>
                    <dt className="content-compact text-default-secondary">{t_i18n(OPTION_FACT_LABEL[fact.kind as keyof typeof OPTION_FACT_LABEL])}</dt>
                    <dd className="min-w-0 break-words">{fact.value}</dd>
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
