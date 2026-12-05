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
 * Dataset from agent traces: the evaluation runs to read, the score a result
 * needs, the evaluations whose entries are kept apart, and what the build
 * would write (`dev-docs/training.md` > Trajectories).
 *
 * The preview is the server's: it reads the trace of every result it keeps,
 * so each figure here is one the build produces. A result left out says why.
 */
import { useMemo, useState } from "react";
import { Spinner, Textarea } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { Dialog, DialogBody, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { InfoLabel } from "@/components/ui/info-tip";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { MultiSelect } from "@/components/ui/multi-select";
import { SearchableSelect, type SelectOption } from "@/components/ui/searchable-select";
import { useToast } from "@/components/ui/toast";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useEvaluations, useSearchRuns } from "@/hooks/api/useEvaluationApi";
import { useCreateTrajectoryDataset, useTrajectoryPreview } from "@/hooks/api/useTrainingApi";
import { useDebounce } from "@/hooks/useDebounce";
import { useFormatter } from "@/i18n";
import { metricDisplayName } from "@/lib/constants";
import { formatScore, givesTrajectories, trajectorySkipHint, trajectorySkipLabel } from "@/lib/evaluation-training";
import { formatShortDateTime } from "@/lib/utils";
import type { TrajectoryCandidate, TrajectoryPreview, TrajectorySelectionRequest } from "@/types";

/** The metric picker's value for the judge's score (`metric_key: null`). */
const JUDGE = "__judge__";
/** How long the form rests before the server is asked again: a preview reads traces. */
const PREVIEW_DEBOUNCE_MS = 400;

/** The preview's column headers and its filter, translated by the table. @i18n-keys */
const PREVIEW_HEADERS = {
  entry: "Entry",
  score: "Score",
  turns: "Turns",
  calls: "Tool calls",
  tools: "Tools",
  status: "Status",
} as const;

type Translate = (id: string, values?: Record<string, string | number>) => string;

/** Why a result gives no trajectory; a reason this build does not know reads as sent. */
function reasonText(reason: string, t_i18n: Translate): string {
  const label = trajectorySkipLabel(reason);
  return label ? t_i18n(label) : reason;
}

/** "Kept", or why the result gives no trajectory. */
function statusText(row: TrajectoryCandidate, t_i18n: Translate): string {
  return row.skipped ? reasonText(row.skipped, t_i18n) : t_i18n("Kept");
}

function previewColumns(t_i18n: Translate): DataTableColumn<TrajectoryCandidate>[] {
  const entryText = (row: TrajectoryCandidate) => row.entry_description?.trim() || row.prompt_excerpt;
  const who = (row: TrajectoryCandidate) => [row.agent_name, row.model].filter(Boolean).join(" · ");
  const tools = (row: TrajectoryCandidate) => (row.tool_names ?? []).join(", ");
  return [
    {
      key: "entry",
      header: PREVIEW_HEADERS.entry,
      sortValue: entryText,
      csv: entryText,
      cell: (row) => (
        <>
          <TruncatedText text={entryText(row)} className="content-compact font-medium" />
          <TruncatedText text={who(row)} className="content-caption text-default-secondary" />
        </>
      ),
    },
    {
      key: "score",
      header: PREVIEW_HEADERS.score,
      align: "right",
      width: 84,
      hideable: true,
      sortValue: (row) => row.score,
      csv: (row) => row.score,
      cell: (row) => formatScore(row.score),
    },
    {
      key: "turns",
      header: PREVIEW_HEADERS.turns,
      hint: t_i18n("How many times the model answered in the run: each one is a turn the trained model learns to write."),
      align: "right",
      width: 104,
      hideable: true,
      sortValue: (row) => row.assistant_turns,
      csv: (row) => row.assistant_turns,
      cell: (row) => row.assistant_turns ?? "—",
    },
    {
      key: "calls",
      header: PREVIEW_HEADERS.calls,
      align: "right",
      width: 132,
      hideable: true,
      sortValue: (row) => row.tool_calls,
      csv: (row) => row.tool_calls,
      cell: (row) => row.tool_calls ?? "—",
    },
    {
      key: "tools",
      header: PREVIEW_HEADERS.tools,
      width: 170,
      hideable: true,
      sortValue: tools,
      csv: tools,
      cell: (row) => tools(row) || "—",
    },
    {
      key: "status",
      header: PREVIEW_HEADERS.status,
      width: 190,
      sortValue: (row) => statusText(row, t_i18n),
      csv: (row) => statusText(row, t_i18n),
      cell: (row) => {
        if (!row.skipped) return <Badge variant="success">{t_i18n("Kept")}</Badge>;
        const hint = trajectorySkipHint(row.skipped);
        const badge = (
          <Badge variant="outline" className="max-w-full">
            <span className="truncate">{statusText(row, t_i18n)}</span>
          </Badge>
        );
        return hint ? (
          <InfoLabel className="inline-flex max-w-full" content={t_i18n(hint)}>
            {badge}
          </InfoLabel>
        ) : (
          badge
        );
      },
    },
  ];
}

