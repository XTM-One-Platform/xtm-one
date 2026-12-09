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

import type { TrainingJob } from "@/types";

/** vLLM's default `--max-lora-rank`: a larger rank must be allowed explicitly. */
const VLLM_DEFAULT_MAX_LORA_RANK = 16;

/**
 * The `vllm serve` command that serves a job's adapter next to its base model.
 *
 * An adapter that trains fused MoE expert weights (`moe_lora_3d`) loads only in
 * vLLM's mixed MoE LoRA format, declared on the adapter itself; a base model
 * trained with its repository's code needs that code to be served too.
 */
export function vllmServeCommand(job: Pick<TrainingJob, "name" | "base_model" | "hyperparameters" | "trust_remote_code" | "artifact">): string {
  const path = job.artifact?.path ?? "";
  const name = job.name.replace(/\W+/g, "-").replace(/^-+|-+$/g, "").toLowerCase();
  const parts = ["vllm serve", job.base_model, "--enable-lora"];
  if (job.trust_remote_code) parts.push("--trust-remote-code");
  const rank = job.hyperparameters?.lora_r;
  if (typeof rank === "number" && rank > VLLM_DEFAULT_MAX_LORA_RANK) parts.push(`--max-lora-rank ${rank}`);
  if (job.artifact?.moe_lora_3d) {
    parts.push("--enable-mixed-moe-lora-format");
    parts.push(`--lora-modules '${JSON.stringify({ name, path, is_3d_lora_weight: true })}'`);
  } else {
    parts.push(`--lora-modules ${name}=${path}`);
  }
  return parts.join(" ");
}
