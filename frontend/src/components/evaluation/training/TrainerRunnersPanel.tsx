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
 * The trainer on each runner: the version installed against the one this
 * platform ships, the GPUs it sees, and Check / Install / Update / Roll back /
 * auto-update. The runner refuses an update while a job runs and keeps the
 * replaced version for rollback (`dev-docs/training.md` > Trainer package).
 */
import { Link } from "react-router-dom";
import { Icon, Spinner } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { EmptyState } from "@/components/ui/empty-state";
import { Switch } from "@/components/ui/switch";
import { useToast } from "@/components/ui/toast";
import { Tip } from "@/components/ui/tooltip";
import { glyph } from "@/components/evaluation/training/glyph";
import {
  useInspectTrainer,
  useInstallTrainer,
  useRollbackTrainer,
  useSetTrainerAutoUpdate,
  useTrainerRunners,
} from "@/hooks/api/useTrainingApi";
import { useFormatter } from "@/i18n";
import type { TrainerComponent, TrainerState } from "@/types";

const SERVER_GLYPH = glyph("server");

const STATE_VARIANT: Record<TrainerState, "default" | "secondary" | "success" | "warning" | "destructive" | "cyan"> = {
  unknown: "secondary",
  no_docker: "destructive",
  not_installed: "secondary",
  installing: "cyan",
  failed: "destructive",
  update_available: "warning",
  below_minimum: "destructive",
  up_to_date: "success",
};

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

function gpuSummary(component: TrainerComponent): string {
  if (!component.gpus.length) return "—";
  const names = new Map<string, number>();
  for (const gpu of component.gpus) names.set(gpu.name ?? "GPU", (names.get(gpu.name ?? "GPU") ?? 0) + 1);
  return [...names.entries()].map(([name, count]) => (count > 1 ? `${count}× ${name}` : name)).join(", ");
}