/** What the build would write: the counts, the reasons, then every result. */
function PreviewPanel({ preview, updating, judgeAsked }: { preview: TrajectoryPreview; updating: boolean; judgeAsked: boolean }) {
  const { t_i18n } = useFormatter();
  const columns = useMemo(() => previewColumns(t_i18n), [t_i18n]);
  const skipped = Object.entries(preview.skipped);
  return (
    <div className="space-y-3" aria-busy={updating || undefined}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="content-base font-semibold text-default-primary">
          {t_i18n(
            "{kept, plural, one {# trajectory} other {# trajectories}} from {results, plural, one {# result} other {# results}}",
            { kept: preview.kept, results: preview.results },
          )}
        </span>
        {updating && <Spinner size="sm" label={t_i18n("Loading")} />}
        {skipped.map(([reason, count]) => (
          <Badge key={reason} variant="outline" className="gap-1.5">
            {reasonText(reason, t_i18n)}
            <span className="tabular-nums">{count}</span>
          </Badge>
        ))}
      </div>
      {preview.kept > 0 && (
        <p className="content-compact text-default-secondary">
          {preview.tool_names.length
            ? t_i18n("Tools called: {tools}.", { tools: preview.tool_names.join(", ") })
            : t_i18n("These runs call no tool.")}{" "}
          {t_i18n("The longest run is {characters, number} characters.", { characters: preview.longest_characters })}
        </p>
      )}
      {judgeAsked && !preview.judge_scored && (
        <p className="content-compact text-feedback-warning-primary">
          {t_i18n("These runs carry no judge score: set the minimum on one of their metrics.")}
        </p>
      )}
      <DataTable
        rows={preview.trajectories}
        columns={columns}
        rowKey={(row) => row.result_id}
        searchFields={(row) => [row.entry_description, row.prompt_excerpt, row.agent_name, row.model, ...(row.tool_names ?? [])]}
        searchPlaceholder={t_i18n("Search entries, agents, models and tools")}
        filters={[{ key: "status", label: PREVIEW_HEADERS.status, values: (row) => [statusText(row, t_i18n)] }]}
        exportName="trajectory-preview"
        storageKey="training-trajectory-preview"
        defaultPageSize={10}
        rowLines={2}
        layout="fixed"
        emptyLabel={t_i18n("These runs hold no result.")}
      />
      {preview.truncated && (
        <p className="content-caption text-default-secondary">
          {t_i18n("Only the first {count, plural, one {# result is} other {# results are}} listed; the counts above cover them all.", {
            count: preview.trajectories.length,
          })}
        </p>
      )}
    </div>
  );
}

