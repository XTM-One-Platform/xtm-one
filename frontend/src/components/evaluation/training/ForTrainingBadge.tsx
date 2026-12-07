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
 * "For training" indicator for a dataset built from agent runs (`for_training`).
 *
 * Such a dataset copies entries that evaluations already score, for a training job
 * to learn from: no evaluation links it, so the pickers leave it out, and an
 * evaluation that linked one before that rule does not launch until it is unlinked
 * (`services/evaluation/training/dataset_use.py`). It explains itself on hover and
 * keyboard focus, with the glossary's sentence.
 */

import { Icon } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { InfoLabel } from "@/components/ui/info-tip";
import { useFormatter } from "@/i18n";
import { EVALUATION_TERMS } from "@/lib/evaluation-glossary";

export function ForTrainingBadge({ size = "default" }: { size?: "sm" | "default" }) {
  const { t_i18n } = useFormatter();
  return (
    <InfoLabel content={t_i18n(EVALUATION_TERMS.forTraining)}>
      <Badge variant="outline" className="content-caption gap-1 whitespace-nowrap">
        <Icon name="list-tree" className={size === "sm" ? "h-2.5 w-2.5" : "h-3 w-3"} aria-hidden /> {t_i18n("For training")}
      </Badge>
    </InfoLabel>
  );
}
