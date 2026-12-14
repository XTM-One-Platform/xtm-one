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

/**
 * The execution settings of a built-in agent's seeded assignment (#5350, slice 4).
 *
 * Each release rewrites a seeded assignment from its seed; the operator's value
 * of an execution setting is stored apart and laid back over the seed on every
 * boot. Per field the card shows the product's value, the organization's value
 * when one is set, and the value the runs use, with a reset per field. The rest
 * of the assignment (prompt, trigger, gates) stays locked: duplicate the fleet
 * to change it.
 */
import { useState } from "react";
import { Icon } from "@filigran/design-system";

import { AiDisabledTip } from "@/components/ui/ai-disabled";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CardEditActions } from "@/components/ui/card-edit-actions";
import { InfoTip } from "@/components/ui/info-tip";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { useToast } from "@/components/ui/toast";
import {
  useAssignmentOverride,
  useResetAssignmentOverride,
  useUpdateAssignment,
} from "@/hooks/api/useAssignmentApi";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useFormatter } from "@/i18n";
import {
  isOverridden,
  orderedOverrideFields,
  overriddenCount,
  parseWholeNumber,
  WHOLE_NUMBER_FIELDS,
  wholeNumberMax,
} from "@/lib/builtin-overrides";
import type { Assignment } from "@/types";

/** The label of each field; a field the API adds later shows its own name. */
const FIELD_LABELS: Record<string, string> = {
  max_concurrent_runs: "Runs in parallel",
  max_iterations: "Max iterations",
  timeout_seconds: "Timeout",
  retry_on_failure: "Retry on failure",
  max_retries: "Max retries",
  wait_policy: "Wait policy",
};

/**
 * One grid for the header and every row: the last column has a fixed width so a
 * row's Reset button never narrows the other columns (UX round 1, B1).
 */
const ROW_GRID = "grid grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)_minmax(0,1.4fr)_7.5rem] gap-3";

/** The range and unit help line shown under each number field (UX round 1, B2). */
const HELP_LINES: Record<string, string> = {
  max_concurrent_runs: "{min} to {max} at a time",
  timeout_seconds: "In seconds, {min} to {max}; 0 = no limit",
  max_iterations: "{min} to {max}, empty = inherited",
  max_retries: "{min} to {max}",
};

interface BuiltinOverridesCardProps {
  assignment: Assignment;
  /** Whoever may manage the built-in agent sets and resets the overrides; everyone else reads them. */
  canEdit: boolean;
  onUpdate: () => void;
}