export function TrajectoryDatasetDialog({
  open,
  onOpenChange,
  onTrain,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Start a training job on the dataset just built. */
  onTrain: (datasetId: string) => void;
}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const create = useCreateTrajectoryDataset();
  const runs = useSearchRuns({ dataset_version: null, limit: 200 }, open);
  const { data: evaluations } = useEvaluations();

  const [runIds, setRunIds] = useState<string[]>([]);
  const [minScore, setMinScore] = useState("80");
  const [metric, setMetric] = useState(JUDGE);
  const [excludedIds, setExcludedIds] = useState<string[]>([]);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");

  const selection: TrajectorySelectionRequest = useMemo(
    () => ({
      run_ids: [...runIds].sort(),
      min_score: Math.min(100, Math.max(0, Number(minScore) || 0)),
      metric_key: metric === JUDGE ? null : metric,
      excluded_evaluation_ids: [...excludedIds].sort(),
    }),
    [runIds, minScore, metric, excludedIds],
  );
  const asked = useDebounce(selection, PREVIEW_DEBOUNCE_MS);
  const preview = useTrajectoryPreview(asked, open);
  // The answer on screen is the form's: not the last selection's, kept while the next is read.
  const settled = asked === selection && !preview.isFetching && !preview.isPlaceholderData;
  const shown = runIds.length > 0 ? preview.data : undefined;

  const runOptions = useMemo(() => {
    const byId = new Map((evaluations ?? []).map((e) => [e.id, e]));
    return (runs.data?.runs ?? []).filter(givesTrajectories).map((run) => {
      const evaluation = byId.get(run.evaluation_id);
      const agent = evaluation?.agents.find((a) => a.id === run.agent_id)?.name;
      const parts = [
        evaluation?.name ?? t_i18n("Deleted evaluation"),
        agent,
        run.model_id,
        formatShortDateTime(run.created_at),
        run.quality_score != null ? t_i18n("Quality {score}", { score: Math.round(run.quality_score) }) : null,
      ];
      return { value: run.id, label: parts.filter(Boolean).join(" · ") };
    });
  }, [runs.data, evaluations, t_i18n]);
  const evaluationOptions = useMemo(() => (evaluations ?? []).map((e) => ({ value: e.id, label: e.name })), [evaluations]);
  const judgeOption: SelectOption[] = useMemo(() => [{ value: JUDGE, label: t_i18n("Judge score") }], [t_i18n]);
  const metricOptions: SelectOption[] = useMemo(() => {
    const keys = new Set(shown?.metric_keys ?? []);
    // The metric in the form stays a choice while another selection is read.
    if (metric !== JUDGE) keys.add(metric);
    return [...keys].map((key) => ({ value: key, label: metricDisplayName(key, t_i18n), keywords: [key] }));
  }, [shown, metric, t_i18n]);

  const refusal = runIds.length > 0 && preview.isError ? preview.error.message : null;
  const ready = settled && !refusal && (shown?.kept ?? 0) > 0;

  const submit = (train: boolean) => {
    if (!name.trim()) {
      toast({ title: t_i18n("Name the dataset"), variant: "error" });
      return;
    }
    create.mutate(
      { ...selection, name: name.trim(), description: description.trim() || null },
      {
        onSuccess: (created) => {
          toast({
            title: t_i18n("Dataset created with {count, plural, one {# trajectory} other {# trajectories}}", {
              count: created.trajectories,
            }),
            variant: "success",
          });
          setRunIds([]);
          setName("");
          setDescription("");
          onOpenChange(false);
          if (train) onTrain(created.dataset_id);
        },
        onError: (error) =>
          toast({ title: error instanceof Error ? error.message : t_i18n("The dataset could not be created."), variant: "error" }),
      },
    );
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{t_i18n("Dataset from agent traces")}</DialogTitle>
        </DialogHeader>
        <DialogBody className="space-y-4">
          <p className="content-compact text-default-secondary">
            {t_i18n(
              "Each result an agent answered well becomes one training row: the agent's system prompt, the tools it was offered, every tool call, every tool result and its answer. A model trained on these rows learns to work in the agent's place.",
            )}
          </p>
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5 sm:col-span-2">
              <Label htmlFor="trajectory-runs">{t_i18n("Evaluation runs to read")}</Label>
              <MultiSelect
                id="trajectory-runs"
                aria-label={t_i18n("Evaluation runs to read")}
                options={runOptions}
                selected={runIds}
                onChange={setRunIds}
                placeholder={runs.isLoading ? t_i18n("Loading") : t_i18n("Choose the runs of an agent")}
                searchPlaceholder={t_i18n("Search runs...")}
                emptyOptionsLabel={t_i18n("No finished run of an agent yet")}
                noMatchLabel={t_i18n("No match")}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="trajectory-min-score">{t_i18n("Minimum score")}</Label>
              <Input
                id="trajectory-min-score"
                aria-label={t_i18n("Minimum score")}
                type="number"
                min={0}
                max={100}
                value={minScore}
                onChange={(e) => setMinScore(e.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label>{t_i18n("Scored on")}</Label>
              <SearchableSelect
                aria-label={t_i18n("Scored on")}
                options={metricOptions}
                pinned={judgeOption}
                value={metric}
                onValueChange={setMetric}
                className="w-full"
              />
            </div>
            <div className="space-y-1.5 sm:col-span-2">
              <Label htmlFor="trajectory-excluded">{t_i18n("Keep apart the entries of")}</Label>
              <MultiSelect
                id="trajectory-excluded"
                aria-label={t_i18n("Keep apart the entries of")}
                aria-describedby="trajectory-excluded-hint"
                options={evaluationOptions}
                selected={excludedIds}
                onChange={setExcludedIds}
                placeholder={t_i18n("Choose the evaluations that measure the trained model")}
                searchPlaceholder={t_i18n("Search evaluations...")}
                emptyOptionsLabel={t_i18n("No evaluation yet")}
                noMatchLabel={t_i18n("No match")}
              />
              <p id="trajectory-excluded-hint" className="content-compact text-default-secondary">
                {t_i18n(
                  "An entry one of these evaluations scores on is never written, nor the same prompt held by another dataset: what trains a model must not be what measures it.",
                )}
              </p>
            </div>
          </div>
          {runIds.length === 0 ? (
            <p className="content-compact text-default-secondary">{t_i18n("Choose runs to see what the dataset would hold.")}</p>
          ) : refusal ? (
            <p role="alert" className="content-compact text-feedback-error-primary">
              {refusal}
            </p>
          ) : shown ? (
            <PreviewPanel preview={shown} updating={!settled} judgeAsked={metric === JUDGE} />
          ) : (
            <div className="flex justify-center py-6">
              <Spinner size="md" label={t_i18n("Loading")} />
            </div>
          )}
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label htmlFor="trajectory-name">{t_i18n("Dataset name")}</Label>
              <Input
                id="trajectory-name"
                aria-label={t_i18n("Dataset name")}
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder={t_i18n("STIX extraction - agent runs")}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="trajectory-description">{t_i18n("Description (optional)")}</Label>
              <Textarea
                id="trajectory-description"
                aria-label={t_i18n("Description (optional)")}
                rows={1}
                value={description}
                onChange={(e) => setDescription(e.target.value)}
              />
            </div>
          </div>
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            {t_i18n("Cancel")}
          </Button>
          <Button variant="outline" onClick={() => submit(false)} disabled={!ready || create.isPending}>
            {t_i18n("Create the dataset")}
          </Button>
          <Button onClick={() => submit(true)} disabled={!ready || create.isPending} aria-busy={create.isPending || undefined}>
            {create.isPending && <Spinner size="sm" tone="inherit" label={t_i18n("Loading...")} />}
            {t_i18n("Create and train")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
