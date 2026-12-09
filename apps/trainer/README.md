# XTM One trainer

The fine-tuning package an XTM One runner drives (Evaluations > Training,
issue #3428): TRL + PEFT in one Docker image, LoRA / QLoRA adapters, SFT and
DPO. Contract: [`dev-docs/training.md`](../../dev-docs/training.md).

```
xtm-one-trainer version
xtm-one-trainer preflight                 # CUDA, driver and GPUs, as JSON
xtm-one-trainer train --config /work/config.json
```

The runner mounts the job directory on `/work` (`config.json`, `data/train.jsonl`,
`data/eval.jsonl`) and reads the events the trainer prints on stdout, one per
line: `XTM-TRAINER-EVENT {"v":1,"type":"metric",...}`. The adapter lands in
`/work/output/adapter`.

An SFT row is one answer (`{"messages": [system?, user, assistant]}`) or a
whole agent run, a **trajectory**: the same messages with the tools the agent
had (`tools`), its tool calls (`tool_calls`) and each tool's result (role
`tool`). A trajectory is rendered by the model's own chat template with its
tools and trained on the assistant turns only; a model whose template does not
render tools is refused before it is loaded
([`dev-docs/training.md`](../../dev-docs/training.md) > Trainer package).

## Build

The release workflow (`XTM-One-Platform/release`) builds and publishes
`xtmone/trainer` when this directory changed, and reuses the last image
otherwise ([`dev-docs/training.md`](../../dev-docs/training.md) > Trainer
package). The version a platform expects is the one it shows in **Training >
Trainer on runners**, not the platform version: a mirror copies
`xtmone/trainer:<that version>`, or rebuilds it by hand from the release's tag:

```bash
apps/trainer/scripts/release-build.sh <version> [image]   # buildx, amd64 + arm64, pushed
```

amd64 starts from the PyTorch CUDA 13.2 image, arm64 (DGX Spark, Grace Hopper)
from NVIDIA's NGC PyTorch image (26.11), both torch 2.15 and triton 3.9; the
GPU machine needs an NVIDIA driver from the 580 branch or later. The version is stamped in the
`org.opencontainers.image.version` label, which the runner checks after the
pull; the script prints the pushed digest, for `TRAINER_IMAGE_DIGEST`.

## Tests

The event, config, data and metric modules need no GPU:

```bash
cd apps/trainer && uv run --with pytest==8.4.2 --no-project python -m pytest
```
