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
 * "Import fleet": create a fleet from a file exported on this or another XTM
 * One platform (the fleet page's Export, `GET /fleets/{id}/spec`).
 *
 * Two steps, the server's dry run first: the file is read in the browser and
 * sent as `spec_text` to `POST /fleets/apply?dry_run=true`, which answers the
 * plan and writes nothing (what is created, added or left as it is, what this
 * platform cannot resolve, the warnings). Import applies the same text; an
 * unresolved reference blocks it unless the person accepts importing the rest.
 * The fleet and its agents become the importer's own, every imported
 * automation switched off; secrets never travel in the file, so integrations
 * are connected again on this platform. The fleet page opens once imported.
 *
 * Applying creates agents, so the route sits behind the AI gate like an agent
 * import: with AI off the buttons are visibly unavailable.
 */
import { useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Icon, Spinner } from "@filigran/design-system";

import { AiDisabledTip } from "@/components/ui/ai-disabled";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { RefusalAlert } from "@/components/ui/refusal-alert";
import { SettingsSwitchField } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { useApplyFleetSpec, type FleetSpecPlan } from "@/hooks/api/useFleetApi";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useFormatter } from "@/i18n";

import {
  FLEET_SPEC_ACCEPT,
  canApplyFleetImport,
  fleetImportRows,
  fleetImportSummary,
  fleetSpecFileProblem,
  type FleetImportRow,
} from "./fleet-import";

const ACTION_VARIANT: Record<FleetImportRow["action"], "success" | "cyan" | "warning" | "outline"> = {
  create: "success",
  add: "success",
  update: "cyan",
  remove: "warning",
  unchanged: "outline",
};

