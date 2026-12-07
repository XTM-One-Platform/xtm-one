# Training: fine-tuning models from datasets on a runner

Issue #3428. Evaluations > Training fine-tunes an open-weight model on a dataset
(SFT) or on an evaluation run's weak answers (DPO), on the GPUs of an enrolled
runner, and shows the training live. The runner drives everything and reports
back; nothing else is installed on the GPU machine than Docker, the NVIDIA
container toolkit and a headless runner.

A dataset entry may also hold a whole agent run, read back from the traces of
an evaluation (a **trajectory**, below): an SFT job on such a dataset trains the
model to work inside the agent loop, with native tool calls, where an ordinary
row only teaches the answer.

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
| Model `DatasetTrajectory` | `backend/app/models/dataset_trajectory.py` | CE |
| Services (config, data, trajectories, component, jobs, held_out) | `backend/app/services/evaluation/training/` | EE |
| API | `backend/app/api/v1/evaluation_training.py` | EE |
| Pages | `frontend/src/pages/EvaluationTraining*.tsx`, `components/evaluation/training/` | EE |

Admins only, like the rest of Evaluations (`EVALUATION` flag, `AdminRoute`).
Jobs carry the visibility column set (migration `t4090trvis01`; the jobs that
existed then were made company-managed, so no administrator lost one): `GET
/jobs` lists the caller's own jobs, those shared with them and the
company-managed ones, `scope=all` every job; the planning board, its agent
tools and the detail routes still read every job. `PATCH /jobs/{id}` takes the
sharing fields (`is_company_managed`, `shared_group_ids` /
`shared_group_permissions`, `shared_user_ids` / `shared_user_permissions`,
`access_restricted`), at any status; a duplicate starts private. `POST
/jobs/{id}/transfer` gives a job to another active administrator, whatever
its status (`dev-docs/reference/evaluations.md` §3, Sharing and ownership).
Creating, starting, duplicating
a job, building a dataset from traces and installing the trainer need the
agentic licence (`require_agentic_ai`); reading, previewing, stopping,
deleting, inspecting and rolling back do not.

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
- **SFT trajectory** row: `{"messages": [...], "tools": [...]}`, for an entry
  that holds a trajectory (Trajectories, below): the stored agent run as it is,
  in place of the entry's prompt and expected output. Which entries hold one is
  frozen with the split (`trajectory_ids`, `{frozen entry id: trajectory id}`),
  so a duplicate trains on the same runs. The job's `rows_kind` is `trajectory`
  as soon as one entry does, else `single_turn`; `trajectory_rows` counts them.
  `system_prompt` applies only to the entries without a run: a run keeps the
  agent's own. A frozen trajectory that is no longer stored (its dataset was
  deleted) fails the data download: the entry's single-turn row is never
  written in its place, the job would train another task.
- **DPO** row: `{"prompt", "chosen", "rejected"}`: chosen is the expected
  output, rejected is the answer an evaluation run (`source_run_id`) gave for
  the same entry with a score at or below `dpo_max_score` (0-100, default 50).
  Entries the run answered well are skipped. A DPO job never trains on a
  trajectory: it prefers one answer over another, not a run.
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
- **Trajectory rows** (`data.py`, `trajectories.py`): an SFT row with `tools`,
  an assistant `tool_calls` turn or a `tool` message is a whole agent run in the
  OpenAI chat shape:

  ```json
  {"messages": [{"role": "system", "content": "..."},
                {"role": "user", "content": "..."},
                {"role": "assistant", "content": "", "tool_calls": [
                  {"id": "c1", "type": "function",
                   "function": {"name": "lookup", "arguments": {"q": "x"}}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "..."},
                {"role": "assistant", "content": "the answer"}],
   "tools": [{"type": "function",
              "function": {"name": "lookup", "description": "...", "parameters": {}}}]}
  ```

  Checked on read, the line named on a refusal: function tools with unique
  names; a call names one of the row's tools, has an id unique in its turn (a
  later turn may use it again, as some providers do) and `arguments` as a JSON
  object, or the JSON text of one as the OpenAI wire form sends it; every call
  is answered once by a `tool` message (`tool_call_id`) before the next turn;
  the last message is the assistant's: its answer, or, for a run a tool's
  result ended, the turn that calls that tool, with no result after it. One
  trajectory row makes the whole file train that way (a single-turn row is a
  run of one assistant turn); the `preparing_data` phase carries `rows_kind`.
