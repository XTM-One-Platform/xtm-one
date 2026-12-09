import { launchKey } from "@/lib/evaluation-leaderboard";
import type { EvaluationLaunchPage, EvaluationRun } from "@/types";

/**
 * `GET /evaluations/{id}/launches` as the server answers it for these runs: one
 * launch per `launchKey`, newest first by its latest run, each run list newest first.
 */
export function launchPageOf(runs: readonly EvaluationRun[]): EvaluationLaunchPage {
  const byKey = new Map<string, EvaluationRun[]>();
  const newestFirst = [...runs].sort((a, b) => (b.created_at ?? "").localeCompare(a.created_at ?? ""));
  for (const run of newestFirst) {
    const key = launchKey(run);
    byKey.set(key, [...(byKey.get(key) ?? []), run]);
  }
  const launches = [...byKey].map(([key, launchRuns]) => ({ key, runs: launchRuns, run_count: launchRuns.length }));
  return { launches, total: launches.length };
}