export function BuiltinOverridesCard({ assignment, canEdit, onUpdate }: BuiltinOverridesCardProps) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const aiOff = useAiActionDisabled();
  const { data: view } = useAssignmentOverride(assignment.id);
  const update = useUpdateAssignment();
  const reset = useResetAssignmentOverride();
  const [editing, setEditing] = useState(false);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [retry, setRetry] = useState<boolean>(false);

  // An operator's own assignment on a built-in agent is edited as any other: no card.
  if (!view?.overridable) return null;

  const names = orderedOverrideFields(view);
  const count = overriddenCount(view);

  const display = (name: string, value: unknown): string => {
    // Absent is the serial default of a trigger (`inboxSlots`).
    if (name === "max_concurrent_runs" && (value === null || value === undefined)) return "1";
    if (value === null || value === undefined) {
      return name === "max_iterations" || name === "wait_policy" ? t_i18n("Inherited value") : "—";
    }
    if (typeof value === "boolean") return value ? t_i18n("On") : t_i18n("Off");
    if (name === "timeout_seconds" && value === 0) return t_i18n("No limit");
    // Seconds as the Parameters card writes them.
    if (name === "timeout_seconds" && typeof value === "number") return `${value}s`;
    if (typeof value === "object") return t_i18n("Custom");
    return String(value);
  };

  const startEditing = () => {
    const next: Record<string, string> = {};
    for (const name of names) {
      if (WHOLE_NUMBER_FIELDS[name]) {
        const effective = view.fields[name]?.effective;
        next[name] = typeof effective === "number" ? String(effective) : name === "max_concurrent_runs" ? "1" : "";
      }
    }
    setDrafts(next);
    setRetry(view.fields.retry_on_failure?.effective === true);
    setEditing(true);
  };

  // Each edited whole number, read against the API's bounds.
  const parsed: Record<string, number | null | undefined> = {};
  for (const [name, text] of Object.entries(drafts)) {
    parsed[name] = parseWholeNumber(name, text, assignment.trigger_type);
  }
  const invalid = Object.values(parsed).some((value) => value === null);

  const save = () => {
    const body: { id: string } & Partial<Assignment> = { id: assignment.id };
    const changes = body as unknown as Record<string, unknown>;
    for (const [name, value] of Object.entries(parsed)) {
      const next = value === undefined ? null : value;
      const current = view.fields[name]?.effective ?? (name === "max_concurrent_runs" ? 1 : null);
      if (next === current) continue;
      if (name === "max_concurrent_runs") {
        // Only the override key changes; the API keeps the seeded trigger whole.
        body.trigger_config = { ...(assignment.trigger_config ?? {}), max_concurrent_runs: next ?? undefined };
      } else {
        changes[name] = next;
      }
    }
    if (names.includes("retry_on_failure") && retry !== (view.fields.retry_on_failure?.effective === true)) {
      body.retry_on_failure = retry;
    }
    if (Object.keys(body).length === 1) {
      setEditing(false);
      return;
    }
    update.mutate(body, {
      onSuccess: () => {
        toast({ title: t_i18n("Execution settings saved"), variant: "success" });
        setEditing(false);
        onUpdate();
      },
    });
  };

  const resetField = (field: string) =>
    reset.mutate(
      { id: assignment.id, field },
      {
        onSuccess: () => {
          toast({ title: t_i18n("Back to the product's value"), variant: "success" });
          onUpdate();
        },
      },
    );

  return (
    <Card data-testid="builtin-overrides-card">
      <CardHeader className="flex-row items-center justify-between space-y-0 p-4 pb-3">
        <CardTitle className="content-base flex items-center gap-2">
          <Icon name="settings" size={16} className="text-accent" aria-hidden /> {t_i18n("Execution settings of this built-in assignment")}
          <InfoTip
            label={t_i18n("What these settings are")}
            content={t_i18n("Each release rewrites this assignment from the product and keeps your values of these settings. The prompt and the trigger stay the product's: duplicate the fleet to change them.")}
          />
        </CardTitle>
        <CardEditActions
          editing={editing}
          canEdit={canEdit}
          aiGated
          onEdit={startEditing}
          onCancel={() => setEditing(false)}
          onSave={save}
          saveDisabled={update.isPending || aiOff || invalid}
          testIds={{ edit: "builtin-overrides-edit", save: "builtin-overrides-save" }}
        />
      </CardHeader>
      <CardContent className="space-y-3 px-4 pb-4 pt-0">
        <p className="content-compact text-default-secondary">
          {count === 0
            ? t_i18n("Every setting follows the product.")
            : t_i18n("{count, plural, one {# setting set by your organization, kept across releases} other {# settings set by your organization, kept across releases}}", { count })}
        </p>
        <div className={`${ROW_GRID} content-caption text-default-secondary`} aria-hidden>
          <span>{t_i18n("Setting")}</span>
          <span>{t_i18n("Product value")}</span>
          <span>{t_i18n("In effect")}</span>
          <span />
        </div>
        {/* A short settings list, not a records table: one row per setting, the product's value beside the one in effect. */}
        <ul className="content-compact" aria-label={t_i18n("Execution settings of this built-in assignment")}>
          {names.map((name) => {
            const field = view.fields[name];
            const yours = isOverridden(field);
            const label = t_i18n(FIELD_LABELS[name] ?? name);
            const max = wholeNumberMax(name, assignment.trigger_type);
            const helpId = `override-help-${name}`;
            const help =
              max != null && WHOLE_NUMBER_FIELDS[name]
                ? t_i18n(HELP_LINES[name] ?? "{min} to {max}", { min: WHOLE_NUMBER_FIELDS[name].min, max })
                : null;
            return (
              <li key={name} className={`${ROW_GRID} min-h-11 border-t border-elevation-subtle-soft items-center py-2`} data-testid={`override-row-${name}`}>
                <span className="font-medium">{label}</span>
                <span className="text-default-secondary">
                  <span className="sr-only">{t_i18n("Product value")} </span>
                  {display(name, field?.seeded)}
                </span>
                <span>
                  {editing && WHOLE_NUMBER_FIELDS[name] ? (
                    <span className="flex flex-col gap-1 py-1">
                      <span className="flex items-center gap-2">
                        <Input
                          aria-label={label}
                          aria-describedby={help ? helpId : undefined}
                          inputMode="numeric"
                          className="h-9 w-28"
                          value={drafts[name] ?? ""}
                          placeholder={name === "max_iterations" ? t_i18n("Inherited value") : undefined}
                          aria-invalid={parsed[name] === null}
                          onChange={(event) => setDrafts((prev) => ({ ...prev, [name]: event.target.value }))}
                        />
                        {name === "timeout_seconds" && <span className="text-default-secondary">{t_i18n("seconds")}</span>}
                      </span>
                      {help && (
                        <span id={helpId} className="content-caption text-default-secondary">
                          {help}
                        </span>
                      )}
                    </span>
                  ) : editing && name === "retry_on_failure" ? (
                    <Switch aria-label={label} checked={retry} onCheckedChange={setRetry} />
                  ) : (
                    <span className="flex items-center gap-2">
                      <span className="sr-only">{t_i18n("In effect")} </span>
                      <span className="font-semibold">{display(name, field?.effective)}</span>
                      {yours && <Badge variant="secondary">{t_i18n("Set by your organization")}</Badge>}
                    </span>
                  )}
                </span>
                <span className="flex justify-end">
                  {canEdit && yours && !editing && (
                    <AiDisabledTip>
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="gap-1.5"
                        disabled={aiOff || reset.isPending}
                        onClick={() => resetField(name)}
                        aria-label={t_i18n("Reset {setting} to the product's value", { setting: label })}
                      >
                        <Icon name="rotate-ccw" size={16} aria-hidden /> {t_i18n("Reset")}
                      </Button>
                    </AiDisabledTip>
                  )}
                </span>
              </li>
            );
          })}
        </ul>
        {editing && invalid && (
          <p role="alert" className="content-caption text-feedback-error-primary">
            {t_i18n("Enter a whole number within the range shown under the field.")}
          </p>
        )}
        {canEdit && count > 1 && !editing && (
          <div className="flex justify-end">
            <AiDisabledTip>
              <Button type="button" variant="secondary" size="sm" disabled={aiOff || reset.isPending} onClick={() => resetField("*")}>
                {t_i18n("Reset all to the product's values")}
              </Button>
            </AiDisabledTip>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
