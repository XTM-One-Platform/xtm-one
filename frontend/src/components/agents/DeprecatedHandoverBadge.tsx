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

import { Badge } from "@/components/ui/badge";
import { Tip } from "@/components/ui/tooltip";
import { useFormatter } from "@/i18n";

/**
 * The badge of a handover that grants nothing, on every handover list of the
 * agent page. `deprecated`: its agent no longer reaches the target, active
 * again once the target is shared back. `not_exposed`: the target fleet's
 * exposure rule refuses it, which sharing does not change.
 */
export function DeprecatedHandoverBadge({ reason }: { reason: "deprecated" | "not_exposed" }) {
  const { t_i18n } = useFormatter();
  return reason === "not_exposed" ? (
    <Tip content={t_i18n("Inactive: the target belongs to another fleet that does not expose it.")}>
      <Badge variant="warning" className="content-caption shrink-0">{t_i18n("Refused")}</Badge>
    </Tip>
  ) : (
    <Tip content={t_i18n("Inactive while this agent no longer reaches it; active again once it is shared back.")}>
      <Badge variant="warning" className="content-caption shrink-0">{t_i18n("Deprecated")}</Badge>
    </Tip>
  );
}
