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
 * New training job: the data (a dataset, its held-out share and seed; for DPO
 * the evaluation run whose weak answers are the rejected side), the model and
 * adapter, the hyper-parameters, and the runner. The split is frozen when the
 * job is saved (`dev-docs/training.md` > Data). With held-out entries, an
 * evaluation of the dataset can score them after training, answered by the
 * trained model and by its base (`dev-docs/training.md` > Held-out scoring).
 *
 * A dataset built from agent traces trains an SFT job on whole agent runs
 * (`dev-docs/training.md` > Trajectories): the form says so, and offers no
 * held-out scoring, which asks the bare model without the agent's tools.
 */
import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Spinner, Textarea } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Dialog, DialogBody, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SearchableSelect, type SelectOption } from "@/components/ui/searchable-select";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { useToast } from "@/components/ui/toast";
import { useDatasets } from "@/hooks/api/useDatasetApi";
import { useSearchRuns } from "@/hooks/api/useEvaluationApi";
import {
  useCreateTrainingJob,
  useDatasetTrajectories,
  useTrainerRunners,
  useTrainingEvaluations,
} from "@/hooks/api/useTrainingApi";
import { useFormatter } from "@/i18n";
import { formatShortDateTime } from "@/lib/utils";
import { HELD_OUT_VERDICT_LABEL } from "@/lib/evaluation-training";
import type { TrainingAdapter, TrainingMethod, TrainingPriority } from "@/types";
import { PLAN_ACCEPTANCE_OPTIONS, PLAN_PRIORITIES, PLAN_PRIORITY_LABEL, plannedStartIso, type PlanAcceptanceOption } from "./plan";

/** The hyper-parameter labels the form shows. @i18n-keys */
const FIELD_LABELS = {
  learning_rate: "Learning rate",
  num_train_epochs: "Epochs",
  per_device_train_batch_size: "Batch size per device",
  gradient_accumulation_steps: "Gradient accumulation",
  max_seq_length: "Max sequence length",
  lora_r: "LoRA rank",
  lora_alpha: "LoRA alpha",
  lora_dropout: "LoRA dropout",
  warmup_ratio: "Warmup ratio",
  eval_steps: "Evaluate every (steps)",
  dpo_beta: "DPO beta",
} as const;
type FieldKey = keyof typeof FIELD_LABELS;

/** The hyper-parameters the form shows, in order, with the platform's defaults (`config.py`). */
const FIELDS: { key: FieldKey; step: string; dpoOnly?: boolean }[] = [
  { key: "learning_rate", step: "any" },
  { key: "num_train_epochs", step: "any" },
  { key: "per_device_train_batch_size", step: "1" },
  { key: "gradient_accumulation_steps", step: "1" },
  { key: "max_seq_length", step: "1" },
  { key: "lora_r", step: "1" },
  { key: "lora_alpha", step: "1" },
  { key: "lora_dropout", step: "any" },
  { key: "warmup_ratio", step: "any" },
  { key: "eval_steps", step: "1" },
  { key: "dpo_beta", step: "any", dpoOnly: true },
];
const DEFAULTS: Record<string, string> = {
  learning_rate: "0.0002",
  num_train_epochs: "3",
  per_device_train_batch_size: "2",
  gradient_accumulation_steps: "8",
  max_seq_length: "4096",
  lora_r: "16",
  lora_alpha: "32",
  lora_dropout: "0.05",
  warmup_ratio: "0.03",
  eval_steps: "50",
  dpo_beta: "0.1",
};

/** A comma- or space-separated list of names; null when there is none. */
function names(raw: string): string[] | null {
  const list = raw.split(/[\s,]+/).filter(Boolean);
  return list.length ? list : null;
}

