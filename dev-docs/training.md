# Training: fine-tuning models from datasets on a runner

Issue #3428. Evaluations > Training fine-tunes an open-weight model on a dataset
(SFT) or on an evaluation run's weak answers (DPO), on the GPUs of an enrolled
runner, and shows the training live. The runner drives everything and reports
back; nothing else is installed on the GPU machine than Docker, the NVIDIA
container toolkit and a headless runner.

```
XTM One (jobs, split, metrics, UI) ──command──▶ runner (training capability)
        ▲                                         │ docker run xtm-one-trainer:current
        └──── events + logs every 2 s ◀───────────┘  (stdout: XTM-TRAINER-EVENT {json})
```

## Pieces

| Piece | Where | Edition |
|---|---|---|
| Trainer package (TRL + PEFT, one Docker image) | `apps/trainer/` | EE |
| Runner capability `training` | `apps/runner/src/capabilities/training.rs` | EE (runner) |
| Models `TrainingJob`, `TrainingJobMetric`, `TrainingComponent` | `backend/app/models/training.py` | CE |
| Services (config, data, component, jobs) | `backend/app/services/evaluation/training/` | EE |
| API | `backend/app/api/v1/evaluation_training.py` | EE |
| Pages | `frontend/src/pages/EvaluationTraining*.tsx`, `components/evaluation/training/` | EE |

Admins only, like the rest of Evaluations (`EVALUATION` flag, `AdminRoute`).
Jobs are not shareable: no visibility columns. Creating, starting, duplicating
a job and installing the trainer need the agentic licence
(`require_agentic_ai`); reading, stopping, deleting, inspecting and rolling
back do not.

## Data

- A job trains on **one frozen dataset version**. Creating the job bumps the
  dataset to version 1 when it has none, then freezes the split: the entry ids of
  the train and held-out parts are stored on the job, so a duplicate or a
  restart trains on the same rows.
- The split is deterministic: an entry is held out when
  `sha256("{seed}:{entry_id}")` falls under `eval_ratio`. The held-out ids are
  the ones to evaluate the adapter on afterwards.
- **SFT** row: `{"messages": [system?, user, assistant]}`. The user turn is the
  entry's prompt; the assistant turn is the expected output. `STIX_BUNDLE` and
  `STRUCTURED_JSON` targets are written as canonical JSON (sorted keys, compact),
  so a STIX dataset trains a model to answer with the bundle. Entries without a
  prompt are skipped.
- **DPO** row: `{"prompt", "chosen", "rejected"}`: chosen is the expected
  output, rejected is the answer an evaluation run (`source_run_id`) gave for
  the same entry with a score at or below `dpo_max_score` (0-100, default 50).
  Entries the run answered well are skipped.
- The runner downloads both splits as JSONL from
  `GET /api/v1/runners/training/jobs/{id}/data/{train|eval}`; admins download
  the same files from the job page.

## Trainer package (`apps/trainer`)

- Image `TRAINER_IMAGE:<version>` (default `docker.io/xtmone/trainer`), the
  version being `TRAINER_VERSION`, else the release's trainer
  (`TRAINER_RELEASE_VERSION`, below), else the platform's `APP_VERSION`; the
  image carries `org.opencontainers.image.version`. `TRAINER_IMAGE_DIGEST`, when
  set, pins the digest the runner must find after the pull.
- Built by the release workflow (`XTM-One-Platform/release`) only when
  `apps/trainer` changed: it looks up `TRAINER_IMAGE:tree-<git tree hash of
  apps/trainer>`, reuses the version that image carries when it exists, and
  otherwise builds the image (amd64 from the PyTorch CUDA 13.2 image, arm64 for
  DGX Spark and Grace Hopper from NVIDIA's NGC PyTorch 26.11 image, both torch
  2.15 and triton 3.9, which the hub linear-attention kernels need; driver 580+) and pushes it as
  `<version>` and `tree-<hash>`, the version being the run's `MAJOR.YYMMDD.SEQ`.
  It passes that version to the platform and worker images as the
  `TRAINER_RELEASE_VERSION` build argument, baked into their environment: the
  expected trainer changes only when the trainer does, so a deployment of `main`
  does not make every runner reinstall it. It is not `TRAINER_VERSION`, which a
  deployment may forward empty (`docker-compose.yml` does) and would erase; a
  non-empty `TRAINER_VERSION` wins over it. When the trainer build fails, the
  release passes the version tagged `rolling` (the last trainer `main` built).
  With no version at all (a local build, a release without the trainer job, a
  first trainer build that fails), the platform expects its own `APP_VERSION`.
