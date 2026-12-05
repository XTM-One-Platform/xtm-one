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
import { Icon, Textarea } from "@filigran/design-system";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { InfoLabel, InfoTip } from "@/components/ui/info-tip";
import { Tip } from "@/components/ui/tooltip";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { ImportAnswersDialog } from "@/components/evaluation/import-answers-dialog";
import { useToast } from "@/components/ui/toast";
import { EVALUATION_TERMS } from "@/lib/evaluation-glossary";
import { useAiActionDisabled } from "@/hooks/useAiDisabled";
import {
  useAddBareModel,
  useRemoveBareModel,
  useSetBareModelBaseline,
} from "@/hooks/api/useEvaluationApi";
import { useFormatter } from "@/i18n";
import type { EvaluationExternalSubject } from "@/types";

const HEADING =
  "flex items-center gap-1 content-caption font-medium text-default-secondary";

export interface EvaluationBareModelCardProps {
  evaluationId: string;
  subjects: EvaluationExternalSubject[];
  canManage: boolean;
  editing: boolean;
}

type ExternalKind = EvaluationExternalSubject["kind"];

/**
 * The "Without an agent" card of `EvaluationDetail.tsx`'s Configuration tab (#2508): the
 * way people work without an agent, as subjects beside the agents, each one can be the
 * evaluation's baseline.
 *
 * - A bare model hands each entry's prompt and files to a model and nothing else, once per
 *   model of the evaluation. What shapes its answers (system prompt, temperature, JSON
 *   output) is fixed once added: a different setup is another bare model.
 * - Imported answers are collected by hand in a vendor's chat application and imported
 *   (`ImportAnswersDialog`): nothing runs them, each import is a run of its own.
 */
