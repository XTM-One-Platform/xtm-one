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

import { Icon } from "@filigran/design-system";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { SettingsField, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { useFormatter } from "@/i18n";
import {
  DECISION_ERROR_MESSAGES,
  MAX_DECISION_LABELS,
  decisionDraftFromConfig,
  type DecisionDraft,
  type DecisionDraftError,
} from "./decision-config";

const LABELS_FIELD_ID = "agent-general-decision-labels";
const FLOOR_FIELD_ID = "agent-general-decision-floor";

/**
 * The labels a decision agent picks from, and the confidence under which it
 * answers "uncertain": one row per label (name, description, remove), checked
 * with the server's rules as the user types.
 */
export function DecisionLabelsEditor({
  draft,
  onChange,
  errors,
}: {
  draft: DecisionDraft;
  onChange: (draft: DecisionDraft) => void;
  errors: DecisionDraftError[];
}) {
  const { t_i18n } = useFormatter();
  const message = (error: DecisionDraftError) => t_i18n(DECISION_ERROR_MESSAGES[error.code], error.values);
  const listErrors = errors.filter((e) => e.index === undefined && e.code !== "floor");
  const floorError = errors.find((e) => e.code === "floor");

  const updateChoice = (index: number, patch: Partial<DecisionDraft["choices"][number]>) =>
    onChange({ ...draft, choices: draft.choices.map((c, i) => (i === index ? { ...c, ...patch } : c)) });
  const removeChoice = (index: number) => onChange({ ...draft, choices: draft.choices.filter((_, i) => i !== index) });
  const addChoice = () => onChange({ ...draft, choices: [...draft.choices, { label: "", description: "" }] });

  return (
    <div className="space-y-4" data-testid="decision-labels-editor">
      <SettingsField
        id={LABELS_FIELD_ID}
        label={t_i18n("Decision labels")}
        info={t_i18n("The answers the decision model picks from, 2 to 16. A label is the value callers branch on, for example \"still_malicious\"; its description tells the model when to pick it.")}
        helper={t_i18n("Letters, digits, _, - or ., no spaces; each with a short description.")}
        error={listErrors.length > 0 ? listErrors.map(message).join(" ") : undefined}
      >
        <div className="space-y-2" role="group" aria-labelledby={settingsFieldLabelId(LABELS_FIELD_ID)} aria-describedby={settingsFieldHintId(LABELS_FIELD_ID)}>
          {draft.choices.map((choice, index) => {
            const rowErrors = errors.filter((e) => e.index === index);
            const position = index + 1;
            return (
              // Rows have no stable id: a label is what the user is editing.
              <div key={index} className="space-y-1">
                <div className="flex items-start gap-2">
                  <Input
                    aria-label={t_i18n("Label {position}", { position })}
                    aria-invalid={rowErrors.some((e) => e.code !== "description") || undefined}
                    className="w-48 shrink-0 font-mono-plex"
                    value={choice.label}
                    placeholder={t_i18n("Label")}
                    onChange={(e) => updateChoice(index, { label: e.target.value })}
                  />
                  <Input
                    aria-label={t_i18n("Description of label {position}", { position })}
                    aria-invalid={rowErrors.some((e) => e.code === "description") || undefined}
                    className="min-w-0 flex-1"
                    value={choice.description}
                    placeholder={t_i18n("When the model should pick it")}
                    onChange={(e) => updateChoice(index, { description: e.target.value })}
                  />
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    aria-label={t_i18n("Remove label {position}", { position })}
                    onClick={() => removeChoice(index)}
                  >
                    <Icon name="trash-2" size={16} aria-hidden />
                  </Button>
                </div>
                {rowErrors.map((error) => (
                  <p key={error.code} role="alert" className="content-compact text-feedback-error-primary">
                    {message(error)}
                  </p>
                ))}
              </div>
            );
          })}
          <Button type="button" variant="outline" size="sm" onClick={addChoice} disabled={draft.choices.length >= MAX_DECISION_LABELS}>
            <Icon name="plus" size={16} aria-hidden /> {t_i18n("Add label")}
          </Button>
        </div>
      </SettingsField>
      <SettingsField
        id={FLOOR_FIELD_ID}
        label={t_i18n("Confidence floor")}
        info={t_i18n("From 0 to 1, for example 0.8: under it the agent answers \"uncertain\" instead of a label, so a caller can hand the case to an agent or a person. Empty always answers the best label.")}
        helper={t_i18n("Under this confidence the agent answers \"uncertain\". Empty: no floor.")}
        error={floorError ? message(floorError) : undefined}
      >
        <Input
          id={FLOOR_FIELD_ID}
          aria-labelledby={settingsFieldLabelId(FLOOR_FIELD_ID)}
          aria-describedby={settingsFieldHintId(FLOOR_FIELD_ID)}
          type="number"
          min={0}
          max={1}
          step={0.05}
          className="w-32 font-mono-plex tabular-nums"
          value={draft.confidenceFloor}
          placeholder={t_i18n("None")}
          onChange={(e) => onChange({ ...draft, confidenceFloor: e.target.value })}
        />
      </SettingsField>
    </div>
  );
}

/** A decision agent's labels, read-only, under the General card's overview. */
export function DecisionLabelsSummary({ config }: { config: Record<string, unknown> | null }) {
  const { t_i18n } = useFormatter();
  const draft = decisionDraftFromConfig(config);
  const labels = draft.choices.map((c) => c.label).filter(Boolean);
  return (
    <div className="rounded-sm bg-elevation-hover px-3 py-2.5 min-w-0 space-y-1.5" data-testid="decision-labels-summary">
      <p className="content-caption text-default-secondary leading-none">{t_i18n("Decision labels")}</p>
      {labels.length > 0 ? (
        <div className="flex flex-wrap gap-1.5">
          {labels.map((label) => (
            <Badge key={label} variant="outline" className="font-mono-plex">{label}</Badge>
          ))}
        </div>
      ) : (
        <p className="content-base text-default-secondary italic">{t_i18n("None")}</p>
      )}
      {draft.confidenceFloor && (
        <p className="content-caption text-default-secondary">
          {t_i18n("Confidence floor: {floor}", { floor: draft.confidenceFloor })}
        </p>
      )}
    </div>
  );
}