export function NewTrainingJobDialog({
  open,
  onOpenChange,
  initialDatasetId,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The dataset the form opens on (one just built from traces); read when the dialog mounts. */
  initialDatasetId?: string | null;
}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const navigate = useNavigate();
  const create = useCreateTrainingJob();
  const { data: datasets } = useDatasets();
  const { data: runners } = useTrainerRunners();

  const [name, setName] = useState("");
  const [method, setMethod] = useState<TrainingMethod>("sft");
  const [baseModel, setBaseModel] = useState("");
  const [adapter, setAdapter] = useState<TrainingAdapter>("lora");
  const [datasetId, setDatasetId] = useState(initialDatasetId ?? "");
  const [evalPercent, setEvalPercent] = useState("10");
  const [seed, setSeed] = useState("42");
  const [systemPrompt, setSystemPrompt] = useState("");
  const [runId, setRunId] = useState("");
  const [maxScore, setMaxScore] = useState("50");
  const [runnerId, setRunnerId] = useState("");
  const [hp, setHp] = useState<Record<string, string>>(DEFAULTS);
  const [targetModules, setTargetModules] = useState("");
  const [targetParameters, setTargetParameters] = useState("");
  const [trustRemoteCode, setTrustRemoteCode] = useState(false);
  const [scoreHeldOut, setScoreHeldOut] = useState(false);
  const [evaluationId, setEvaluationId] = useState("");
  // The plan (dev-docs/training.md > Planning board).
  const [objective, setObjective] = useState("");
  const [priority, setPriority] = useState<TrainingPriority>("normal");
  const [plannedStart, setPlannedStart] = useState("");
  const [acceptance, setAcceptance] = useState<PlanAcceptanceOption>("any");

  const dataset = datasets?.find((d) => d.id === datasetId);
  const runs = useSearchRuns({ dataset_version: null, limit: 200 }, open && method === "dpo");
  const evaluations = useTrainingEvaluations(open ? datasetId : null);
  // A DPO job trains on an answer and its rejected twin, never on a run.
  const agentRuns = useDatasetTrajectories(open && method === "sft" ? datasetId : null).data;
  const trainsOnRuns = method === "sft" && (agentRuns?.trajectories ?? 0) > 0;
  const holdsOut = (Number(evalPercent) || 0) > 0;
  const scoring = scoreHeldOut && holdsOut && !trainsOnRuns;

  const datasetOptions: SelectOption[] = useMemo(
    () => (datasets ?? []).map((d) => ({ value: d.id, label: d.name, description: d.family ?? undefined })),
    [datasets],
  );
  const runnerOptions: SelectOption[] = useMemo(
    () =>
      (runners ?? []).map((r) => ({
        value: r.runner_id,
        label: r.runner_name,
        description: [r.runner_online ? t_i18n("Online") : t_i18n("Offline"), r.installed_version ?? t_i18n("No trainer")].join(" · "),
      })),
    [runners, t_i18n],
  );
  const runOptions: SelectOption[] = useMemo(
    () =>
      (runs.data?.runs ?? [])
        .filter((r) => r.status === "completed")
        .map((r) => ({
          value: r.id,
          label: `${r.model_id} · ${formatShortDateTime(r.created_at)}`,
          description: r.quality_score != null ? t_i18n("Quality {score}", { score: Math.round(r.quality_score) }) : undefined,
          keywords: [r.id],
        })),
    [runs.data, t_i18n],
  );
  const evaluationOptions: SelectOption[] = useMemo(
    () => (evaluations.data ?? []).map((e) => ({ value: e.id, label: e.name, description: e.family ?? undefined })),
    [evaluations.data],
  );
  const chooseDataset = (id: string) => {
    setDatasetId(id);
    // An evaluation scores one dataset's entries: another dataset, another choice.
    setEvaluationId("");
  };
  const toggleScoring = (on: boolean) => {
    setScoreHeldOut(on);
    if (on && !evaluationId && evaluationOptions.length) setEvaluationId(evaluationOptions[0].value);
  };

  const submit = () => {
    // The job page cannot change the runner of a draft: it is chosen here.
    if (!name.trim() || !baseModel.trim() || !datasetId || !runnerId) {
      toast({ title: t_i18n("Name, base model, dataset and runner are required"), variant: "error" });
      return;
    }
    if (scoring && !evaluationId) {
      toast({ title: t_i18n("Choose the evaluation that scores the held-out entries"), variant: "error" });
      return;
    }
    const hyperparameters: Record<string, number> = {};
    for (const field of FIELDS) {
      if (field.dpoOnly && method !== "dpo") continue;
      const value = Number(hp[field.key]);
      if (hp[field.key] !== "" && Number.isFinite(value)) hyperparameters[field.key] = value;
    }
    create.mutate(
      {
        name: name.trim(),
        method,
        base_model: baseModel.trim(),
        adapter,
        dataset_id: datasetId,
        eval_ratio: Math.min(50, Math.max(0, Number(evalPercent) || 0)) / 100,
        split_seed: Number(seed) || 0,
        system_prompt: systemPrompt.trim() || null,
        source_run_id: method === "dpo" ? runId || null : null,
        dpo_max_score: method === "dpo" ? Number(maxScore) : null,
        runner_id: runnerId,
        hyperparameters,
        lora_target_modules: names(targetModules) ?? "all-linear",
        lora_target_parameters: names(targetParameters),
        trust_remote_code: trustRemoteCode,
        evaluation_id: scoring ? evaluationId : null,
        objective: objective.trim() || null,
        priority,
        planned_start_at: plannedStartIso(plannedStart),
        acceptance_verdict: acceptance === "any" ? null : acceptance,
      },
      {
        onSuccess: (job) => {
          toast({ title: t_i18n("Training job created"), variant: "success" });
          onOpenChange(false);
          navigate(`/evaluations/training/jobs/${job.id}`);
        },
        onError: (error) =>
          toast({ title: error instanceof Error ? error.message : t_i18n("The job could not be created."), variant: "error" }),
      },
    );
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>{t_i18n("New training job")}</DialogTitle>
        </DialogHeader>
        <DialogBody className="space-y-4">
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5 sm:col-span-2">
              <Label htmlFor="training-name">{t_i18n("Name")}</Label>
              <Input id="training-name" aria-label={t_i18n("Name")} value={name} onChange={(e) => setName(e.target.value)} placeholder={t_i18n("STIX extraction - Qwen3 8B LoRA")} />
            </div>
            <div className="space-y-1.5">
              <Label>{t_i18n("Method")}</Label>
              <Select value={method} onValueChange={(v) => setMethod(v as TrainingMethod)}>
                <SelectTrigger className="w-full" aria-label={t_i18n("Method")}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="sft">{t_i18n("SFT: learn the expected answers")}</SelectItem>
                  <SelectItem value="dpo">{t_i18n("DPO: prefer the expected answer to a weak one")}</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1.5">
              <Label>{t_i18n("Adapter")}</Label>
              <Select value={adapter} onValueChange={(v) => setAdapter(v as TrainingAdapter)}>
                <SelectTrigger className="w-full" aria-label={t_i18n("Adapter")}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="lora">{t_i18n("LoRA (bf16 base)")}</SelectItem>
                  <SelectItem value="qlora">{t_i18n("QLoRA (4-bit base)")}</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1.5 sm:col-span-2">
              <Label htmlFor="training-base-model">{t_i18n("Base model (Hugging Face id)")}</Label>
              <Input id="training-base-model" aria-label={t_i18n("Base model (Hugging Face id)")} value={baseModel} onChange={(e) => setBaseModel(e.target.value)} placeholder="Qwen/Qwen3-8B" className="font-mono" />
            </div>
            <div className="space-y-1.5 sm:col-span-2">
              <Label>{t_i18n("Dataset")}</Label>
              <SearchableSelect
                aria-label={t_i18n("Dataset")}
                options={datasetOptions}
                value={datasetId}
                onValueChange={chooseDataset}
                placeholder={t_i18n("Choose a dataset")}
                className="w-full"
              />
              {dataset && (
                <p className="content-compact text-default-secondary">
                  {t_i18n("Trains on the dataset's current version; {percent}% of its entries are held out for the evaluation.", { percent: evalPercent || "0" })}
                </p>
              )}
              {trainsOnRuns && agentRuns && (
                <p className="content-compact text-default-secondary">
                  {t_i18n(
                    "{entries, plural, one {# entry} other {# entries}}, {runs, number} with an agent run: the job trains on whole conversations, tool calls included ({turns, plural, one {# assistant turn} other {# assistant turns}}, {calls, plural, one {# tool call} other {# tool calls}}).",
                    {
                      runs: agentRuns.trajectories,
                      entries: agentRuns.entries,
                      turns: agentRuns.assistant_turns,
                      calls: agentRuns.tool_calls,
                    },
                  )}{" "}
                  {t_i18n("The longest run is {characters, number} characters.", { characters: agentRuns.longest_characters })}{" "}
                  {t_i18n("A run longer than the max sequence length, counted in tokens, is cut there.")}
                </p>
              )}
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="training-eval">{t_i18n("Held out (%)")}</Label>
              <Input id="training-eval" aria-label={t_i18n("Held out (%)")} type="number" min={0} max={50} value={evalPercent} onChange={(e) => setEvalPercent(e.target.value)} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="training-seed">{t_i18n("Split seed")}</Label>
              <Input id="training-seed" aria-label={t_i18n("Split seed")} type="number" min={0} value={seed} onChange={(e) => setSeed(e.target.value)} />
            </div>
            {dataset && holdsOut && trainsOnRuns && (
              <p className="content-compact text-default-secondary sm:col-span-2">
                {t_i18n(
                  "The held-out runs give the evaluation loss. They are not scored after training: that step asks the bare model, without the agent's tools.",
                )}
              </p>
            )}
            {dataset && holdsOut && !trainsOnRuns && (
              <div className="space-y-2 sm:col-span-2">
                <div className="flex items-start justify-between gap-4">
                  <div className="space-y-0.5">
                    <Label htmlFor="training-score-held-out">{t_i18n("Evaluate the trained model after training")}</Label>
                    <p className="content-compact text-default-secondary">
                      {t_i18n("The trained model and its base answer the held-out entries; an evaluation of the dataset scores both, so the job shows whether training helped.")}
                    </p>
                  </div>
                  <Switch
                    id="training-score-held-out"
                    aria-label={t_i18n("Evaluate the trained model after training")}
                    checked={scoreHeldOut}
                    onCheckedChange={toggleScoring}
                  />
                </div>
                {scoreHeldOut && (
                  evaluations.isSuccess && !evaluationOptions.length ? (
                    <p className="content-compact text-default-secondary">
                      {t_i18n("No evaluation scores this dataset yet: create one first.")}
                    </p>
                  ) : (
                    <SearchableSelect
                      aria-label={t_i18n("Evaluation")}
                      options={evaluationOptions}
                      value={evaluationId}
                      onValueChange={setEvaluationId}
                      placeholder={evaluations.isLoading ? t_i18n("Loading") : t_i18n("Choose an evaluation")}
                      className="w-full"
                    />
                  )
                )}
              </div>
            )}
            {method === "dpo" && (
              <>
                <div className="space-y-1.5">
                  <Label>{t_i18n("Evaluation run (rejected answers)")}</Label>
                  <SearchableSelect
                    aria-label={t_i18n("Evaluation run (rejected answers)")}
                    options={runOptions}
                    value={runId}
                    onValueChange={setRunId}
                    placeholder={runs.isLoading ? t_i18n("Loading") : t_i18n("Choose a run")}
                    className="w-full"
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="training-max-score">{t_i18n("Rejected at or below score")}</Label>
                  <Input id="training-max-score" aria-label={t_i18n("Rejected at or below score")} type="number" min={0} max={100} value={maxScore} onChange={(e) => setMaxScore(e.target.value)} />
                </div>
              </>
            )}
            <div className="space-y-1.5 sm:col-span-2">
              <Label htmlFor="training-system">{t_i18n("System prompt (optional)")}</Label>
              <Textarea
                id="training-system"
                aria-label={t_i18n("System prompt (optional)")}
                rows={3}
                value={systemPrompt}
                onChange={(e) => setSystemPrompt(e.target.value)}
              />
              {trainsOnRuns && (
                <p className="content-compact text-default-secondary">
                  {t_i18n("An agent run keeps the agent's own system prompt: this one applies to the entries without a run.")}
                </p>
              )}
            </div>
          </div>
          <fieldset className="space-y-2">
            <legend className="content-compact font-semibold text-default-primary">{t_i18n("Hyper-parameters")}</legend>
            <div className="grid gap-3 sm:grid-cols-3">
              {FIELDS.filter((f) => !f.dpoOnly || method === "dpo").map((field) => (
                <div key={field.key} className="space-y-1">
                  <Label htmlFor={`training-hp-${field.key}`}>{t_i18n(FIELD_LABELS[field.key])}</Label>
                  <Input
                    id={`training-hp-${field.key}`}
                    aria-label={t_i18n(FIELD_LABELS[field.key])}
                    type="number"
                    step={field.step}
                    value={hp[field.key] ?? ""}
                    onChange={(e) => setHp((prev) => ({ ...prev, [field.key]: e.target.value }))}
                  />
                </div>
              ))}
            </div>
          </fieldset>
          <fieldset className="space-y-2">
            <legend className="content-compact font-semibold text-default-primary">{t_i18n("Model")}</legend>
            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1">
                <Label htmlFor="training-target-modules">{t_i18n("Target modules")}</Label>
                <Input
                  id="training-target-modules"
                  aria-label={t_i18n("Target modules")}
                  value={targetModules}
                  onChange={(e) => setTargetModules(e.target.value)}
                  placeholder="all-linear"
                  className="font-mono"
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="training-target-parameters">{t_i18n("Expert weights (MoE, optional)")}</Label>
                <Input
                  id="training-target-parameters"
                  aria-label={t_i18n("Expert weights (MoE, optional)")}
                  value={targetParameters}
                  onChange={(e) => setTargetParameters(e.target.value)}
                  placeholder="mlp.experts.gate_up_proj, mlp.experts.down_proj"
                  className="font-mono"
                />
              </div>
            </div>
            <p className="content-compact text-default-secondary">
              {t_i18n("Names separated by commas. A mixture-of-experts model keeps its experts frozen unless their weights are named here; the adapter then needs vLLM's MoE LoRA format to be served.")}
            </p>
            <div className="flex items-start justify-between gap-4 pt-1">
              <div className="space-y-0.5">
                <Label htmlFor="training-trust-remote-code">{t_i18n("Run the model repository's code")}</Label>
                <p className="content-compact text-default-secondary">
                  {t_i18n("Some models ship their tokenizer or architecture as Python code in their repository. It runs inside the trainer container on the runner: allow it only for a repository you trust.")}
                </p>
              </div>
              <Switch
                id="training-trust-remote-code"
                aria-label={t_i18n("Run the model repository's code")}
                checked={trustRemoteCode}
                onCheckedChange={setTrustRemoteCode}
              />
            </div>
          </fieldset>
          <div className="space-y-1.5">
            <Label>{t_i18n("Runner")}</Label>
            <SearchableSelect
              aria-label={t_i18n("Runner")}
              options={runnerOptions}
              value={runnerId}
              onValueChange={setRunnerId}
              placeholder={t_i18n("Choose the GPU runner")}
              className="w-full"
            />
          </div>
          <fieldset className="space-y-2">
            <legend className="content-compact font-semibold text-default-primary">{t_i18n("Plan")}</legend>
            <div className="grid gap-3 sm:grid-cols-3">
              <div className="space-y-1.5 sm:col-span-3">
                <Label htmlFor="training-objective">{t_i18n("Objective (optional)")}</Label>
                <Textarea
                  id="training-objective"
                  aria-label={t_i18n("Objective (optional)")}
                  rows={2}
                  value={objective}
                  onChange={(e) => setObjective(e.target.value)}
                  placeholder={t_i18n("What the training must achieve, read by whoever delivers it")}
                />
              </div>
              <div className="space-y-1.5">
                <Label>{t_i18n("Priority")}</Label>
                <Select value={priority} onValueChange={(v) => setPriority(v as TrainingPriority)}>
                  <SelectTrigger className="w-full" aria-label={t_i18n("Priority")}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {PLAN_PRIORITIES.map((p) => (
                      <SelectItem key={p} value={p}>
                        {t_i18n(PLAN_PRIORITY_LABEL[p])}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="training-planned-start">{t_i18n("Planned start (optional)")}</Label>
                <Input
                  id="training-planned-start"
                  aria-label={t_i18n("Planned start (optional)")}
                  type="datetime-local"
                  value={plannedStart}
                  onChange={(e) => setPlannedStart(e.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <Label>{t_i18n("Delivered when")}</Label>
                <Select value={acceptance} onValueChange={(v) => setAcceptance(v as PlanAcceptanceOption)}>
                  <SelectTrigger className="w-full" aria-label={t_i18n("Delivered when")}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {PLAN_ACCEPTANCE_OPTIONS.map((option) => (
                      <SelectItem key={option} value={option}>
                        {option === "any"
                          ? t_i18n("The training completes")
                          : t_i18n("Held-out verdict at least: {verdict}", { verdict: t_i18n(HELD_OUT_VERDICT_LABEL[option]) })}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            </div>
            <p className="content-compact text-default-secondary">
              {t_i18n("The planning board shows the job with its plan; at its planned start, the training_job.due event wakes the agents and flows that deliver the board.")}
            </p>
          </fieldset>
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            {t_i18n("Cancel")}
          </Button>
          <Button onClick={submit} disabled={create.isPending} aria-busy={create.isPending || undefined}>
            {create.isPending && <Spinner size="sm" tone="inherit" label={t_i18n("Loading...")} />}
            {t_i18n("Create")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