export function EvaluationBareModelCard({
  evaluationId,
  subjects,
  canManage,
  editing,
}: EvaluationBareModelCardProps) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const addBareModel = useAddBareModel();
  const removeBareModel = useRemoveBareModel();
  const setBaseline = useSetBareModelBaseline();
  // Every control below calls a route behind the AI gate: unavailable, and visibly so, with AI off.
  const aiOff = useAiActionDisabled();
  const ids = {
    kind: useId(),
    name: useId(),
    systemPrompt: useId(),
    temperature: useId(),
    jsonOutput: useId(),
  };
  const [kind, setKind] = useState<ExternalKind>("bare_model");
  const [importing, setImporting] = useState<EvaluationExternalSubject | null>(
    null,
  );
  const [name, setName] = useState("");
  const [systemPrompt, setSystemPrompt] = useState("");
  const [temperature, setTemperature] = useState("");
  const [jsonOutput, setJsonOutput] = useState(false);

  const parsedTemperature =
    temperature.trim() === "" ? null : Number(temperature);
  const temperatureValid =
    parsedTemperature === null ||
    (Number.isFinite(parsedTemperature) &&
      parsedTemperature >= 0 &&
      parsedTemperature <= 2);
  const bare = kind === "bare_model";
  const canAdd =
    name.trim() !== "" &&
    (!bare || temperatureValid) &&
    !addBareModel.isPending;

  const handleAdd = async () => {
    if (!canAdd) return;
    try {
      await addBareModel.mutateAsync({
        evaluationId,
        subject: bare
          ? {
              kind,
              name: name.trim(),
              systemPrompt,
              temperature: parsedTemperature,
              outputFormat: jsonOutput ? "json" : null,
            }
          : { kind, name: name.trim() },
      });
      setName("");
      setSystemPrompt("");
      setTemperature("");
      setJsonOutput(false);
      toast({
        title: bare
          ? t_i18n("Bare model added")
          : t_i18n("Imported answers added"),
        variant: "success",
      });
    } catch {
      toast({ title: t_i18n("Failed to add the subject"), variant: "error" });
    }
  };

  const handleRemove = async (subject: EvaluationExternalSubject) => {
    try {
      await removeBareModel.mutateAsync({
        evaluationId,
        subjectId: subject.id,
      });
      toast({ title: t_i18n("Subject removed"), variant: "success" });
    } catch {
      toast({
        title: t_i18n("Failed to remove the subject"),
        variant: "error",
      });
    }
  };

  const handleBaseline = async (subject: EvaluationExternalSubject) => {
    try {
      await setBaseline.mutateAsync({
        evaluationId,
        subjectId: subject.is_baseline ? null : subject.id,
      });
    } catch {
      toast({
        title: t_i18n("Failed to update the baseline"),
        variant: "error",
      });
    }
  };

  return (
    <Card className="layer-1 bg-elevation-default backdrop-blur-sm border-elevation-subtle-soft">
      <CardHeader className="pb-2">
        <div className="flex items-center gap-2">
          <Icon name="brain" className="h-3.5 w-3.5 text-default-secondary" />
          <CardTitle className="text-base font-medium">
            {t_i18n("Without an agent")}
          </CardTitle>
          <InfoTip
            content={`${t_i18n(EVALUATION_TERMS.bareModel)} ${t_i18n(EVALUATION_TERMS.importedAnswers)}`}
            label={t_i18n("What a bare model and imported answers are")}
          />
          <Badge variant="outline" className="content-caption">
            {t_i18n("{count} selected", { count: subjects.length })}
          </Badge>
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        {subjects.length === 0 ? (
          <div className="rounded-sm border border-dashed border-elevation-subtle-soft p-4 text-center">
            <p className="content-compact text-default-secondary">
              {t_i18n(
                "Nothing yet. Add a bare model or imported answers to compare the agents with the way people work without them.",
              )}
            </p>
          </div>
        ) : (
          <div className="space-y-1">
            {subjects.map((subject) => (
              <div
                key={subject.id}
                className="rounded-sm bg-elevation-default px-4 py-2.5 hover:bg-elevation-hover transition-colors"
              >
                <div className="flex items-center gap-3">
                  <Icon
                    name={subject.kind === "bare_model" ? "brain" : "upload"}
                    className="h-4 w-4 text-accent shrink-0"
                  />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <p className="content-base font-medium truncate">
                        {subject.name}
                      </p>
                      {subject.is_baseline && (
                        <InfoLabel
                          content={t_i18n(EVALUATION_TERMS.baselineAgent)}
                          className="shrink-0"
                        >
                          <Badge
                            variant="outline"
                            className="gap-1 content-caption border-feedback-alert-primary/30 text-feedback-warning-primary"
                          >
                            <Icon name="star" className="h-2.5 w-2.5" />
                            {t_i18n("Baseline")}
                          </Badge>
                        </InfoLabel>
                      )}
                    </div>
                    {subject.kind === "bare_model" ? (
                      <p className="content-caption text-default-secondary truncate">
                        {subject.system_prompt
                          ? t_i18n("System prompt: {prompt}", {
                              prompt: subject.system_prompt,
                            })
                          : t_i18n("No system prompt")}
                        {" · "}
                        {t_i18n("Temperature {value}", {
                          value: subject.temperature ?? 1,
                        })}
                        {subject.output_format === "json" &&
                          ` · ${t_i18n("JSON output")}`}
                      </p>
                    ) : (
                      <p className="content-caption text-default-secondary truncate">
                        {t_i18n(
                          "Answers collected in a chat application, imported by hand",
                        )}
                      </p>
                    )}
                  </div>
                  {canManage && subject.kind === "imported_answers" && (
                    <Button
                      variant="ghost"
                      size="sm"
                      className="gap-1.5"
                      aria-label={t_i18n("Import answers") + ` ${subject.name}`}
                      disabled={aiOff}
                      onClick={() => setImporting(subject)}
                    >
                      <Icon name="upload" className="h-3.5 w-3.5" />
                      {t_i18n("Import answers")}
                    </Button>
                  )}
                  {canManage && (
                    <Tip
                      content={
                        subject.is_baseline
                          ? t_i18n("Clear the baseline")
                          : t_i18n("Set as baseline")
                      }
                    >
                      <Button
                        variant="ghost"
                        size="sm"
                        className="h-7 w-7 p-0 text-default-secondary"
                        aria-label={
                          (subject.is_baseline
                            ? t_i18n("Clear the baseline")
                            : t_i18n("Set as baseline")) + ` ${subject.name}`
                        }
                        aria-pressed={!!subject.is_baseline}
                        disabled={setBaseline.isPending || aiOff}
                        onClick={() => handleBaseline(subject)}
                      >
                        <Icon name="star" className="h-3.5 w-3.5" />
                      </Button>
                    </Tip>
                  )}
                  {canManage && editing && (
                    <Tip content={t_i18n("Remove from the evaluation")}>
                      <Button
                        variant="ghost"
                        size="sm"
                        className="h-7 w-7 p-0 text-default-secondary hover:text-feedback-error-primary transition-all"
                        aria-label={
                          t_i18n("Remove from the evaluation") +
                          ` ${subject.name}`
                        }
                        disabled={removeBareModel.isPending || aiOff}
                        onClick={() => handleRemove(subject)}
                      >
                        <Icon name="x" className="h-3.5 w-3.5" />
                      </Button>
                    </Tip>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}

        {canManage && editing && (
          <div className="space-y-2 rounded-sm border border-elevation-subtle-soft p-3">
            <div>
              <Label htmlFor={ids.kind} className={HEADING}>
                {t_i18n("Kind")}
              </Label>
              <Select
                value={kind}
                onValueChange={(value) => setKind(value as ExternalKind)}
              >
                <SelectTrigger id={ids.kind} aria-label={t_i18n("Kind")}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="bare_model">
                    {t_i18n("Bare model")}
                  </SelectItem>
                  <SelectItem value="imported_answers">
                    {t_i18n("Imported answers")}
                  </SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div>
              <Label htmlFor={ids.name} className={HEADING}>
                {t_i18n("Name")}
              </Label>
              <Input
                id={ids.name}
                aria-label={
                  bare
                    ? t_i18n("Bare model name")
                    : t_i18n("Imported answers name")
                }
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder={
                  bare
                    ? t_i18n("e.g. GPT, as people use it")
                    : t_i18n("e.g. ChatGPT app")
                }
                maxLength={200}
              />
            </div>
            {bare && (
              <>
                <div>
                  <Label htmlFor={ids.systemPrompt} className={HEADING}>
                    {t_i18n("System prompt")}
                    <InfoTip
                      content={t_i18n(
                        "Optional. Left empty, the model receives the entry alone, as in a chat window.",
                      )}
                      label={t_i18n("What the system prompt changes")}
                    />
                  </Label>
                  <Textarea
                    id={ids.systemPrompt}
                    aria-label={t_i18n("System prompt")}
                    value={systemPrompt}
                    onChange={(e) => setSystemPrompt(e.target.value)}
                    minRows={2}
                  />
                </div>
                <div>
                  <Label htmlFor={ids.temperature} className={HEADING}>
                    {t_i18n("Temperature")}
                    <InfoTip
                      content={t_i18n(
                        "Optional, from 0 to 2. Left empty, the vendors' default, 1.",
                      )}
                      label={t_i18n("Which temperature the model runs at")}
                    />
                  </Label>
                  <Input
                    id={ids.temperature}
                    aria-label={t_i18n("Temperature")}
                    aria-invalid={!temperatureValid}
                    type="number"
                    min={0}
                    max={2}
                    step={0.1}
                    value={temperature}
                    onChange={(e) => setTemperature(e.target.value)}
                    placeholder="1"
                  />
                </div>
                <div className="flex items-center justify-between gap-3">
                  <Label htmlFor={ids.jsonOutput} className={HEADING}>
                    {t_i18n("JSON output")}
                    <InfoTip
                      content={t_i18n(
                        "Asks the provider for a JSON object, through its JSON mode where it has one, and scores the JSON in the answer, without a code fence or text around it, as for an agent whose output format is JSON. Off, the answer is scored as the model wrote it.",
                      )}
                      label={t_i18n("What JSON output changes")}
                    />
                  </Label>
                  <Switch
                    id={ids.jsonOutput}
                    aria-label={t_i18n("JSON output")}
                    checked={jsonOutput}
                    onCheckedChange={setJsonOutput}
                  />
                </div>
              </>
            )}
            <div className="flex justify-end">
              <Button size="sm" disabled={!canAdd || aiOff} onClick={handleAdd}>
                <Icon name="plus" className="h-3.5 w-3.5" />
                {bare
                  ? t_i18n("Add bare model")
                  : t_i18n("Add imported answers")}
              </Button>
            </div>
          </div>
        )}
      </CardContent>
      {importing && (
        <ImportAnswersDialog
          evaluationId={evaluationId}
          subject={importing}
          open
          onOpenChange={(open) => {
            if (!open) setImporting(null);
          }}
        />
      )}
    </Card>
  );
}
