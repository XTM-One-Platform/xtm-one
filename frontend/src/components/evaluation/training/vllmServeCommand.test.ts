import { describe, expect, it } from "vitest";
import { vllmServeCommand } from "./vllmServeCommand";

const job = {
  name: "STIX SFT",
  base_model: "Qwen/Qwen3-8B",
  hyperparameters: { lora_r: 16 },
  trust_remote_code: false,
  artifact: { kind: "lora_adapter", path: "/srv/jobs/j/output/adapter" },
};

describe("vllmServeCommand", () => {
  it("serves a plain adapter by name and path", () => {
    expect(vllmServeCommand(job)).toBe(
      "vllm serve Qwen/Qwen3-8B --enable-lora --lora-modules stix-sft=/srv/jobs/j/output/adapter",
    );
  });

  it("declares an adapter on fused MoE experts in the mixed 3D format", () => {
    const command = vllmServeCommand({
      ...job,
      base_model: "Qwen/Qwen4-35B-A3B-FP8",
      trust_remote_code: true,
      artifact: { ...job.artifact, moe_lora_3d: true },
    });
    expect(command).toBe(
      "vllm serve Qwen/Qwen4-35B-A3B-FP8 --enable-lora --trust-remote-code --enable-mixed-moe-lora-format " +
        `--lora-modules '{"name":"stix-sft","path":"/srv/jobs/j/output/adapter","is_3d_lora_weight":true}'`,
    );
  });

  it("names the adapter without leading or trailing dashes", () => {
    expect(vllmServeCommand({ ...job, name: "Monitoring check (DGX)" })).toContain(
      "--lora-modules monitoring-check-dgx=/srv",
    );
  });

  it("allows a rank above vLLM's default", () => {
    expect(vllmServeCommand({ ...job, hyperparameters: { lora_r: 64 } })).toContain("--max-lora-rank 64");
    expect(vllmServeCommand(job)).not.toContain("--max-lora-rank");
  });
});
