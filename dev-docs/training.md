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
  otherwise builds the image (amd64 from the PyTorch CUDA 12.8 image, arm64 for
  DGX Spark and Grace Hopper from NVIDIA's NGC PyTorch image) and pushes it as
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
  JSON) and `train --config /work/config.json`.
- Methods `sft` (TRL `SFTTrainer`, loss on the completion only) and `dpo` (TRL
  `DPOTrainer`); adapters `lora` (bf16 base) and `qlora` (4-bit nf4 base).
  Hyper-parameters, their defaults and bounds are one table mirrored on both
  sides (`xtm_one_trainer/config.py` and
  `services/evaluation/training/config.py`), pinned by
  `test_training_module.py::test_hyperparameters_match_the_trainer`.
- Output: the LoRA adapter in `/work/output/adapter` and
  `xtm_one_training.json` next to it.
- **Event protocol v1**: one line per event on stdout,
  `XTM-TRAINER-EVENT {"v":1,"type":...}`; every other line is a log line.
  Types: `started` (versions, total steps), `phase`, `metric` (`kind`
  train / eval / summary, `step`, `values`, `epoch`, `percentage`,
  `elapsed_s`, `remaining_s`, `throughput_tokens_s`, `total_tokens`, VRAM),
  `gpu` (NVML samples: utilisation, memory, temperature, power), `artifact`,
  `finished`. Non-finite numbers are sent as `null`. The runner rewrites an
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
  job slot from then until the container runs, and frees it on an error or a
  command timeout. It downloads the data, writes
  `config.json` and runs
  `docker run --rm --gpus all --ipc host -v <job dir>:/work -v <hf cache>:/cache/huggingface xtm-one-trainer:current train ...`
  (`HF_TOKEN` passed through when the runner's environment has one).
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
  adapter path with a `vllm serve --enable-lora` line, the configuration.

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
the adapter into the base weights, and evaluating the adapter automatically
(serve it with vLLM, register the model, then run an evaluation on the held-out
entries).
