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
 * Fine-tuning API (#3428): `/evaluation-training`, contract in `dev-docs/training.md`.
 *
 * A queued or running job is polled every 2 seconds (the runner relays its
 * events on the same period); its metrics are read incrementally, from the
 * last row the page holds.
 */
import { useEffect, useRef, useState } from "react";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, getToken, API_BASE, isOutageOverDataOnScreen, type QueryOnScreen } from "@/lib/api";
import { saveBlobAs } from "@/lib/utils";
import type {
  CreateTrainingJobRequest,
  CreateTrajectoryDatasetRequest,
  DatasetTrajectorySummary,
  TrainerComponent,
  TrainingEvaluationOption,
  TrainingJob,
  TrainingMetricRow,
  TrajectoryDatasetCreated,
  TrajectoryPreview,
  TrajectorySelectionRequest,
  TrainingPlan,
  TrainingPlanItem,
  TrainingAcceptanceVerdict,
  TrainingPriority,
} from "@/types";

const BASE = "/evaluation-training";
/** How often a live job, and the trainer list while an install runs, are read. */
const TRAINING_POLL_MS = 2_000;
/** How often a finished job is read while an evaluation scores its held-out answers. */
const SCORING_POLL_MS = 10_000;

export function isLiveTrainingJob(job: Pick<TrainingJob, "status"> | undefined | null): boolean {
  return job?.status === "queued" || job?.status === "running";
}

export function useTrainingJobs() {
  return useQuery<TrainingJob[]>({
    queryKey: ["training-jobs"],
    queryFn: () => api.get(`${BASE}/jobs`),
    refetchInterval: (query) => ((query.state.data ?? []).some(isLiveTrainingJob) ? TRAINING_POLL_MS : false),
  });
}

/** The evaluation scores the held-out answers a finished job sent (#3873). */
function isScoringHeldOut(job: Pick<TrainingJob, "status" | "held_out_scoring"> | undefined | null): boolean {
  return !isLiveTrainingJob(job) && job?.held_out_scoring?.status === "scoring";
}

export function useTrainingJob(id: string) {
  return useQuery<TrainingJob>({
    queryKey: ["training-job", id],
    queryFn: () => api.get(`${BASE}/jobs/${id}`),
    enabled: !!id,
    refetchInterval: (query) =>
      isLiveTrainingJob(query.state.data)
        ? TRAINING_POLL_MS
        : isScoringHeldOut(query.state.data)
          ? SCORING_POLL_MS
          : false,
  });
}

/** The evaluations that score a dataset: where a job's held-out entries can be scored. */
export function useTrainingEvaluations(datasetId: string | null | undefined) {
  return useQuery<TrainingEvaluationOption[]>({
    queryKey: ["training-evaluations", datasetId],
    queryFn: () => api.get(`${BASE}/evaluations?dataset_id=${encodeURIComponent(datasetId ?? "")}`),
    enabled: !!datasetId,
  });
}

/** A selection the server refuses with its reason (runs of two families, a metric that is not a quality one). */
function isRefusedSelection(error: unknown): boolean {
  return (error as { status?: number } | null)?.status === 422;
}

/**
 * What a dataset built from these evaluation runs would hold, and why each
 * other result is left out (`dev-docs/training.md` > Trajectories). The server
 * reads the trace of every result it keeps: the last answer stays on screen
 * while the next one is computed, and a window focus does not ask again. A
 * refused selection is the form's to show (`error`), never the page's fault.
 */
export function useTrajectoryPreview(selection: TrajectorySelectionRequest, enabled = true) {
  return useQuery<TrajectoryPreview>({
    queryKey: ["training-trajectory-preview", selection],
    queryFn: () => api.post(`${BASE}/trajectories/preview`, selection),
    enabled: enabled && selection.run_ids.length > 0,
    placeholderData: keepPreviousData,
    refetchOnWindowFocus: false,
    retry: false,
    throwOnError: (error: Error, query?: QueryOnScreen) =>
      !isRefusedSelection(error) && !isOutageOverDataOnScreen(error, query),
  });
}

/** A new dataset whose entries hold the agent runs the selection keeps. */
export function useCreateTrajectoryDataset() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: CreateTrajectoryDatasetRequest) =>
      api.post<TrajectoryDatasetCreated>(`${BASE}/trajectories/datasets`, body),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["datasets"] }),
  });
}

/** How many of a dataset's entries hold an agent run: what kind of rows a job on it trains on. */
export function useDatasetTrajectories(datasetId: string | null | undefined) {
  return useQuery<DatasetTrajectorySummary>({
    queryKey: ["training-dataset-trajectories", datasetId],
    queryFn: () => api.get(`${BASE}/datasets/${encodeURIComponent(datasetId ?? "")}/trajectories`),
    enabled: !!datasetId,
  });
}

/**
 * Every metric row of a job, read incrementally (`after_id`) while it is live.
 * Rows are only ever appended, so the page keeps what it has and asks for the rest.
 */