export function TrainerRunnersPanel() {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const { data: runners, isLoading } = useTrainerRunners();
  const inspect = useInspectTrainer();
  const install = useInstallTrainer();
  const rollback = useRollbackTrainer();
  const autoUpdate = useSetTrainerAutoUpdate();

  const stateLabel: Record<TrainerState, string> = {
    unknown: t_i18n("Not checked yet"),
    no_docker: t_i18n("No Docker"),
    not_installed: t_i18n("Not installed"),
    installing: t_i18n("Installing"),
    failed: t_i18n("Install failed"),
    update_available: t_i18n("Update available"),
    below_minimum: t_i18n("Below minimum version"),
    up_to_date: t_i18n("Up to date"),
  };

  const run = (action: typeof inspect, runnerId: string, done: string) =>
    action.mutate(runnerId, {
      onSuccess: () => toast({ title: done, variant: "success" }),
      onError: (error) => toast({ title: errorMessage(error, t_i18n("The runner did not take the command.")), variant: "error" }),
    });

  if (isLoading) {
    return (
      <div className="flex justify-center py-10">
        <Spinner size="md" label={t_i18n("Loading")} />
      </div>
    );
  }
  if (!runners?.length) {
    return (
      <EmptyState
        icon={SERVER_GLYPH}
        title={t_i18n("No runner enrolled")}
        description={t_i18n("Enroll a headless runner on the GPU machine (a DGX, a workstation, a Kubernetes node), then enable its Fine-tuning capability.")}
      />
    );
  }

  const expected = runners[0].expected;
  return (
    <div className="space-y-4">
      <p className="content-compact text-default-secondary">
        {t_i18n("This platform ships trainer {version} ({image}). Runners below {minimum} cannot start a job.", {
          version: expected.version || "—",
          image: expected.image,
          minimum: expected.min_version || expected.version || "—",
        })}
      </p>
      <div className="grid gap-3">
        {runners.map((component) => {
          const busy = !!component.running_job_id;
          const canInstall =
            component.runner_online &&
            component.has_training_capability &&
            !busy &&
            component.state !== "installing" &&
            component.state !== "no_docker" &&
            component.state !== "unknown";
          const installLabel = component.installed_version ? t_i18n("Update") : t_i18n("Install");
          return (
            <Card key={component.runner_id}>
              <CardContent className="flex flex-wrap items-start justify-between gap-4 p-4">
                <div className="min-w-0 space-y-1.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <Icon name="server" size={16} className="text-accent" aria-hidden />
                    <span className="content-base font-semibold text-default-primary">{component.runner_name}</span>
                    <Badge variant={component.runner_online ? "success" : "secondary"}>
                      {component.runner_online ? t_i18n("Online") : t_i18n("Offline")}
                    </Badge>
                    <Badge variant={STATE_VARIANT[component.state]}>
                      {component.state === "installing" && component.installing_version
                        ? t_i18n("Installing {version}", { version: component.installing_version })
                        : stateLabel[component.state]}
                    </Badge>
                    {busy && (
                      <Link to={`/evaluations/training/jobs/${component.running_job_id}`} className="content-compact text-accent underline-offset-2 hover:underline">
                        {t_i18n("Training a job")}
                      </Link>
                    )}
                  </div>
                  <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-0.5 content-compact">
                    <dt className="text-default-secondary">{t_i18n("Installed")}</dt>
                    <dd className="font-mono text-default-primary">{component.installed_version ?? "—"}</dd>
                    <dt className="text-default-secondary">{t_i18n("Kept for rollback")}</dt>
                    <dd className="font-mono text-default-primary">{component.previous_version ?? "—"}</dd>
                    <dt className="text-default-secondary">{t_i18n("GPUs")}</dt>
                    <dd className="text-default-primary">{gpuSummary(component)}</dd>
                    <dt className="text-default-secondary">{t_i18n("Docker")}</dt>
                    <dd className="font-mono text-default-primary">{component.docker_version ?? "—"}</dd>
                  </dl>
                  {!component.has_training_capability && (
                    <p className="content-compact text-feedback-warning-primary">
                      {t_i18n("The Fine-tuning capability is off on this runner: turn it on in XTM One Desktop > this machine.")}
                    </p>
                  )}
                  {component.last_install_error && (
                    <p className="content-compact whitespace-pre-wrap text-feedback-error-primary">{component.last_install_error}</p>
                  )}
                </div>
                <div className="flex flex-col items-end gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      size="sm"
                      variant="outline"
                      className="gap-1.5"
                      disabled={!component.runner_online || !component.has_training_capability || inspect.isPending}
                      onClick={() => run(inspect, component.runner_id, t_i18n("Check sent to the runner"))}
                    >
                      <Icon name="refresh-cw" size={16} aria-hidden /> {t_i18n("Check")}
                    </Button>
                    <Tip content={busy ? t_i18n("A job is running: the update waits for it to end.") : undefined}>
                      <span>
                        <Button
                          size="sm"
                          className="gap-1.5"
                          disabled={!canInstall || component.state === "up_to_date" || install.isPending}
                          onClick={() => run(install, component.runner_id, t_i18n("Install sent to the runner"))}
                        >
                          <Icon name="download" size={16} aria-hidden /> {installLabel}
                        </Button>
                      </span>
                    </Tip>
                    <Button
                      size="sm"
                      variant="outline"
                      className="gap-1.5"
                      disabled={!canInstall || !component.previous_version || rollback.isPending}
                      onClick={() => run(rollback, component.runner_id, t_i18n("Rollback sent to the runner; automatic updates are off for it"))}
                    >
                      <Icon name="rotate-ccw" size={16} aria-hidden /> {t_i18n("Roll back")}
                    </Button>
                  </div>
                  <label className="flex items-center gap-2 content-compact text-default-secondary">
                    <Switch
                      checked={component.auto_update}
                      onCheckedChange={(checked) => autoUpdate.mutate({ runnerId: component.runner_id, autoUpdate: checked })}
                      aria-label={t_i18n("Update automatically between jobs")}
                    />
                    {t_i18n("Update automatically between jobs")}
                  </label>
                </div>
              </CardContent>
            </Card>
          );
        })}
      </div>
    </div>
  );
}