- **How a trajectory becomes tokens**: the model's own chat template renders
  the row with its tools (`apply_chat_template(..., tools=...)`), arguments as
  objects, as the server that will serve the adapter renders the same request:
  no per-model template table. The loss is on the **assistant turns only**:
  system, user and tool messages and the template's own markers are labelled
  `-100`. Where a turn starts is read from the template itself, by rendering
  the conversation up to that turn with the generation prompt. A row is one
  sample when the template renders a turn the same whether or not the
  conversation goes on after it; when it does not (a reasoning block kept on
  the last turn only), the row becomes one sample per assistant turn: the
  conversation up to the turn as the model is given it, then the turn. This
  runs before the model is loaded, so a refusal fails the job in seconds: a
  template that does not render tool definitions, tool calls or tool results,
  or that raises on the row, or in which a turn cannot be told from what
  precedes it (one that writes the system prompt only while the user's
  message is the last, so the conversation before a turn changes once the
  turn follows), is refused with the row's line. Training on it would teach a
  conversation the model never sees. TRL takes the rows with their labels
  (`completion_only_loss` off) and cuts a sample at `max_seq_length`: what it
  trains on past it is lost. The phase reports `train_samples`,
  `eval_samples`, `truncated_samples` and `longest_sample_tokens`, and a log
  line says the same on the job page. Held-out trajectory rows give the
  evaluation loss; the bare model never answers them (Held-out scoring).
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
  `xtm_one_training.json` next to it, which records the targets,
  `moe_lora_3d` and `rows_kind`; the `artifact` event carries the targets and
  `moe_lora_3d` too, kept on the job.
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
- **Not for trajectory rows**: a job whose rows are trajectories is refused an
  `evaluation_id` (422, at creation and on a draft). A held-out run needs its
  tools to be redone, and the trainer has none: such an adapter is measured by
  serving it to the agent and running the evaluation (Not in this version).

## Trajectories

A **trajectory** is one agent run kept as the conversation the model had: the
agent's system prompt, the tools it was offered with their JSON schemas, every
assistant turn with its tool calls, every tool result, and the ending. It is
read back from the LLM trace of an evaluation result
(`services/evaluation/training/trajectories.py`) and held by a dataset entry
(`dataset_trajectories`).

**What a trace must hold.** A trace records each tool's name and description;
its JSON schema is kept only when the trace was asked to
(`langfuse_tracing.keep_tool_schemas`), because a catalogue's schemas on every
chat turn would multiply what traces store. The turn an evaluation scores asks
(`run_agent_chat` in evaluation mode): its trace's input then carries
`tool_schemas`, every tool the run was offered at some call, in the order
first offered. A run made before that gives no trajectory (`no_tool_schemas`),
whether or not it called a tool: a tool the model read is part of what it was
served. Run the evaluation again.

**From a trace to a conversation** (`load_trajectory`):

- the messages are the input of the run's **last model call** (the loop sends
  the whole transcript every time), then what that call returned, written in
  the OpenAI chat shape by the builder every OpenAI-compatible provider uses
  (`build_openai_messages`): what a served open-weight model receives from the
  loop;
- the ending is the last call's answer; or, when a tool's result ended the run
  as its answer (the loop's `finalize_on_tool`: the tool span carries
  `agent.final_llm_call_skipped`), the turn that calls that tool, with no
  result after it. A last call that asks for a tool on any other run stopped
  unanswered (a budget, a cancel): nothing to learn from its ending;
- the calls are told apart by the spans' `observation_kind` and the ending by
  the loop's own metadata: no agent, vendor, tool-name or keyword rule
  (invariant 18).

**Selection** (`collect`): the results of the chosen evaluation runs (an
agent's own runs, arm `real`; not a flow, a bare model, imported answers or a
placebo arm; at most 50 runs and 5000 results, one output family). The minimum
score (0-100, default 80) is set on the judge's score (`metric_key` null) or
on one quality metric where higher is better. One trajectory per prompt, the
best scored. The cheap rules run first, in the table's order; traces are read
only for what they keep, the best scored of each prompt first, and a result
whose trace gives no trajectory hands its prompt to the next best.