- A mirror holds the version the platform expects, not the platform's own: it is
  shown in **Training > Trainer on runners** (`GET
  /api/v1/evaluation-training/release`) and baked in the platform image as
  `TRAINER_RELEASE_VERSION`. Copy `xtmone/trainer:<that version>` to the mirror,
  or rebuild it with `apps/trainer/scripts/release-build.sh <that version>
  [image]` from the release's tag; `trainer-ci.yml` runs its tests.
- Commands: `xtm-one-trainer version`, `preflight` (CUDA, driver, GPUs, as
  JSON) and `train --config /work/config.json`. `preflight` refuses a driver of
  an older CUDA major version than the image's, and runs a bf16 matrix product
  on the GPU. A driver of the same major version and an older minor one passes:
  CUDA's minor version compatibility runs the 13.5 build of NGC 26.11 on a 580
  driver (CUDA 13.0), and the GPU operation is what checks it holds.
- Methods `sft` (TRL `SFTTrainer`, loss on the completion only, no packing:
  models with sparse attention or n-gram lookups do not keep packed
  conversations apart) and `dpo` (TRL `DPOTrainer`); adapters `lora` (the base
  as published: bf16, or a checkpoint released quantized such as an FP8 one,
  loaded with its own quantization config) and `qlora` (4-bit nf4 base, refused
  on a checkpoint already quantized).
- What the LoRA trains: `lora_target_modules` (`all-linear` or module names)
  reaches linear layers only. A mixture-of-experts model whose experts are
  fused 3D weights (Qwen4, recent Qwen3 MoE) keeps them frozen unless
  `lora_target_parameters` names them (PEFT `target_parameters`, e.g.
  `mlp.experts.gate_up_proj`); such an adapter is in the 3D MoE LoRA format,
  which vLLM loads only with `--enable-mixed-moe-lora-format` and
  `is_3d_lora_weight` on the adapter (the job page prints the command).
- `trust_remote_code` (off by default, a switch on the job): the tokenizer,
  processor or model code a repository ships runs in the trainer container.
  Qwen4's reference tokenizer needs it (tiktoken, and an import of xgrammar
  transformers checks before loading the code, both in the image). Such a
  tokenizer may not follow transformers' `apply_chat_template` contract (no
  generation prompt unless asked, one flat token list per conversation), which
  TRL's tokenization relies on: the trainer wraps it to follow it
  (`_follow_chat_template_contract`), a no-op on a tokenizer that already does.
- Memory: on a GPU that shares the host's memory (`is_integrated`, a DGX
  Spark), CUDA's free memory leaves out the page cache, so the trainer gives
  `device_map="auto"` a `max_memory` from `MemAvailable` less 8 GiB; without
  it, a cache filled by the model download sends weights to disk.
  Measured on a DGX Spark (GB10, 128 GB), Qwen4-35B-A3B-FP8, `lora`
  `all-linear` r 16, sequence 1024, batch 1 x 4: about 4 min to load, 86 GB
  used at peak (the 20B-parameter n-gram embedding stays on the host in bf16),
  55 GB allocated on the GPU, about 10.5 s per optimizer step; a 220 MB
  adapter. vLLM serving the same model holds about 89 GB: the two alternate
  (`training_pause`).
  Hyper-parameters, their defaults and bounds are one table mirrored on both
  sides (`xtm_one_trainer/config.py` and
  `services/evaluation/training/config.py`), pinned by
  `test_training_module.py::test_hyperparameters_match_the_trainer`.
- Output: the LoRA adapter in `/work/output/adapter` and
  `xtm_one_training.json` next to it, which records the targets and
  `moe_lora_3d`; the `artifact` event carries them too, kept on the job.
- **Event protocol v1**: one line per event on stdout,
  `XTM-TRAINER-EVENT {"v":1,"type":...}`; every other line is a log line.
  Types: `started` (versions, total steps), `phase`, `metric` (`kind`
  train / eval / summary, `step`, `values`, `epoch`, `percentage`,
  `elapsed_s`, `remaining_s`, `throughput_tokens_s`, `total_tokens`, VRAM),
  `gpu` (NVML samples: utilisation, memory, temperature, power), `artifact`,
  `answer` (one held-out entry answered: `subject` `fine_tuned` or `base`,
  `entry`, `answer`, `reasoned`, `prompt_tokens`, `answer_tokens`, `cut`), `finished`
  (`answer_error` when the answers failed after a good training). Non-finite numbers are sent as `null`. The runner rewrites an
  `artifact` path under `/work` to the same file in the job's directory on the
  machine: the container is gone once the job ends.
- SIGTERM stops the training at the next step; the adapter is not written.

### Version management on the runner

The runner keeps the trainer as local Docker tags:

- `install`: pull `image:version` (or `@digest`), check the digest when one is
  pinned and the version label, run `preflight` with `--gpus all`, then retag
  it `xtm-one-trainer:current`; the replaced image stays as
  `xtm-one-trainer:previous`. Any failed check leaves `current` untouched and
  reports the error.
