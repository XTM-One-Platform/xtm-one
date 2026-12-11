/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

import { Input } from "@/components/ui/input";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, SettingsSwitchField } from "@/components/ui/settings-form";
import { useFlows } from "@/hooks/api/useFlowApi";
import { useFormatter } from "@/i18n";
import {
  FLOW_ERROR_MESSAGES,
  MAX_FLOW_TIMEOUT_SECONDS,
  MIN_FLOW_TIMEOUT_SECONDS,
  flowDraftFromConfig,
  type FlowDraft,
  type FlowDraftError,
} from "./flow-config";

const FLOW_FIELD_ID = "agent-general-flow";
const WAIT_FIELD_ID = "agent-general-flow-wait";
const TIMEOUT_FIELD_ID = "agent-general-flow-timeout";

/**
 * The flow a flow agent runs on each turn, whether the turn waits for the run
 * and answers its output, and how long it waits.
 */
export function FlowAgentEditor({
  draft,
  onChange,
  errors,
}: {
  draft: FlowDraft;
  onChange: (draft: FlowDraft) => void;
  errors: FlowDraftError[];
}) {
  const { t_i18n } = useFormatter();
  const { data: flows = [], isLoading } = useFlows();
  const message = (error: FlowDraftError) =>
    t_i18n(FLOW_ERROR_MESSAGES[error.code], "values" in error ? error.values : undefined);
  const flowError = errors.find((e) => e.code === "flow");
  const timeoutError = errors.find((e) => e.code === "timeout");
  // A stored flow the list does not hold (not shared with this user) stays selectable by its id.
  const known = flows.some((f) => f.id === draft.flowId);

  return (
    <div className="space-y-4" data-testid="flow-agent-editor">
      <SettingsField
        id={FLOW_FIELD_ID}
        label={t_i18n("Flow")}
        info={t_i18n("Each turn runs this flow with the message as its input. A JSON document the message carries, such as a playbook's STIX bundle, reaches the flow whole as payload.document.")}
        helper={t_i18n("The flow must be active, and shared with whoever calls the agent.")}
        error={flowError ? message(flowError) : undefined}
      >
        <SearchableSelect
          id={FLOW_FIELD_ID}
          aria-label={t_i18n("Flow")}
          aria-invalid={flowError ? true : undefined}
          className="w-full"
          value={draft.flowId}
          onValueChange={(flowId) => onChange({ ...draft, flowId })}
          placeholder={isLoading ? t_i18n("Loading...") : t_i18n("Select a flow")}
          pinned={!known && draft.flowId ? [{ value: draft.flowId, label: draft.flowId }] : undefined}
          options={flows.map((flow) => ({
            value: flow.id,
            label: flow.status === "active" ? flow.name : t_i18n("{name} (not active)", { name: flow.name }),
          }))}
        />
      </SettingsField>
      <SettingsSwitchField
        id={WAIT_FIELD_ID}
        label={t_i18n("Wait for the flow's output")}
        helper={
          draft.wait
            ? t_i18n("The turn answers the flow's final output, for a caller that reads it back, such as a playbook's Transform step.")
            : t_i18n("The turn answers at once with the run's id, for a caller that expects nothing back.")
        }
        checked={draft.wait}
        onCheckedChange={(wait) => onChange({ ...draft, wait })}
      />
      {draft.wait && (
        <SettingsField
          id={TIMEOUT_FIELD_ID}
          label={t_i18n("Timeout (seconds)")}
          helper={t_i18n("A run still going after this long is stopped and the turn fails.")}
          error={timeoutError ? message(timeoutError) : undefined}
        >
          <Input
            id={TIMEOUT_FIELD_ID}
            aria-label={t_i18n("Timeout (seconds)")}
            type="number"
            inputMode="numeric"
            min={MIN_FLOW_TIMEOUT_SECONDS}
            max={MAX_FLOW_TIMEOUT_SECONDS}
            className="w-40"
            value={draft.timeoutSeconds}
            onChange={(e) => onChange({ ...draft, timeoutSeconds: e.target.value })}
          />
        </SettingsField>
      )}
    </div>
  );
}

/** The read-only view of a flow agent's settings on the General card. */
export function FlowAgentSummary({ config }: { config: Record<string, unknown> | null }) {
  const { t_i18n } = useFormatter();
  const { data: flows = [] } = useFlows();
  const draft = flowDraftFromConfig(config);
  const flow = flows.find((f) => f.id === draft.flowId);
  return (
    <div className="rounded-sm bg-elevation-hover px-3 py-2.5 min-w-0 space-y-1.5" data-testid="flow-agent-summary">
      <p className="content-caption text-default-secondary leading-none">{t_i18n("Flow")}</p>
      <p className="content-base">{flow?.name ?? (draft.flowId || t_i18n("None"))}</p>
      <p className="content-caption text-default-secondary">
        {draft.wait
          ? t_i18n("Waits up to {seconds} s for the flow's output", { seconds: draft.timeoutSeconds })
          : t_i18n("Answers at once with the run's id")}
      </p>
    </div>
  );
}
