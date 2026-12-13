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
 * The organization notes of a built-in skill (#5350, slice 4): read after the
 * seeded body on every load, never in its place, and kept across releases. The
 * body itself stays the product's (duplicate the skill to change it).
 */
import { useState } from "react";
import { Textarea } from "@filigran/design-system";

import { AiDisabledTip } from "@/components/ui/ai-disabled";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { InfoTip } from "@/components/ui/info-tip";
import { Label } from "@/components/ui/label";
import { useToast } from "@/components/ui/toast";
import { useUpdateSkill } from "@/hooks/api/useSkillApi";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useFormatter } from "@/i18n";
import { CUSTOMER_NOTES_MAX_CHARS } from "@/lib/builtin-layers";
import type { AgentSkill } from "@/types";

export function SkillOrganizationNotes({ skill, canEdit }: { skill: AgentSkill; canEdit: boolean }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const update = useUpdateSkill();
  // PUT /skills/{id} sits behind the AI gate: with AI off a save would only refuse.
  const aiOff = useAiActionDisabled();
  const stored = skill.customer_notes ?? "";
  const [draft, setDraft] = useState<string | null>(null);
  const value = draft ?? stored;
  const changed = draft !== null && draft.trim() !== stored.trim();

  const save = () =>
    update.mutate(
      { id: skill.id, customer_notes: value.trim() || null },
      {
        onSuccess: () => {
          setDraft(null);
          toast({ title: t_i18n("Organization notes saved"), variant: "success" });
        },
      },
    );

  return (
    <Card data-testid="skill-organization-notes">
      <CardHeader className="flex-row items-center justify-between space-y-0 p-4 pb-3">
        <CardTitle className="content-base flex items-center gap-1">
          <Label id="skill-notes" htmlFor={canEdit ? "skill-notes-input" : undefined} className="content-base">
            {t_i18n("Organization notes")}
          </Label>
          <InfoTip
            label={t_i18n("What organization notes are")}
            content={t_i18n("Every agent using this skill reads them after the product's instructions, never in their place. Each release keeps them. Up to 4,000 characters.")}
          />
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-1.5 px-4 pb-4 pt-0">
        <p id="skill-notes-help" className="content-compact text-default-secondary">
          {t_i18n("Added after the product's instructions, never in their place.")}
        </p>
        {canEdit ? (
          <>
            <Textarea
              id="skill-notes-input"
              aria-describedby="skill-notes-help"
              value={value}
              maxLength={CUSTOMER_NOTES_MAX_CHARS}
              rows={4}
              placeholder={t_i18n("Your conventions for this skill: naming, owners, what to leave alone")}
              onChange={(event) => setDraft(event.target.value)}
            />
            {changed && (
              <div className="flex justify-end gap-2">
                <Button type="button" variant="secondary" size="sm" onClick={() => setDraft(null)} disabled={update.isPending}>
                  {t_i18n("Cancel")}
                </Button>
                <AiDisabledTip>
                  <Button type="button" size="sm" onClick={save} disabled={aiOff || update.isPending}>
                    {t_i18n("Save")}
                  </Button>
                </AiDisabledTip>
              </div>
            )}
          </>
        ) : stored ? (
          <p className="whitespace-pre-wrap content-compact">{stored}</p>
        ) : (
          <p className="content-compact text-default-secondary">{t_i18n("No organization notes yet.")}</p>
        )}
      </CardContent>
    </Card>
  );
}