- `rollback`: swap `previous` and `current`, so a second rollback returns to
  the version left. The platform turns the runner's auto-update off with it, or
  the next sweep would reinstall the version just rolled back from; the admin
  turns it back on once a fixed release is pinned.
- `inspect`: report Docker's version, the GPUs (`nvidia-smi`), the installed and
  previous versions and digests.
- Install and rollback are refused while a job runs. Both run in the background
  and report through `POST /api/v1/runners/training/component`, so the command
  returns at once and the runner's command queue is not held.

The platform compares the reported version with the expected release:
`not_installed`, `installing`, `failed`, `update_available`,
`below_minimum` (under `TRAINER_MIN_VERSION`, or under the expected version when
no minimum is set: such a runner cannot start a job), `up_to_date`, `no_docker`,
`unknown` (never inspected).

**Auto-update** (`TRAINER_AUTO_UPDATE`, and per runner on the Trainers tab): the
scheduler sweep sends `install` to an online runner with the `training`
capability, no running job and a version other than the expected one. An install
in flight holds a 30-minute lease; a failed install waits 6 hours before the
next automatic attempt (a manual Install retries at once).

## Jobs

Statuses: `draft` → `queued` (start command sent) → `running` (first event) →
`completed` / `failed` / `cancelled`. Only a draft starts: **Run again** on a
failed or cancelled job duplicates it (configuration and frozen split, as a
draft) and starts the copy, so the run it recorded stays. The runner is chosen
when the job is created.