export function ImportFleetDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const navigate = useNavigate();
  const aiOff = useAiActionDisabled();
  const apply = useApplyFleetSpec();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [fileName, setFileName] = useState<string | null>(null);
  const [specText, setSpecText] = useState<string | null>(null);
  const [plan, setPlan] = useState<FleetSpecPlan | null>(null);
  const [allowPartial, setAllowPartial] = useState(false);
  const [error, setError] = useState<{ message: string; detail: string | null } | null>(null);
  const [dragging, setDragging] = useState(false);

  const reset = () => {
    setFileName(null);
    setSpecText(null);
    setPlan(null);
    setAllowPartial(false);
    setError(null);
  };

  const close = (next: boolean) => {
    if (!next) reset();
    onOpenChange(next);
  };

  const refusal = (err: unknown, fallback: string) => {
    const raw = err instanceof Error ? err.message : "";
    const status = (err as { status?: number } | null)?.status;
    if (status === 422) return { message: t_i18n("This file is not a fleet this platform can read."), detail: raw || null };
    if (status === 403) return { message: t_i18n("You are not allowed to import a fleet."), detail: raw || null };
    return { message: fallback, detail: raw || null };
  };

  const readFile = async (file: File | undefined) => {
    if (!file || aiOff) return;
    reset();
    setFileName(file.name);
    const text = await file.text();
    const problem = fleetSpecFileProblem(text, t_i18n);
    if (problem) {
      setError({ message: problem, detail: null });
      return;
    }
    setSpecText(text);
    try {
      setPlan(await apply.mutateAsync({ spec_text: text, allow_partial: false, dry_run: true }));
    } catch (err) {
      setError(refusal(err, t_i18n("The file could not be checked.")));
    }
  };

  const importFleet = async () => {
    if (!specText || !plan || aiOff) return;
    setError(null);
    try {
      const applied = await apply.mutateAsync({ spec_text: specText, allow_partial: allowPartial, dry_run: false });
      const summary = fleetImportSummary(applied, t_i18n);
      toast({ title: summary.title, description: summary.lines.join(" "), variant: summary.variant });
      close(false);
      if (applied.fleet_id) {
        navigate(`/fleets/${applied.fleet_id}`, { state: { backTo: "/fleets", backLabel: "Back to Fleets" } });
      }
    } catch (err) {
      setError(refusal(err, t_i18n("The fleet was not imported.")));
    }
  };

  const rows = plan ? fleetImportRows(plan, t_i18n) : [];
  const checking = apply.isPending && !plan;
  const importing = apply.isPending && !!plan;

  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent className="max-h-[90vh] max-w-2xl overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{t_i18n("Import fleet")}</DialogTitle>
          <DialogDescription>
            {t_i18n("Create a fleet from a file exported on this or another XTM One platform. You see what will be created before anything is written.")}
          </DialogDescription>
        </DialogHeader>

        <input
          ref={fileInputRef}
          type="file"
          accept={FLEET_SPEC_ACCEPT}
          className="hidden"
          aria-label={t_i18n("Fleet file")}
          onChange={(e) => {
            void readFile(e.target.files?.[0]);
            // Cleared so picking the same file twice reads it again.
            e.target.value = "";
          }}
        />

        <AiDisabledTip>
          <button
            type="button"
            disabled={aiOff || apply.isPending}
            onClick={() => fileInputRef.current?.click()}
            onDragOver={(e) => {
              e.preventDefault();
              setDragging(true);
            }}
            onDragLeave={() => setDragging(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDragging(false);
              void readFile(e.dataTransfer.files?.[0]);
            }}
            className={
              dragging
                ? "flex w-full items-center gap-3 rounded-sm border border-dashed border-accent bg-elevation-hover p-4 text-left disabled:opacity-60"
                : "flex w-full items-center gap-3 rounded-sm border border-dashed border-elevation-subtle p-4 text-left hover:bg-elevation-hover disabled:opacity-60"
            }
          >
            {checking && <Spinner size="md" tone="inherit" />}
            {!checking && <Icon name="file-up" size={20} aria-hidden />}
            <span className="min-w-0">
              <span className="block truncate content-base font-medium">
                {fileName ?? t_i18n("Pick a fleet file, or drop one here")}
              </span>
              <span className="block content-compact text-default-secondary">
                {checking ? t_i18n("Checking the file...") : t_i18n("A .json or .yaml file exported from a fleet page.")}
              </span>
            </span>
          </button>
        </AiDisabledTip>

        {plan && (
          <div className="space-y-3">
            <p className="content-base font-medium">
              {t_i18n("What the import will do in the fleet \"{slug}\"", { slug: plan.fleet_slug })}
            </p>
            <ul className="max-h-72 space-y-1.5 overflow-y-auto rounded-sm border border-elevation-subtle p-2" aria-label={t_i18n("Import plan")}>
              {rows.map((row) => (
                <li key={row.key} className="flex items-start gap-2 content-compact">
                  <Badge variant={ACTION_VARIANT[row.action]} className="shrink-0">
                    {row.actionLabel}
                  </Badge>
                  <span className="min-w-0">
                    <span className="text-default-secondary">{row.object}</span>{" "}
                    <span className="font-medium text-default-primary">{row.name}</span>
                    {row.detail && <span className="block text-default-secondary">{row.detail}</span>}
                  </span>
                </li>
              ))}
            </ul>

            {plan.unresolved.length > 0 && (
              <div className="space-y-2 rounded-sm border border-alert-warning bg-alert-warning px-3 py-2">
                <p className="content-compact font-medium">{t_i18n("This platform cannot resolve:")}</p>
                <ul className="list-disc space-y-0.5 pl-5 content-compact">
                  {plan.unresolved.map((line) => (
                    <li key={line}>{line}</li>
                  ))}
                </ul>
                <SettingsSwitchField
                  id="fleet-import-partial"
                  label={t_i18n("Import the rest")}
                  helper={t_i18n("Leave these out and import everything else.")}
                  info={t_i18n("On: the fleet is imported without the references listed above; you add them later. Off: nothing is imported while one is unresolved.")}
                  checked={allowPartial}
                  onCheckedChange={setAllowPartial}
                />
              </div>
            )}

            {plan.warnings.length > 0 && (
              <ul className="list-disc space-y-0.5 pl-5 content-compact text-default-secondary" aria-label={t_i18n("Warnings")}>
                {plan.warnings.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            )}

            <p className="rounded-sm border border-elevation-subtle-soft bg-elevation-hover px-3 py-2 content-compact text-default-secondary">
              {t_i18n("The fleet and its agents become yours. Every imported automation is switched off, and secrets are never in the file: connect the integrations again on this platform.")}
            </p>
          </div>
        )}

        {error && <RefusalAlert message={error.message} detail={error.detail} />}

        <div className="sticky -bottom-6 -mb-6 flex justify-end gap-2 bg-elevation-default pb-6 pt-2">
          <Button type="button" variant="secondary" onClick={() => close(false)}>
            {t_i18n("Cancel")}
          </Button>
          <AiDisabledTip>
            <Button
              type="button"
              className="gap-1.5"
              disabled={!plan || aiOff || apply.isPending || !canApplyFleetImport(plan, allowPartial)}
              aria-busy={importing || undefined}
              onClick={() => void importFleet()}
            >
              {importing && <Spinner size="sm" tone="inherit" />}
              {!importing && <Icon name="upload" size={16} aria-hidden />}
              {t_i18n("Import")}
            </Button>
          </AiDisabledTip>
        </div>
      </DialogContent>
    </Dialog>
  );
}
