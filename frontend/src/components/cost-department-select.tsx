// SPDX-License-Identifier: Apache-2.0

/**
 * The cost department of an agent or a fleet (#6349): the department its
 * unattended usage (assignments, webhooks, channels, fleet runs) counts for in
 * LLM analytics. An agent with none follows its fleet, a fleet with none each
 * owner's department. Administrators only: the caller renders it for them.
 */
import { useId } from "react";

import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, settingsFieldHintId } from "@/components/ui/settings-form";
import { useCostDepartmentOptions } from "@/hooks/api/useInsightsApi";
import { useFormatter } from "@/i18n";

export function CostDepartmentSelect({
  scope,
  value,
  onChange,
  disabled,
}: {
  scope: "agent" | "fleet";
  value: string | null;
  onChange: (departmentId: string | null) => void;
  disabled?: boolean;
}) {
  const { t_i18n } = useFormatter();
  const id = useId();
  const { data, isError } = useCostDepartmentOptions(true);
  const options = (data ?? []).map((department) => ({ value: department.id, label: department.name }));
  // A department deleted since it was set still shows as set, never as empty.
  if (value && data && !options.some((option) => option.value === value)) {
    options.push({ value, label: t_i18n("A deleted department") });
  }
  const helper =
    scope === "agent"
      ? t_i18n("Where the agent's runs with nobody behind them count in LLM analytics. Empty: the fleet's, then the owner's department.")
      : t_i18n("Where the members' runs with nobody behind them count in LLM analytics, unless an agent sets its own. Empty: each owner's department.");
  return (
    <SettingsField
      id={id}
      label={t_i18n("Cost department")}
      info={t_i18n(
        "The department that pays for usage no person started: assignments, webhooks, channels and fleet runs. Example: Legal for the agents of a legal office. Read when the usage is stored; past usage moves only after Settings > Organization > Departments > Apply the mapping to history.",
      )}
      helper={helper}
      error={isError ? t_i18n("The departments could not be read. Try again later.") : undefined}
    >
      <SearchableSelect
        id={id}
        aria-label={t_i18n("Cost department")}
        aria-describedby={settingsFieldHintId(id)}
        aria-invalid={isError || undefined}
        options={options}
        value={value}
        onValueChange={(next) => onChange(next || null)}
        placeholder={scope === "agent" ? t_i18n("The fleet's or the owner's") : t_i18n("Each owner's")}
        emptyMessage={t_i18n("No department yet: create them in Settings > Organization > Departments.")}
        clearable
        disabled={disabled}
        className="w-full"
      />
    </SettingsField>
  );
}