- **Start** checks the runner is online, has the `training` capability, a
  trainer that may start jobs and no other active job, commits the job as
  `queued` (a connected runner gets the command at once and its data download
  refuses a draft; an undeliverable command puts the job back to draft), then
  sends the `training` command with action `start`. The runner holds its one
  job slot from then until the job has fully ended (local services resumed
  included), and frees it on an error or a command timeout before the
  container runs. It downloads the data, writes
  `config.json` and runs
  `docker run --rm --gpus all --ipc host -v <job dir>:/work -v <hf cache>:/cache/huggingface xtm-one-trainer:current train ...`
  (`HF_TOKEN` passed through when the runner's environment has one).
- **Local services paused around a job** (runner `config.json`,
  `training_pause`): a machine that also serves a model with vLLM holds most
  of its GPU memory, and a job cannot load next to it. `before` and `after`
  are lists of commands, each an argv run without a shell, set by hand on the
  machine (the platform never sends one); `timeout_seconds` (default 600)
  bounds each. `before` runs once the files are ready and before the
  container; `after` runs once the job ended, whatever its status, and also
  when a `before` command failed (the job then fails with that error). The
  runner reports the phases `pausing_local_services` and
  `resuming_local_services` and logs each command's duration, so the job shows
  how long the service was down:

  ```json
  "training_pause": {
    "before": [["systemctl", "--user", "stop", "vllm"]],
    "after": [["systemctl", "--user", "start", "vllm"]]
  }
  ```

  `systemctl start` returns before the model is loaded: the service answers
  again once vLLM is ready (minutes for a large model).
- **Events**: the runner batches the events and log lines every 2 seconds to
  `POST /api/v1/runners/training/jobs/{id}/events`, then sends one final report
  (`status`, `exit_code`, `final`), retried up to 30 times. Metrics are stored as
  rows (`training_job_metrics`), the latest progress, phase and GPU sample on
  the job, the last 300 log lines in `log_tail`.
- **Cancel** sets `cancel_requested_at` and sends `cancel`; the runner stops
  the container (SIGTERM, then kill). The final report marks it cancelled.
- **Reconciliation**: a queued job whose start command failed, or an active job
  silent for `TRAINING_STALE_AFTER_SECONDS` (default 900), is marked failed by
  the scheduler sweep (`stale_job_sweep`) and when the job is read.

## Held-out scoring

A job can name an evaluation that scores its dataset (`evaluation_id`, set at
creation or on a draft, kept by Duplicate; the picker lists
`GET /evaluations?dataset_id=`). It then needs held-out entries. The model is
never served for it: the runner is pull-only, so the trainer answers and the
platform scores.

- The trainer config carries `answer_held_out: true`. Each eval row carries the
  `id` of its dataset entry. After the adapter is saved, while the model is
  loaded, the trainer answers every held-out row twice: with the adapter
  (`fine_tuned`) and with it disabled (`base`). The prompt is the row's own
  conversation without its answer (SFT) or its `prompt` (DPO), through the chat
  template; decoding is greedy, batched (at most 8), up to
  `answer_max_new_tokens` (default `max_seq_length`). A leading reasoning block
  (`<think>…</think>`) is left out of the answer, as vLLM's reasoning parser
  leaves it out of what the platform scores (`reasoned` says there was one; a
  block the length limit cut leaves an empty answer). Each answer is an `answer`
  event (`held_out_answers` on the job, 200 000 characters at most each). A
  failure there leaves the training completed and is reported as
  `answer_error`; a cancel stops it.
- When the job completes with both sets, `held_out.import_held_out` imports
  them into the evaluation as two `imported_answers` subjects,
  "<job> · fine-tuned" and "<job> · base" (reused by a later job of the same
  name), labelled with the base model; the existing rescore scores them with the
  evaluation's metrics and judge. Entries are matched by their dataset entry in
  the evaluation's pinned version. The same family checks as a launch apply.
- `held_out_scoring` on the job: `waiting`, then `scoring` (both run ids),
  `scored` once both runs complete, `unanswered` (the job failed, was cancelled,
  or sent no full answer set) or `failed` (refused import, failed run).
- **Verdict** (`held_out.verdict`), on the entries both runs scored (0-100):
  `chaotic` when at least 25 % gained 15 points or more AND at least 25 % lost
  15 or more; otherwise by the mean difference: `much_better` ≥ 10,
  `better` ≥ 2, `worse` ≤ −2, else `similar`.

## UI

`/evaluations/training` lists the jobs; `/evaluations/training/trainers` shows
the trainer on each runner (Check, Install / Update, Roll back, auto-update);
`/evaluations/training/jobs/:id` is the live board:

- KPIs: smoothed loss (TensorBoard EMA, weight 0.6, debiased) with the raw value,
  best eval loss and its step, learning rate and gradient norm, throughput and
  tokens seen, elapsed time and epoch, remaining time and VRAM.
- Curves: loss raw (faint), smoothed and eval, with another job's smoothed loss
  to compare; learning rate and gradient norm; throughput; every preference
  metric TRL logs (`rewards/*`, `logps/*`, `logits/*`); per-GPU utilisation,
  memory, temperature and power.
- GPUs now, live logs (following the tail), the error and its exit code, the
  adapter path with the `vllm serve --enable-lora` line that serves it (the 3D
  MoE LoRA format, `--trust-remote-code` and `--max-lora-rank` when the job
  needs them), the configuration.
- With held-out scoring, a card with both scores (links to the evaluation and
  its runs) and a verdict card: 🤩 much better, 🙂 better, 😐 about the same,
  🙁 worse, 😵‍💫 chaotic, with the mean difference. A finished job is read
  every 10 seconds while the evaluation scores.

The page polls a live job every 2 seconds and reads the metrics incrementally
(`?after_id=`).

## API

`/api/v1/evaluation-training` (admin, JWT):

| Method | Path | |
|---|---|---|
| GET / POST | `/jobs` | list, create (validates method, adapter, model id, hyper-parameters; freezes the split) |
| GET / PATCH / DELETE | `/jobs/{id}` | read (reconciles), edit (name and description always, training settings while a draft), delete an inactive job |
| POST | `/jobs/{id}/start`, `/cancel`, `/duplicate` | |
| GET | `/jobs/{id}/metrics?after_id=` | metric rows after an id |
| GET | `/jobs/{id}/data/{train\|eval}` | the JSONL the runner trains on |
| GET | `/evaluations?dataset_id=` | the evaluations that score a dataset (held-out scoring) |
| GET | `/release` | the expected trainer release |
| GET | `/runners` | each runner's trainer state |
| POST | `/runners/{id}/inspect`, `/install`, `/rollback` | trainer commands |
| PATCH | `/runners/{id}` | `auto_update` |

`/api/v1/runners/training` (runner credential): `POST /component`,
`POST /jobs/{id}/events`, `GET /jobs/{id}/data/{split}`. A runner only reads and
reports the jobs it was given.

## Settings

| Variable | Default | |
|---|---|---|
| `TRAINER_IMAGE` | `docker.io/xtmone/trainer` | image repository |
| `TRAINER_VERSION` | the release's trainer (`TRAINER_RELEASE_VERSION`, baked into the image), else `APP_VERSION` | expected trainer version |
| `TRAINER_IMAGE_DIGEST` | — | pinned digest checked after the pull |
| `TRAINER_MIN_VERSION` | expected version | runners below cannot start jobs |
| `TRAINER_AUTO_UPDATE` | `true` | platform-wide auto-update switch |
| `TRAINING_STALE_AFTER_SECONDS` | `900` | silence before an active job fails |

## Not in this version

Full fine-tuning (only LoRA / QLoRA adapters), multi-node training, merging
the adapter into the base weights, and evaluating the adapter served
(through vLLM, with tools or agents): the held-out scoring above asks the bare
model, as the trainer loads it.
