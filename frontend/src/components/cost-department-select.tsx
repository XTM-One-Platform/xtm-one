// SPDX-License-Identifier: Apache-2.0

/**
 * The cost department of an agent or a fleet (#6349): the department its
 * unattended usage (assignments, webhooks, channels, fleet runs) counts for in
 * LLM analytics. An agent with none follows its fleet, a fleet with none each
 * owner's department. Applied to built-in agents nobody carries only (#6650,
 * #6669): any other agent counts for its carrier's or its owner's department,
 * and a department stored on it, kept, says so. Administrators only: the caller
 * renders it for them.
 */
import { useId } from "react";

import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, settingsFieldHintId } from "@/components/ui/settings-form";
import { useCostCarrier, useCostDepartmentOptions } from "@/hooks/api/useInsightsApi";
import type { Fleet } from "@/hooks/api/useFleetApi";
import { useFormatter } from "@/i18n";
import type { Agent } from "@/types";

export function CostDepartmentSelect({
  scope,
  entityId,
  value,
  onChange,
  disabled,
  notApplied: storedReason,
}: {
  scope: "agent" | "fleet";
  entityId: string;
  value: string | null;
  onChange: (departmentId: string | null) => void;
  disabled?: boolean;
  /** The API's `cost_department_not_applied`: why the department is not read for this agent or fleet. */
  notApplied?: Agent["cost_department_not_applied"] | Fleet["cost_department_not_applied"];
}) {
  const { t_i18n } = useFormatter();
  const id = useId();
  const { data, isError } = useCostDepartmentOptions(true);
  const { data: paid } = useCostCarrier(scope, entityId);
  // The person an administrator charges always wins over a department.
  const carried = scope === "agent" ? paid?.payer?.via === "agent" || paid?.payer?.via === "fleet" : !!paid?.carrier?.active;
  const notApplied = carried ? "carrier" : storedReason;
  const options = (data ?? []).map((department) => ({ value: department.id, label: department.name }));
  // A department deleted since it was set still shows as set, never as empty.
  if (value && data && !options.some((option) => option.value === value)) {
    options.push({ value, label: t_i18n("A deleted department") });
  }
  const applied =
    scope === "agent"
      ? t_i18n("Where the agent's runs with nobody behind them count in LLM analytics. Empty: the fleet's, then the owner's department.")
      : t_i18n("Where the built-in members' runs with nobody behind them count in LLM analytics, unless an agent sets its own. Empty: each owner's department.");
  const reason =
    notApplied === "carrier"
      ? t_i18n("Not applied: the person charged for the quota and cost carries it all, with their department.")
      : scope === "agent"
        ? t_i18n("Not applied: this agent has an owner, whose department carries its whole cost.")
        : t_i18n("Not applied: no home member is a built-in agent. Each member's cost counts for its owner's department.");
  // A stored department that does nothing is worth a second look; an empty one is not.
  const helper = notApplied ? <span className={value ? "text-feedback-warning-tertiary" : undefined}>{reason}</span> : applied;
  return (
    <SettingsField
      id={id}
      label={t_i18n("Cost department")}
      info={t_i18n(
        "The department that pays for usage no person started: assignments, webhooks, channels and fleet runs. Example: Finance pays for a nightly invoice check. It applies to built-in agents only: any other agent counts for its owner's department. Left empty, an agent follows its fleet, then its owner's department; a fleet leaves each agent to its owner's department. Read when the usage is stored; past usage moves only after Settings > Organization > Departments > Apply the mapping to history.",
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
        placeholder={scope === "fleet" ? t_i18n("Each owner's") : notApplied ? t_i18n("The owner's") : t_i18n("The fleet's or the owner's")}
        emptyMessage={t_i18n("No department yet: create them in Settings > Organization > Departments.")}
        clearable
        disabled={disabled}
        className="w-full"
      />
    </SettingsField>
  );
}
