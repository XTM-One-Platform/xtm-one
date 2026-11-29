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

import { useId, useState } from "react";
import { Textarea } from "@filigran/design-system";
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useToast } from "@/components/ui/toast";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import { useAnswerSheet, useImportAnswers } from "@/hooks/api/useEvaluationApi";
import { useFormatter } from "@/i18n";
import type { AnswerSheetEntry, EvaluationExternalSubject } from "@/types";

const HEADING = "flex items-center gap-1 content-caption font-medium text-default-secondary";

const entryKey = (entry: Pick<AnswerSheetEntry, "dataset_id" | "position">) => `${entry.dataset_id}:${entry.position}`;

export interface ImportAnswersDialogProps {
  evaluationId: string;
  subject: EvaluationExternalSubject;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

/**
 * Import answers collected outside the platform (#2508): each entry's prompt and the
 * names of its files, as a person hands them to a vendor's chat application, and a field
 * to paste that application's answer. The answers given become one run of the subject,
 * scored in the background; an entry left empty is left out of it.
 */
export function ImportAnswersDialog({ evaluationId, subject, open, onOpenChange }: ImportAnswersDialogProps) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const aiOff = useAiActionDisabled();
  const labelId = useId();
  const { data: sheet, isPending, isError } = useAnswerSheet(evaluationId, subject.id, open);
  const importAnswers = useImportAnswers();
  const [label, setLabel] = useState("");
  const [answers, setAnswers] = useState<Record<string, string>>({});

  const filled = (sheet ?? []).filter((entry) => (answers[entryKey(entry)] ?? "").trim() !== "");
  const canImport = label.trim() !== "" && filled.length > 0 && !importAnswers.isPending;

  const close = (next: boolean) => {
    if (!next) {
      setLabel("");
      setAnswers({});
    }
    onOpenChange(next);
  };

  const handleImport = async () => {
    if (!canImport) return;
    try {
      await importAnswers.mutateAsync({
        evaluationId,
        subjectId: subject.id,
        label: label.trim(),
        answers: filled.map((entry) => ({
          dataset_id: entry.dataset_id,
          position: entry.position,
          answer: answers[entryKey(entry)],
        })),
      });
      toast({ title: t_i18n("Answers imported: scoring started"), variant: "success" });
      close(false);
    } catch {
      toast({ title: t_i18n("Failed to import the answers"), variant: "error" });
    }
  };

  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent className="max-w-3xl">
        <DialogHeader>
          <DialogTitle>{t_i18n("Import answers for {name}", { name: subject.name })}</DialogTitle>
          <DialogDescription>
            {t_i18n(
              "Give each entry's prompt and files to the chat application as a person would, then paste its answer. Entries left empty are left out.",
            )}
          </DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-3">
          <div>
            <Label htmlFor={labelId} className={HEADING}>{t_i18n("Where the answers come from")}</Label>
            <Input
              id={labelId}
              aria-label={t_i18n("Where the answers come from")}
              value={label}
              onChange={(e) => setLabel(e.target.value)}
              placeholder={t_i18n("e.g. ChatGPT app, GPT-5")}
              maxLength={100}
            />
          </div>
          {isPending ? (
            <p className="content-compact text-default-secondary">{t_i18n("Loading the entries…")}</p>
          ) : isError ? (
            <p className="content-compact text-feedback-error-primary">{t_i18n("The entries could not be loaded.")}</p>
          ) : (sheet ?? []).length === 0 ? (
            <p className="content-compact text-default-secondary">{t_i18n("No dataset entry to answer.")}</p>
          ) : (
            (sheet ?? []).map((entry) => {
              const key = entryKey(entry);
              const name = entry.description?.trim() || t_i18n("Entry {position}", { position: entry.position + 1 });
              return (
                <div key={key} className="space-y-1.5 rounded-sm border border-elevation-subtle-soft p-3">
                  <p className="content-base font-medium">
                    {name}
                    <span className="content-caption text-default-secondary"> · {entry.dataset_name}</span>
                  </p>
                  <p className="content-compact whitespace-pre-wrap text-default-secondary line-clamp-6">
                    {entry.input_prompt}
                  </p>
                  {entry.files.length > 0 && (
                    <p className="content-caption text-default-secondary">
                      {t_i18n("Files: {names}", { names: entry.files.map((file) => file.filename).join(", ") })}
                    </p>
                  )}
                  <Textarea
                    aria-label={t_i18n("Answer to {entry}", { entry: name })}
                    value={answers[key] ?? ""}
                    onChange={(e) => setAnswers((current) => ({ ...current, [key]: e.target.value }))}
                    minRows={3}
                  />
                </div>
              );
            })
          )}
        </DialogBody>
        <DialogFooter>
          <p className="content-caption text-default-secondary mr-auto">
            {t_i18n("{count} of {total} entries answered", { count: filled.length, total: sheet?.length ?? 0 })}
          </p>
          <Button variant="ghost" onClick={() => close(false)}>{t_i18n("Cancel")}</Button>
          <Button disabled={!canImport || aiOff} onClick={handleImport}>{t_i18n("Import and score")}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