export function useTrainingMetrics(id: string, live: boolean): { rows: TrainingMetricRow[]; isLoading: boolean } {
  const [rows, setRows] = useState<TrainingMetricRow[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const lastId = useRef(0);
  useEffect(() => {
    setRows([]);
    setIsLoading(true);
    lastId.current = 0;
  }, [id]);
  useEffect(() => {
    if (!id) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = async () => {
      try {
        // A response is a page (the API caps it): read on until one comes back
        // empty, live or not, so a long finished job shows its whole history.
        for (;;) {
          const fresh = await api.get<TrainingMetricRow[]>(`${BASE}/jobs/${id}/metrics?after_id=${lastId.current}`);
          if (cancelled || !fresh.length) break;
          lastId.current = fresh[fresh.length - 1].id;
          setRows((prev) => prev.concat(fresh));
        }
      } catch {
        // The next read retries; the page keeps what it has.
      } finally {
        if (!cancelled) setIsLoading(false);
      }
      if (!cancelled && live) timer = setTimeout(read, TRAINING_POLL_MS);
    };
    void read();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [id, live]);
  return { rows, isLoading };
}

/** The planning board (dev-docs/training.md > Planning board), read every 2 seconds while a job runs. */
export function useTrainingPlan() {
  return useQuery<TrainingPlan>({
    queryKey: ["training-plan"],
    queryFn: () => api.get(`${BASE}/plan`),
    refetchInterval: (query) =>
      (query.state.data?.items ?? []).some((i) => i.stage === "queued" || i.stage === "training")
        ? TRAINING_POLL_MS
        : (query.state.data?.items ?? []).some((i) => i.stage === "scoring")
          ? SCORING_POLL_MS
          : 30_000,
  });
}

/** One job as a self-contained plan item (what an agent reads). */
export function useTrainingPlanItem(id: string) {
  return useQuery<TrainingPlanItem>({
    queryKey: ["training-plan-item", id],
    queryFn: () => api.get(`${BASE}/jobs/${id}/plan`),
    enabled: !!id,
  });
}

export interface TrainingPlanUpdate {
  objective?: string | null;
  priority?: TrainingPriority;
  planned_start_at?: string | null;
  acceptance_verdict?: TrainingAcceptanceVerdict | null;
  /** A planned (draft) job's runner; null: none. */
  runner_id?: string | null;
}

export function useUpdateTrainingPlan() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...body }: TrainingPlanUpdate & { id: string }) => api.patch<TrainingJob>(`${BASE}/jobs/${id}`, body),
    onSuccess: (_job, { id }) => invalidateJobs(qc, id),
  });
}

export function useDeliverTrainingJob() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, note }: { id: string; note: string }) => api.post<TrainingJob>(`${BASE}/jobs/${id}/deliver`, { note }),
    onSuccess: (_job, { id }) => invalidateJobs(qc, id),
  });
}

function invalidateJobs(qc: ReturnType<typeof useQueryClient>, id?: string) {
  void qc.invalidateQueries({ queryKey: ["training-jobs"] });
  void qc.invalidateQueries({ queryKey: ["training-plan"] });
  if (id) void qc.invalidateQueries({ queryKey: ["training-plan-item", id] });
  if (id) void qc.invalidateQueries({ queryKey: ["training-job", id] });
}

export function useCreateTrainingJob() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: CreateTrainingJobRequest) => api.post<TrainingJob>(`${BASE}/jobs`, body),
    onSuccess: () => invalidateJobs(qc),
  });
}

function useJobAction(action: "start" | "cancel" | "duplicate") {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.post<TrainingJob>(`${BASE}/jobs/${id}/${action}`),
    onSuccess: (_job, id) => invalidateJobs(qc, id),
  });
}

export const useStartTrainingJob = () => useJobAction("start");
export const useCancelTrainingJob = () => useJobAction("cancel");
export const useDuplicateTrainingJob = () => useJobAction("duplicate");

export function useDeleteTrainingJob() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete(`${BASE}/jobs/${id}`),
    onSuccess: () => invalidateJobs(qc),
  });
}

/** Save a split's JSONL, as the runner downloads it. */
export async function downloadTrainingData(job: Pick<TrainingJob, "id" | "name">, split: "train" | "eval") {
  const token = getToken();
  const response = await fetch(`${API_BASE}${BASE}/jobs/${job.id}/data/${split}`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  });
  if (!response.ok) throw new Error(`Download failed (${response.status})`);
  saveBlobAs(await response.blob(), `${job.name.slice(0, 60)}-${split}.jsonl`);
}

export function useTrainerRunners() {
  return useQuery<TrainerComponent[]>({
    queryKey: ["trainer-runners"],
    queryFn: () => api.get(`${BASE}/runners`),
    refetchInterval: (query) =>
      (query.state.data ?? []).some((c) => c.state === "installing" || c.running_job_id) ? TRAINING_POLL_MS : 15_000,
  });
}

function useRunnerAction(action: "inspect" | "install" | "rollback") {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (runnerId: string) => api.post<{ command_id: string }>(`${BASE}/runners/${runnerId}/${action}`),
    onSuccess: () => {
      // The runner answers through its report a moment later.
      void qc.invalidateQueries({ queryKey: ["trainer-runners"] });
      setTimeout(() => void qc.invalidateQueries({ queryKey: ["trainer-runners"] }), 3_000);
    },
  });
}

export const useInspectTrainer = () => useRunnerAction("inspect");
export const useInstallTrainer = () => useRunnerAction("install");
export const useRollbackTrainer = () => useRunnerAction("rollback");

export function useSetTrainerAutoUpdate() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ runnerId, autoUpdate }: { runnerId: string; autoUpdate: boolean }) =>
      api.patch<TrainerComponent>(`${BASE}/runners/${runnerId}`, { auto_update: autoUpdate }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["trainer-runners"] }),
  });
}
