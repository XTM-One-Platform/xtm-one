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
 * The way out of a decision nobody can answer now (#7346): it ends without an answer, so it leaves the list. What that
 * ends is said beside the button, by source. Drawn at the foot of the shared card when the server allows it.
 */
import { useId } from "react";

import { Button } from "@/components/ui/button";
import { useToast } from "@/components/ui/toast";
import { useDismissDecision, type WaitingDecision } from "@/hooks/api/useDecisionApi";
import { useFormatter } from "@/i18n";

/** What dismissing ends, by source. Catalog keys. @i18n-keys */
const DISMISS_EFFECTS = {
  run: "Dismissing ends the run with no action taken.",
  flow_run: "Dismissing cancels the flow run.",
  work_item: "Dismissing cancels the work item.",
} as const satisfies Record<WaitingDecision["source_type"], string>;

export function DismissDecision({ row, onDismissed }: { row: WaitingDecision; onDismissed: () => void }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const dismiss = useDismissDecision();
  const effectId = useId();

  const send = async () => {
    try {
      await dismiss.mutateAsync(row.id);
      toast({ title: t_i18n("Decision dismissed"), variant: "success" });
      onDismissed();
    } catch (e) {
      // The backend detail is untranslated: log it, show a translated hint.
      console.error("decision dismiss failed", e);
      toast({
        title: t_i18n("Could not dismiss the decision"),
        description: t_i18n("Try again, or reload the page if it changed."),
        variant: "error",
      });
    }
  };

  return (
    <div className="flex flex-wrap items-center justify-between gap-2" data-testid="decision-dismiss">
      <p id={effectId} className="min-w-0 content-compact text-default-secondary">
        {t_i18n(DISMISS_EFFECTS[row.source_type])}
      </p>
      <Button
        variant="outline"
        size="sm"
        className="h-9 shrink-0"
        disabled={dismiss.isPending}
        aria-describedby={effectId}
        onClick={() => void send()}
        data-testid="decision-dismiss-send"
      >
        {t_i18n("Dismiss decision")}
      </Button>
    </div>
  );
}