| Reason (`skipped`) | A result gives no trajectory when |
|---|---|
| `evaluation_entry` | its entry, or an entry with the same prompt (spacing aside), belongs to a dataset one of `excluded_evaluation_ids` scores on, in any version |
| `no_prompt` | its entry has no input prompt |
| `has_files` | its entry has files: a text row cannot hold them |
| `execution_anomaly` | the run failed on this entry |
| `not_scored` | it has no score: the judge was off or failed, or the metric was not logged |
| `below_min_score` | it scored under the minimum |
| `no_trace` | its answer was reused from another run (the trace is that run's), or no agent trace is linked |
| `better_for_same_prompt` | another result answers the same prompt and is kept |
| `over_limit` | the build already holds `max_entries` (default and ceiling 2000) |
| `no_model_call` | the trace holds no model call, or its last one failed |
| `answer_in_several_calls` | a continuation or an empty-response retry completed the answer: no single call wrote it |
| `no_tool_schemas` | its trace kept no schema for a tool the run called or its last call was offered (a run made before schemas were kept), or a tool without its parameters |
| `no_final_answer` | the last call returned no text, or asked for a tool on a run no tool ended |
| `unsupported_content` | a message is not plain text, or a recorded call is malformed |
| `unpaired_tool_calls` | a call has no result, a result no call, or a call names a tool that was not offered |
| `too_large` | the conversation and its tools exceed 2 000 000 characters as JSON |
| `answer_not_scored` | the conversation's last answer is not the text the evaluation scored (a callback resumed the entry, another agent answered) |

**Never train on what measures.** `excluded_evaluation_ids` names the
evaluations that will measure the trained model: every entry of their datasets
is left out, matched by entry id and by prompt text, live and in every frozen
version, so a copy of a test entry in another dataset is left out too. The
rule is the caller's to state: nothing is excluded by default.

**The dataset** (`build_dataset`): a new private dataset of the runs' family,
one entry per kept trajectory, each a copy of its source entry (description,
prompt, expected answer, judge instructions, answer schema; the label
vocabulary for a classification family), with its first version cut. It can be edited and shared, but it is **for
training only** (`training/dataset_use.py`): its entries copy entries
evaluations already score, so evaluating it would score a model on what it was
trained on. The dataset payloads flag it (`for_training`, a "For training"
badge on its card and page), the evaluation pickers leave it out, linking it is
refused (409, on `POST /datasets/{id}/link/{evaluation_id}` and on an
evaluation's creation), and `check_launchable` and the answer import refuse an
evaluation that linked one before the rule (409) until it is unlinked. Only
`build_dataset` writes trajectories, always into a new dataset; a copy or an
export leaves them behind and is an ordinary dataset. Each
`dataset_trajectories` row holds `messages`, `tools`, what the lists show
without reading them (`assistant_turns`, `tool_calls`, `tool_names`,
`characters`), the score that selected it (`score_metric` null: the judge's)
and where it comes from (evaluation, run, result, trace, agent, model; no
foreign key, a run deleted later leaves the trajectory as it is). A trajectory
is never edited, goes with its dataset (`ON DELETE CASCADE`) and outlives its
entry (`entry_id` has no foreign key: a job froze the id). Editing an entry's
prompt does not change the run it holds.

**What a trajectory is not:**

- the transcript is the one the last call was sent: a tool result the loop had
  shortened by then is the shortened one;
- `tools` is every tool the run was offered, not each call's own list;
- only the agent's own loop is kept: the model calls a tool makes inside (a
  sub-agent, a tool that itself asks a model) are not. An agent whose work is
  one tool call gives a one-call trajectory, and training on it does not train
  what that tool does;
- a long run does not fit: a run of a hundred tool calls is hundreds of
  thousands of tokens, and a sample is cut at `max_seq_length`. The preview
  and the job form give the longest run in characters, the trainer's log in
  tokens;
- the base model's chat template must render tools: a model published without
  tool support is refused by the trainer, and a template that takes one tool
  call per turn raises on a turn of several.

## Planning board

The plan of the trainings to run on the registered GPUs, as a Kanban board an
administrator or an agent works (`services/evaluation/training/plan.py`, the
shared board of `frontend/src/components/ui/kanban-board.tsx`, also the CTEM
Cases board).

- **Plan fields** (`training_jobs`, migration `z3906trplan01`): `objective`
  (the brief, up to 5000 characters), `priority` (`low`, `normal`, `high`,
  `urgent`), `planned_start_at` (aware ISO 8601; empty: as soon as its runner is
  free), `acceptance_verdict` (`similar`, `better`, `much_better`: the lowest
  held-out verdict that delivers it; empty: any completed training),
  `delivered_at` and `delivery_note`, and `due_event_at` (when
  `training_job.due` was raised; a new planned start resets it). The plan
  changes until the job is delivered; a duplicate copies the plan, never the
  delivery.
- **Stage** (derived, never stored, `stage_of`): `planned` (draft), `queued`,
  `training` (running), `scoring` (completed, its held-out scoring waiting or
  scoring), `review` (completed, scored or not asked), `delivered`, `failed`
  (failed or cancelled). In a column: most urgent first, then the earliest
  planned start, then the oldest.
- **Accepted** (`accepted`): no acceptance asked, any completed job; asked, the
  scored verdict at or above it (`chaotic` and `worse` never meet it; no
  verdict, not met).
- **Next action** (`next_action`, `{kind, reason, tool?}`, `tool` the agent tool
  that does it): `choose_runner`, `wait_planned_start`, `wait_runner` (offline,
  trainer unable to start, or another job on it: one job per runner),
  `start`, `monitor`, `wait_scoring`, `deliver` (accepted), `review` (completed
  below its acceptance, or scoring failed), `diagnose` (failed: the last error
  line), `none` (delivered).
- **Plan item** (`plan_item`): the self-contained card, as `GET /plan` lists it
  and `get_training_job` reads it (plus the end of the log and the system
  prompt): stage, status, plan, training settings, data, the runner (online,
  GPUs, trainer version and state, the job it trains), the evaluation, progress,
  scoring and verdict, `accepted`, error, delivery, next action, `path`.

### Events

`training_job.*` platform events (`PLATFORM_EVENTS`, `TRAINING_JOB_EVENTS`),
published after the commit; payload (`event_data`): `object_type:
training_job`, `job_id`, `name`, `status`, `previous_status`, `stage`,
`priority`, `runner_id`, `base_model`, `method`, `evaluation_id`,
`planned_start_at`, `verdict`, `accepted`. They are viewer-checked: only an
active administrator's subscription hears them (`user_reads_object`), so an
assignment or flow takes them with `scope: all`.

| Event | Raised |
|---|---|
| `training_job.planned` | a job created or duplicated (REST, `plan_training_job`, `rerun_training_job`) |
| `training_job.due` | once per planned start reached on a draft (`due_sweep`, scheduler tick) |
| `training_job.status_changed` | a status change: start, cancel, the runner's report, a reconcile, the stale-job sweep (`announce_status`) |
| `training_job.scored` | the held-out scoring of a job finished in the last 7 days ended; the verdict is recorded on the job (`held_out_scoring.final`) then announced once (`scored_sweep`) |
| `training_job.delivered` | a job delivered |

### Agent tools

Evaluation tools (`builtin_tools/training.py`, in `EVALUATION_TOOL_NAMES`, the
platform group, administrators only): `list_training_plan`,
`get_training_job`, `next_training_job` (the planned job to start next: due,
runner online, trainer ready, runner free; most urgent, then earliest; on one
runner optionally), `plan_training_job`, `update_training_plan`,
`start_training_job`, `cancel_training_job`, `rerun_training_job` (duplicate,
plan changes on the copy, started unless `start: false`; `started` and
`start_error` say), `deliver_training_job`. They and the flow nodes call ONE
implementation, `services/evaluation/training/actions.py`, with the REST
routes' rules: administrator, agentic licence to create, start or run again,
runners turned on to start, audit, events.

### Flow nodes

Gated on the `EVALUATION` feature (`TRAINING_AND_EVALUATION_NODE_KINDS`):

| Node | Does | Pins |
|---|---|---|
| `action.training_plan` | plans a job: a draft with its settings, runner and plan (`plan_training_job`) | `out`, `error` |
| `action.training_get` | reads one plan item | `out`, `error` |
| `action.training_next` | the next startable job | `found`, `none`, `error` |
| `action.training_control` | `start`, `cancel`, `run_again`, `reschedule` (plan JSON), `deliver` (note) | `ok`, `fail` |
| `action.evaluation_run` | runs an evaluation on models (`requires_ai`); `wait` parks until every run ends (`evaluation_runs` resume kind), `dispatch` returns at once | `ok`, `fail` |
| `action.evaluation_compare` | compares two runs | `progression`, `neutral`, `regression`, `error` |

The training nodes never wait on a training: the flow wakes on the next
`training_job.*` event instead.

### Example flow

"Example: Training plan delivery (GPU)" (`flow_examples.example_training_plan_graph`,
seeded as a draft when evaluation is on): `trigger.platform_event` on `due`,
`status_changed` and `scored` (scope all), a switch on the event:

- `due`: start the job, notify.
- `status_changed` to an end (`completed`, `failed`, `cancelled`): the next job
  on the freed runner, started when found; a `failed` job goes to a "Training
  doctor" agent (read the error and log, run it again or leave it).
- `scored`: accepted, deliver it with a note and notify; not accepted (or the
  delivery refused), a review agent decides.

### UI

`/evaluations/training/planning`: the board by stage (a card dragged runs the
job's action: planned → queued starts it, queued or training → failed cancels
it, review → delivered delivers it with a note, an ended job → planned runs it
again; any other move is refused with its reason, `plan.ts > planMove`) or by
runner (every runner, idle ones included, then no runner; a planned job
dragged to another runner changes its runner). The new job dialog takes the
plan; the job page shows it (Edit the plan, Deliver in review).

## UI

`/evaluations/training` lists the jobs; `/evaluations/training/planning` is the
planning board (above); `/evaluations/training/trainers` shows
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

Trajectories:

- **Dataset from traces** (`TrajectoryDatasetDialog`), next to **New training
  job**: the evaluation runs to read (the finished runs of an agent, named by
  evaluation, agent, model, date and quality), the minimum score and what it is
  set on (the judge's score, or a quality metric the runs logged), and the
  evaluations whose entries are kept apart. The preview is the server's
  (`POST /trajectories/preview`, asked 400 ms after the form rests): the count
  kept, one badge per reason with its count, the tools called and the longest
  run, then every result in a `DataTable` (entry, score, turns, tool calls,
  tools, status) with search, a status filter, sort and CSV. A selection
  the server refuses (runs of two families, a metric that is not a quality one)
  shows its reason in the form. **Create the dataset** builds it; **Create and
  train** also opens the job form on it.
- A reason the page has no label for is shown as the server sent it; the
  labels are pinned to the backend's keys
  (`lib/evaluation-training.test.ts`).
- The job form, on a dataset whose entries hold runs, says how many do, with
  their turns, tool calls and longest run, and offers no held-out scoring for
  it; the system prompt's hint says it applies to the entries without a run.
- A job shows its rows kind (**Single-turn** or **Agent trajectories**) on its
  row and its page, and how many of its rows are agent runs in Configuration.

## API

`/api/v1/evaluation-training` (admin, JWT):

| Method | Path | |
|---|---|---|
| GET / POST | `/jobs` | list, create (validates method, adapter, model id, hyper-parameters; freezes the split) |
| GET / PATCH / DELETE | `/jobs/{id}` | read (reconciles), edit (name, description and sharing always, training settings and runner while a draft, the plan until delivered), delete an inactive job |
| POST | `/jobs/{id}/transfer` | `{user_id, keep_access}`: another active administrator owns it (AI gate) |
| POST | `/jobs/{id}/start`, `/cancel`, `/duplicate` | |
| GET | `/plan?stage=&runner_id=` | the planning board: every job as a plan item, with the stages, priorities and acceptance verdicts |
| GET | `/jobs/{id}/plan` | one plan item |
| POST | `/jobs/{id}/deliver` | deliver a completed job, `{note}` |
| GET | `/jobs/{id}/metrics?after_id=` | metric rows after an id |
| GET | `/jobs/{id}/data/{train\|eval}` | the JSONL the runner trains on |
| GET | `/evaluations?dataset_id=` | the evaluations that score a dataset (held-out scoring) |
| POST | `/trajectories/preview` | what a dataset built from evaluation runs would hold (`run_ids`, `min_score`, `metric_key`, `excluded_evaluation_ids`): `kept`, `skipped` by reason, `tool_names`, `longest_characters`, `metric_keys`, `judge_scored`, and up to 500 results described (`truncated` past it) |
| POST | `/trajectories/datasets` | build it (the same selection, `name`, `description`, `max_entries`): 201 `{dataset_id, name, trajectories, skipped}`; agentic licence, audited |
| GET | `/datasets/{id}/trajectories` | how many of a dataset's live entries hold a trajectory, and what those hold (`entries`, `trajectories`, `assistant_turns`, `tool_calls`, `tool_names`, `longest_characters`) |
| GET | `/release` | the expected trainer release |
| GET | `/runners` | each runner's trainer state |
| POST | `/runners/{id}/inspect`, `/install`, `/rollback` | trainer commands |
| PATCH | `/runners/{id}` | `auto_update` |

A job is served with `rows_kind` (`single_turn` or `trajectory`) and
`trajectory_rows`. A selection that cannot be built answers 422 with the
reason: no run, more than 50, a run that is not an agent's, runs of two
families, a metric that is not a quality one where higher is better, more
than 5000 results, nothing kept.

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

For trajectories: serving the adapter to the agent it was trained to replace
(the adapter and its base behind an OpenAI-compatible endpoint that parses
tool calls, with the chat template the job trained on, added as a model of an
integration, then the evaluation run on it); a chat template given to the job
for a model published without tool support; leaving out, at build time, the
runs a given base model's template cannot render (several calls in one turn);
trajectories from chats and assignments (only evaluation runs are read); the
model calls a tool makes inside; DPO on runs.
