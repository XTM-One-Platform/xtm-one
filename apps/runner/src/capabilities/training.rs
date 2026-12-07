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

//! Training: the trainer image this machine runs fine-tuning jobs in (#3428).
//!
//! The `training` command kind carries an `action`:
//!
//! * `inspect` - Docker, the GPUs, the installed trainer (version, image id,
//!   digests), the one kept for rollback, the running job, an install under way.
//! * `install` - pull `image:version` (or `image@digest`), check the digest and
//!   the version label, run `preflight` under `--gpus all`, and only then make
//!   it `current`, the previous `current` kept as `previous`. Refused while a
//!   job runs: an update never lands under a job. Answered at once; the
//!   outcome is reported to `training/component`.
//! * `rollback` - make `previous` current again.
//! * `start` - download the job's files, write its config, run the container,
//!   and relay its event lines (`XTM-TRAINER-EVENT {json}`) and a tail of its
//!   other output to `training/jobs/{id}/events` every two seconds, then its
//!   end. Answered at once. One job at a time on a machine.
//! * `cancel` - `docker stop` the job's container: the trainer stops at the
//!   next step and reports `cancelled`.
//!
//! Contract: `dev-docs/training.md`; the event format is the trainer's
//! (`apps/trainer/src/xtm_one_trainer/events.py`).

use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use anyhow::{anyhow, bail, Context, Result};
use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::process::Command;
use tokio::sync::mpsc;
use tracing::{info, warn};

use crate::api::ApiClient;
use crate::config::TrainingPause;
use crate::protocol::CommandOutcome;

/// The local names the installed trainer is kept under.
const CURRENT: &str = "xtm-one-trainer:current";
const PREVIOUS: &str = "xtm-one-trainer:previous";
const VERSION_LABEL: &str = "org.opencontainers.image.version";
/// The prefix of an event line; anything else the trainer prints is log.
const EVENT_PREFIX: &str = "XTM-TRAINER-EVENT ";
const CONTAINER_PREFIX: &str = "xtm-one-train-";
/// How often a running job's events are sent.
const FLUSH_EVERY: Duration = Duration::from_secs(2);
/// Most events and log lines one report carries, and most kept while the
/// platform cannot be reached (the oldest log lines go first).
const MAX_BATCH: usize = 500;
const MAX_PENDING_LOGS: usize = 2_000;
const MAX_LOG_LINE: usize = 2_000;
/// `docker stop` grace before SIGKILL: time for the trainer to stop at a step.
const STOP_GRACE_SECS: &str = "60";

#[derive(Default)]
struct State {
    /// The running job, if any.
    job: Option<RunningJob>,
    /// The version being installed, if any.
    installing: Option<String>,
    last_install_error: Option<String>,
}

#[derive(Clone)]
struct RunningJob {
    job_id: String,
    container: String,
    started_at: String,
    cancel_requested: Arc<std::sync::atomic::AtomicBool>,
}

pub struct Training {
    api: ApiClient,
    root: PathBuf,
    docker: String,
    /// The local services a job pauses (`RunnerConfig::training_pause`).
    pause: Option<TrainingPause>,
    state: Mutex<State>,
}

impl Training {
    pub fn new(api: ApiClient, root: PathBuf, pause: Option<TrainingPause>) -> Arc<Self> {
        let docker = std::env::var("XTM_RUNNER_DOCKER").unwrap_or_else(|_| "docker".into());
        Arc::new(Self {
            api,
            root,
            docker,
            pause,
            state: Mutex::new(State::default()),
        })
    }

    fn state(&self) -> std::sync::MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub async fn handle(self: &Arc<Self>, payload: &Value) -> CommandOutcome {
        let action = payload.get("action").and_then(Value::as_str).unwrap_or("");
        let result = match action {
            // The platform reads the trainer's state from the component
            // report, never from a command result: Check posts it too.
            "inspect" => self
                .inspect_and_report()
                .await
                .map(CommandOutcome::completed),
            "install" => self.install(payload).await,
            "rollback" => self.rollback().await,
            "start" => self.start(payload).await,
            "cancel" => self.cancel(payload).await,
            other => Err(anyhow!("unknown training action '{other}'")),
        };
        result.unwrap_or_else(|err| CommandOutcome::failed(format!("training {action}: {err:#}")))
    }

    // ── Docker ──────────────────────────────────────────────────────────────

    async fn docker(&self, args: &[&str], timeout: Duration) -> Result<(i32, String, String)> {
        let mut cmd = Command::new(&self.docker);
        cmd.args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        let out = tokio::time::timeout(timeout, cmd.output())
            .await
            .map_err(|_| anyhow!("docker {} timed out", args.first().unwrap_or(&"")))?
            .with_context(|| format!("running {} (is Docker installed?)", self.docker))?;
        Ok((
            out.status.code().unwrap_or(-1),
            String::from_utf8_lossy(&out.stdout).trim().to_string(),
            String::from_utf8_lossy(&out.stderr).trim().to_string(),
        ))
    }

    /// Version label, image id and repo digests of a local image, or `None`.
    async fn image_info(&self, reference: &str) -> Option<Value> {
        let format = format!(
            "{{{{index .Config.Labels \"{VERSION_LABEL}\"}}}}|{{{{.Id}}}}|{{{{json .RepoDigests}}}}"
        );
        let (code, out, _) = self
            .docker(
                &["image", "inspect", "--format", &format, reference],
                Duration::from_secs(30),
            )
            .await
            .ok()?;
        if code != 0 {
            return None;
        }
        Some(parse_image_info(&out))
    }

    // ── inspect ─────────────────────────────────────────────────────────────

    pub async fn inspect(&self) -> Result<Value> {
        let docker_version = match self
            .docker(
                &["version", "--format", "{{.Server.Version}}"],
                Duration::from_secs(20),
            )
            .await
        {
            Ok((0, out, _)) => Some(out),
            _ => None,
        };
        let gpus = nvidia_smi().await;
        let current = if docker_version.is_some() {
            self.image_info(CURRENT).await
        } else {
            None
        };
        let previous = if docker_version.is_some() {
            self.image_info(PREVIOUS).await
        } else {
            None
        };
        let orphans = if docker_version.is_some() {
            self.job_containers().await
        } else {
            Vec::new()
        };
        let state = self.state();
        Ok(json!({
            "docker_version": docker_version,
            "gpus": gpus,
            "installed": current,
            "previous": previous,
            "installing": state.installing,
            "last_install_error": state.last_install_error,
            "running_job": state.job.as_ref().map(|j| json!({
                "job_id": j.job_id, "container": j.container, "started_at": j.started_at,
            })),
            "job_containers": orphans,
        }))
    }

    async fn job_containers(&self) -> Vec<String> {
        let filter = format!("name={CONTAINER_PREFIX}");
        match self
            .docker(
                &["ps", "--filter", &filter, "--format", "{{.Names}}"],
                Duration::from_secs(20),
            )
            .await
        {
            Ok((0, out, _)) => out
                .lines()
                .map(str::to_string)
                .filter(|s| !s.is_empty())
                .collect(),
            _ => Vec::new(),
        }
    }

    async fn report_component(&self) {
        if let Err(err) = self.inspect_and_report().await {
            warn!("training inspect failed: {err:#}");
        }
    }

    /// Inspect, and post the result as the component report (a failed post is
    /// logged: the next report carries the same state).
    async fn inspect_and_report(&self) -> Result<Value> {
        let component = self.inspect().await?;
        if let Err(err) = self.api.training_post("component", &component).await {
            warn!("training component report failed: {err:#}");
        }
        Ok(component)
    }

    // ── install / rollback ──────────────────────────────────────────────────

    async fn install(self: &Arc<Self>, payload: &Value) -> Result<CommandOutcome> {
        let image = payload.get("image").and_then(Value::as_str).unwrap_or("");
        let version = payload.get("version").and_then(Value::as_str).unwrap_or("");
        let digest = payload
            .get("digest")
            .and_then(Value::as_str)
            .filter(|d| !d.is_empty());
        check_image(image)?;
        check_version(version)?;
        if let Some(d) = digest {
            check_digest(d)?;
        }
        {
            let mut state = self.state();
            if let Some(job) = &state.job {
                bail!(
                    "a training job ({}) is running on this machine; the update waits for it to end",
                    job.job_id
                );
            }
            if let Some(v) = &state.installing {
                return Ok(CommandOutcome::completed(
                    json!({"accepted": false, "installing": v}),
                ));
            }
            state.installing = Some(version.to_string());
            state.last_install_error = None;
        }
        let reference = match digest {
            Some(d) => format!("{image}@{d}"),
            None => format!("{image}:{version}"),
        };
        let shown = reference_display(image, version);
        let this = self.clone();
        let (version, digest) = (version.to_string(), digest.map(str::to_string));
        tokio::spawn(async move {
            this.report_component().await;
            let outcome = this
                .install_inner(&reference, &version, digest.as_deref())
                .await;
            {
                let mut state = this.state();
                state.installing = None;
                state.last_install_error = outcome.as_ref().err().map(|e| format!("{e:#}"));
            }
            match &outcome {
                Ok(()) => info!("trainer {version} installed"),
                Err(err) => warn!("trainer {version} install failed: {err:#}"),
            }
            this.report_component().await;
        });
        Ok(CommandOutcome::completed(
            json!({"accepted": true, "reference": shown}),
        ))
    }

    async fn install_inner(
        &self,
        reference: &str,
        version: &str,
        digest: Option<&str>,
    ) -> Result<()> {
        let (code, _, err) = self
            .docker(&["pull", reference], Duration::from_secs(3 * 3600))
            .await?;
        if code != 0 {
            bail!("docker pull {reference} failed: {}", tail(&err, 500));
        }
        let info = self
            .image_info(reference)
            .await
            .ok_or_else(|| anyhow!("{reference} is not in the local images after the pull"))?;
        if let Some(d) = digest {
            let digests = info["repo_digests"].as_array().cloned().unwrap_or_default();
            if !digests
                .iter()
                .filter_map(Value::as_str)
                .any(|r| r.ends_with(d))
            {
                bail!("the pulled image does not carry the expected digest {d}");
            }
        }
        if info["version"].as_str() != Some(version) {
            bail!(
                "the image says version {:?}, the platform expects {version}",
                info["version"].as_str().unwrap_or("")
            );
        }
        let (code, out, err) = self
            .docker(
                &["run", "--rm", "--gpus", "all", reference, "preflight"],
                Duration::from_secs(600),
            )
            .await?;
        let report: Value = out
            .lines()
            .rev()
            .find_map(|l| serde_json::from_str(l).ok())
            .unwrap_or(Value::Null);
        if code != 0 || report.get("ok") != Some(&Value::Bool(true)) {
            let problems = report["problems"]
                .as_array()
                .map(|p| {
                    p.iter()
                        .filter_map(Value::as_str)
                        .collect::<Vec<_>>()
                        .join("; ")
                })
                .filter(|p| !p.is_empty())
                .unwrap_or_else(|| tail(&err, 500));
            bail!("preflight refused the new version, the installed one is kept: {problems}");
        }
        if self.image_info(CURRENT).await.is_some() {
            self.retag(CURRENT, PREVIOUS).await?;
        }
        self.retag(reference, CURRENT).await
    }

    async fn retag(&self, from: &str, to: &str) -> Result<()> {
        let (code, _, err) = self
            .docker(&["tag", from, to], Duration::from_secs(60))
            .await?;
        if code != 0 {
            bail!("docker tag {from} {to} failed: {}", tail(&err, 300));
        }
        Ok(())
    }

    async fn rollback(&self) -> Result<CommandOutcome> {
        {
            let state = self.state();
            if state.job.is_some() || state.installing.is_some() {
                bail!("a job or an install is under way; roll back once it ends");
            }
        }
        if self.image_info(PREVIOUS).await.is_none() {
            bail!("no previous trainer version is kept on this machine");
        }
        // A swap: the version rolled back from stays kept, by its image id, so a
        // second rollback returns to it.
        let replaced = self
            .image_info(CURRENT)
            .await
            .and_then(|info| info["image_id"].as_str().map(str::to_string))
            .filter(|id| !id.is_empty());
        self.retag(PREVIOUS, CURRENT).await?;
        if let Some(id) = replaced {
            self.retag(&id, PREVIOUS).await?;
        }
        self.report_component().await;
        Ok(CommandOutcome::completed(json!({"rolled_back": true})))
    }

    // ── start / cancel ──────────────────────────────────────────────────────

    async fn start(self: &Arc<Self>, payload: &Value) -> Result<CommandOutcome> {
        let job_id = payload.get("job_id").and_then(Value::as_str).unwrap_or("");
        check_job_id(job_id)?;
        let mut config = payload
            .get("config")
            .filter(|c| c.is_object())
            .cloned()
            .ok_or_else(|| anyhow!("config: an object is required"))?;
        let container = format!("{CONTAINER_PREFIX}{job_id}");
        let job = RunningJob {
            job_id: job_id.to_string(),
            container: container.clone(),
            started_at: chrono::Utc::now().to_rfc3339(),
            cancel_requested: Arc::new(Default::default()),
        };
        {
            let mut state = self.state();
            if let Some(running) = &state.job {
                bail!("job {} is already running on this machine", running.job_id);
            }
            if let Some(v) = &state.installing {
                bail!("the trainer {v} is being installed; start the job once it is ready");
            }
            state.job = Some(job.clone());
        }
        // Released on an error and also when this future is dropped (the
        // executor's command timeout), or the runner would refuse every later
        // start and install as though the job still ran.
        let mut reservation = Reservation {
            training: self.clone(),
            job_id: job.job_id.clone(),
            kept: false,
        };
        let args = self.prepare(&job, &mut config).await?;
        reservation.kept = true;
        let this = self.clone();
        tokio::spawn(async move {
            this.run(job, args).await;
        });
        Ok(CommandOutcome::completed(
            json!({"accepted": true, "container": container}),
        ))
    }

    /// Download the job's files, write its config, and answer the `docker run`
    /// arguments; the container starts in [`Self::run`].
    async fn prepare(&self, job: &RunningJob, config: &mut Value) -> Result<Vec<String>> {
        if self.image_info(CURRENT).await.is_none() {
            bail!("no trainer is installed on this machine: install it from the platform first");
        }
        let dir = self.root.join("jobs").join(&job.job_id);
        let cache = self.root.join("hf-cache");
        tokio::fs::create_dir_all(dir.join("output"))
            .await
            .context("creating the job directory")?;
        tokio::fs::create_dir_all(&cache)
            .await
            .context("creating the model cache")?;
        let train = self
            .api
            .training_download(&format!("jobs/{}/data/train", job.job_id))
            .await?
            .ok_or_else(|| anyhow!("the platform has no training data for this job"))?;
        tokio::fs::write(dir.join("train.jsonl"), train).await?;
        let has_eval = match self
            .api
            .training_download(&format!("jobs/{}/data/eval", job.job_id))
            .await?
        {
            Some(bytes) => {
                tokio::fs::write(dir.join("eval.jsonl"), bytes).await?;
                true
            }
            None => false,
        };
        let obj = config.as_object_mut().expect("checked object");
        obj.insert("job_id".into(), json!(job.job_id));
        obj.insert("train_file".into(), json!("/work/train.jsonl"));
        obj.insert(
            "eval_file".into(),
            if has_eval {
                json!("/work/eval.jsonl")
            } else {
                Value::Null
            },
        );
        obj.insert("output_dir".into(), json!("/work/output"));
        tokio::fs::write(dir.join("config.json"), serde_json::to_vec_pretty(config)?).await?;

        let work = format!("{}:/work", dir.display());
        let cache_mount = format!("{}:/cache/huggingface", cache.display());
        let mut args: Vec<String> = vec![
            "run".into(),
            "--rm".into(),
            "--name".into(),
            job.container.clone(),
            "--gpus".into(),
            "all".into(),
            "--ipc".into(),
            "host".into(),
            "-v".into(),
            work,
            "-v".into(),
            cache_mount,
        ];
        if let Some(user) = owner_of(&dir) {
            args.extend(["--user".into(), user]);
        }
        // A gated base model needs the machine's own Hugging Face token: passed
        // through by name, never written in the job's files.
        if std::env::var_os("HF_TOKEN").is_some() {
            args.extend(["-e".into(), "HF_TOKEN".into()]);
        }
        args.extend([
            CURRENT.into(),
            "train".into(),
            "--config".into(),
            "/work/config.json".into(),
        ]);

        Ok(args)
    }

    /// The job from here on, in the background: pause the local services,
    /// run the container and relay its output, bring the services back, and
    /// report the end. The machine's job slot is held until all of it is done.
    async fn run(self: Arc<Self>, job: RunningJob, args: Vec<String>) {
        let mut batch = Batch {
            work_dir: Some(self.root.join("jobs").join(&job.job_id)),
            ..Batch::default()
        };
        let path = format!("jobs/{}/events", job.job_id);
        let _ = self
            .api
            .training_post(
                &path,
                &json!({"status": "running", "events": [], "log_lines": []}),
            )
            .await;
        let pause = self.pause.clone().unwrap_or_default();
        let mut code = None;
        let mut error: Option<String> = None;
        if !pause.before.is_empty() {
            batch.runner_phase("pausing_local_services");
            if let Err(err) = self
                .run_hooks("before", &pause, &pause.before, &mut batch)
                .await
            {
                error = Some(format!("pausing the local services failed: {err:#}"));
            }
            self.flush(&path, &mut batch, None).await;
        }
        let cancelled_early = job
            .cancel_requested
            .load(std::sync::atomic::Ordering::SeqCst);
        if error.is_none() && !cancelled_early {
            match self.spawn_container(&args) {
                Ok((child, lines)) => code = self.relay(&path, child, lines, &mut batch).await,
                Err(err) => error = Some(format!("{err:#}")),
            }
        }
        if !pause.after.is_empty() {
            batch.runner_phase("resuming_local_services");
            if let Err(err) = self
                .run_hooks("after", &pause, &pause.after, &mut batch)
                .await
            {
                batch.log(format!(
                    "runner: resuming the local services failed: {err:#}"
                ));
            }
        }
        let cancelled = job
            .cancel_requested
            .load(std::sync::atomic::Ordering::SeqCst);
        let status = batch.finished.clone().unwrap_or_else(|| {
            if cancelled {
                "cancelled".into()
            } else {
                "failed".into()
            }
        });
        let mut end = json!({"status": status, "exit_code": code, "final": true});
        if let Some(error) = &error {
            batch.log(format!("runner: {error}"));
            if status == "failed" {
                end["error"] = json!(error);
            }
        }
        // The end must land: retried for a while, the events with it.
        for attempt in 0..30u32 {
            if self.flush(&path, &mut batch, Some(&end)).await {
                break;
            }
            tokio::time::sleep(Duration::from_secs(u64::from(attempt.min(10)) + 1)).await;
        }
        self.state().job = None;
        info!("training job {} ended: {status}", job.job_id);
    }

    /// Run one side of the pause, command after command, each one's outcome
    /// and duration written to the job's log; the first failure stops it.
    async fn run_hooks(
        &self,
        side: &str,
        pause: &TrainingPause,
        commands: &[Vec<String>],
        batch: &mut Batch,
    ) -> Result<()> {
        let started = std::time::Instant::now();
        for argv in commands {
            let (program, rest) = argv
                .split_first()
                .ok_or_else(|| anyhow!("an empty command in training_pause.{side}"))?;
            let shown = argv.join(" ");
            let begun = std::time::Instant::now();
            let output = tokio::time::timeout(
                Duration::from_secs(pause.timeout_seconds.max(1)),
                Command::new(program)
                    .args(rest)
                    .stdin(Stdio::null())
                    .kill_on_drop(true)
                    .output(),
            )
            .await
            .map_err(|_| anyhow!("`{shown}` took more than {}s", pause.timeout_seconds))?
            .with_context(|| format!("starting `{shown}`"))?;
            let seconds = begun.elapsed().as_secs_f64();
            if !output.status.success() {
                bail!(
                    "`{shown}` exited with {} after {seconds:.1}s: {}",
                    output
                        .status
                        .code()
                        .map_or("a signal".into(), |c| c.to_string()),
                    tail(&String::from_utf8_lossy(&output.stderr), 300)
                );
            }
            batch.log(format!(
                "runner: {side} job: `{shown}` done in {seconds:.1}s"
            ));
        }
        batch.log(format!(
            "runner: local services {} in {:.1}s",
            if side == "before" {
                "paused"
            } else {
                "resumed"
            },
            started.elapsed().as_secs_f64()
        ));
        Ok(())
    }

    /// Start the job's container, its stdout and stderr merged into lines.
    fn spawn_container(
        &self,
        args: &[String],
    ) -> Result<(tokio::process::Child, mpsc::UnboundedReceiver<String>)> {
        let mut child = Command::new(&self.docker)
            .args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .with_context(|| format!("starting {}", self.docker))?;
        let (tx, rx) = mpsc::unbounded_channel::<String>();
        for stream in [
            child
                .stdout
                .take()
                .map(|s| Box::new(s) as Box<dyn tokio::io::AsyncRead + Unpin + Send>),
            child
                .stderr
                .take()
                .map(|s| Box::new(s) as Box<dyn tokio::io::AsyncRead + Unpin + Send>),
        ]
        .into_iter()
        .flatten()
        {
            let tx = tx.clone();
            tokio::spawn(async move {
                let mut lines = BufReader::new(stream).lines();
                while let Ok(Some(line)) = lines.next_line().await {
                    if tx.send(line).is_err() {
                        break;
                    }
                }
            });
        }
        Ok((child, rx))
    }

    /// Relay a running container's output until it ends; its exit code.
    async fn relay(
        &self,
        path: &str,
        mut child: tokio::process::Child,
        mut lines: mpsc::UnboundedReceiver<String>,
        batch: &mut Batch,
    ) -> Option<i32> {
        let mut ticker = tokio::time::interval(FLUSH_EVERY);
        loop {
            tokio::select! {
                line = lines.recv() => match line {
                    Some(line) => {
                        batch.push(line);
                        if batch.events.len() >= MAX_BATCH {
                            self.flush(path, batch, None).await;
                        }
                    }
                    None => break,
                },
                _ = ticker.tick() => {
                    self.flush(path, batch, None).await;
                }
            }
        }
        child.wait().await.ok().and_then(|s| s.code())
    }

    /// Send what is pending; `true` when the platform took it.
    async fn flush(&self, path: &str, batch: &mut Batch, end: Option<&Value>) -> bool {
        if batch.is_empty() && end.is_none() {
            return true;
        }
        let events: Vec<Value> = batch.events.iter().take(MAX_BATCH).cloned().collect();
        let logs: Vec<String> = batch.logs.iter().take(MAX_BATCH).cloned().collect();
        let mut body = json!({"events": events, "log_lines": logs});
        if let Some(end) = end {
            if batch.events.len() <= MAX_BATCH && batch.logs.len() <= MAX_BATCH {
                for (k, v) in end.as_object().into_iter().flatten() {
                    body[k] = v.clone();
                }
            }
        }
        match self.api.training_post(path, &body).await {
            Ok(()) => {
                batch.events.drain(..events.len());
                batch.logs.drain(..logs.len());
                end.is_none() || batch.is_empty()
            }
            Err(err) => {
                warn!("training events not delivered, kept for the next flush: {err:#}");
                false
            }
        }
    }

    async fn cancel(&self, payload: &Value) -> Result<CommandOutcome> {
        let job_id = payload.get("job_id").and_then(Value::as_str).unwrap_or("");
        check_job_id(job_id)?;
        let container = {
            let state = self.state();
            match &state.job {
                Some(job) if job.job_id == job_id => {
                    job.cancel_requested
                        .store(true, std::sync::atomic::Ordering::SeqCst);
                    job.container.clone()
                }
                // Not ours any more (the runner restarted under it): stop the
                // container by its name all the same.
                _ => format!("{CONTAINER_PREFIX}{job_id}"),
            }
        };
        let (code, _, err) = self
            .docker(
                &["stop", "-t", STOP_GRACE_SECS, &container],
                Duration::from_secs(120),
            )
            .await?;
        if code != 0 && !err.contains("No such container") {
            bail!("docker stop {container} failed: {}", tail(&err, 300));
        }
        Ok(CommandOutcome::completed(json!({"stopping": container})))
    }
}

/// A start's hold on the machine's one job slot, until its container runs.
struct Reservation {
    training: Arc<Training>,
    job_id: String,
    kept: bool,
}

impl Drop for Reservation {
    fn drop(&mut self) {
        if self.kept {
            return;
        }
        let mut state = self.training.state();
        if state
            .job
            .as_ref()
            .is_some_and(|job| job.job_id == self.job_id)
        {
            state.job = None;
        }
    }
}

/// What a running job has printed and not sent yet.
#[derive(Default)]
struct Batch {
    events: Vec<Value>,
    logs: Vec<String>,
    /// The status of the trainer's `finished` event, once seen.
    finished: Option<String>,
    /// The job's directory on this machine, mounted as `/work` in the container.
    work_dir: Option<PathBuf>,
}

impl Batch {
    fn push(&mut self, line: String) {
        if let Some(mut event) = parse_event_line(&line) {
            if event["type"] == "finished" {
                self.finished = event["status"].as_str().map(str::to_string);
            }
            // The trainer names its artifact inside the container, which is gone
            // once the job ends: the platform shows where it is on this machine.
            if event["type"] == "artifact" {
                if let (Some(dir), Some(path)) = (&self.work_dir, event["path"].as_str()) {
                    if let Some(host) = host_path(dir, path) {
                        event["path"] = json!(host);
                    }
                }
            }
            self.events.push(event);
            return;
        }
        let mut line = line;
        if line.len() > MAX_LOG_LINE {
            let mut cut = MAX_LOG_LINE;
            while !line.is_char_boundary(cut) {
                cut -= 1;
            }
            line.truncate(cut);
        }
        self.logs.push(line);
        if self.logs.len() > MAX_PENDING_LOGS {
            let extra = self.logs.len() - MAX_PENDING_LOGS;
            self.logs.drain(..extra);
        }
    }

    fn is_empty(&self) -> bool {
        self.events.is_empty() && self.logs.is_empty()
    }

    /// A phase of the runner's own, shown like the trainer's.
    fn runner_phase(&mut self, phase: &str) {
        self.events
            .push(json!({"v": 1, "type": "phase", "phase": phase}));
    }

    /// A line of the runner's own in the job's log.
    fn log(&mut self, line: String) {
        self.push(line);
    }
}

// ── Pure helpers (unit-tested) ─────────────────────────────────────────────

fn parse_event_line(line: &str) -> Option<Value> {
    let body: Value = serde_json::from_str(line.strip_prefix(EVENT_PREFIX)?).ok()?;
    body.get("type").and_then(Value::as_str)?;
    Some(body)
}

/// A path under the container's `/work` mount, as the same file on this machine.
fn host_path(work_dir: &Path, container_path: &str) -> Option<String> {
    let rest = container_path.strip_prefix("/work")?;
    if !(rest.is_empty() || rest.starts_with('/')) || rest.split('/').any(|part| part == "..") {
        return None;
    }
    Some(
        work_dir
            .join(rest.trim_start_matches('/'))
            .display()
            .to_string(),
    )
}

fn parse_image_info(out: &str) -> Value {
    let mut parts = out.splitn(3, '|');
    let version = parts.next().unwrap_or("").trim();
    let id = parts.next().unwrap_or("").trim();
    let digests: Value =
        serde_json::from_str(parts.next().unwrap_or("[]").trim()).unwrap_or(json!([]));
    json!({
        "version": if version.is_empty() || version == "<no value>" { Value::Null } else { json!(version) },
        "image_id": id,
        "repo_digests": digests,
    })
}

fn check_image(image: &str) -> Result<()> {
    let ok = !image.is_empty()
        && image.len() <= 255
        && !image.starts_with('-')
        && !image.contains('@')
        && image
            .chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || "._-/:".contains(c));
    if !ok {
        bail!("image: a repository name such as docker.io/xtmone/trainer is required");
    }
    Ok(())
}

fn check_version(version: &str) -> Result<()> {
    let ok = !version.is_empty()
        && version.len() <= 128
        && !version.starts_with(['-', '.'])
        && version
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "._-".contains(c));
    if !ok {
        bail!("version: a tag such as 1.261202.1 is required");
    }
    Ok(())
}

fn check_digest(digest: &str) -> Result<()> {
    let hex = digest.strip_prefix("sha256:").unwrap_or("");
    if hex.len() != 64
        || !hex
            .chars()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
    {
        bail!("digest: sha256:<64 lowercase hex> is required");
    }
    Ok(())
}

fn check_job_id(job_id: &str) -> Result<()> {
    let ok = job_id.len() == 36 && job_id.chars().all(|c| c.is_ascii_hexdigit() || c == '-');
    if !ok {
        bail!("job_id: a UUID is required");
    }
    Ok(())
}

fn reference_display(image: &str, version: &str) -> String {
    format!("{image}:{version}")
}

fn tail(text: &str, max: usize) -> String {
    let start = text.len().saturating_sub(max);
    let mut start = start;
    while !text.is_char_boundary(start) {
        start += 1;
    }
    text[start..].to_string()
}

/// `uid:gid` of the job directory on unix, so the container writes files the
/// runner's user owns.
#[cfg(unix)]
fn owner_of(dir: &Path) -> Option<String> {
    use std::os::unix::fs::MetadataExt;
    let meta = std::fs::metadata(dir).ok()?;
    Some(format!("{}:{}", meta.uid(), meta.gid()))
}

#[cfg(not(unix))]
fn owner_of(_dir: &Path) -> Option<String> {
    None
}

/// The GPUs `nvidia-smi` sees on the host; empty without it.
async fn nvidia_smi() -> Vec<Value> {
    let out = Command::new("nvidia-smi")
        .args([
            "--query-gpu=index,name,memory.total,driver_version",
            "--format=csv,noheader,nounits",
        ])
        .stdin(Stdio::null())
        .kill_on_drop(true)
        .output();
    match tokio::time::timeout(Duration::from_secs(20), out).await {
        Ok(Ok(out)) if out.status.success() => {
            parse_nvidia_smi(&String::from_utf8_lossy(&out.stdout))
        }
        _ => Vec::new(),
    }
}

fn parse_nvidia_smi(out: &str) -> Vec<Value> {
    out.lines()
        .filter_map(|line| {
            let cols: Vec<&str> = line.split(',').map(str::trim).collect();
            if cols.len() < 4 {
                return None;
            }
            Some(json!({
                "index": cols[0].parse::<u32>().ok(),
                "name": cols[1],
                "memory_total_mb": cols[2].parse::<u64>().ok(),
                "driver_version": cols[3],
            }))
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(unix)]
    #[tokio::test]
    async fn a_start_cut_off_by_the_command_timeout_frees_the_job_slot() {
        use std::os::unix::fs::PermissionsExt;
        let root = std::env::temp_dir().join(format!("xtm-training-test-{}", std::process::id()));
        std::fs::create_dir_all(&root).unwrap();
        // A docker that never answers: preparation hangs on the image check.
        let docker = root.join("docker");
        std::fs::write(&docker, "#!/bin/sh\nsleep 30\n").unwrap();
        std::fs::set_permissions(&docker, std::fs::Permissions::from_mode(0o755)).unwrap();
        let config: crate::config::RunnerConfig = serde_json::from_value(json!({
            "server_url": "http://127.0.0.1:9", "runner_id": "r", "platform": "linux"
        }))
        .unwrap();
        let training = Arc::new(Training {
            api: ApiClient::new(&config, "t".into()).unwrap(),
            root: root.clone(),
            docker: docker.display().to_string(),
            pause: None,
            state: Mutex::new(State::default()),
        });
        let payload = json!({"job_id": "0b6f7c1e-0000-4000-8000-000000000001", "config": {}});
        let cut = tokio::time::timeout(Duration::from_millis(200), training.start(&payload)).await;
        assert!(cut.is_err(), "the start was expected to hang");
        assert!(training.state().job.is_none());
        let _ = std::fs::remove_dir_all(&root);
    }

    #[cfg(unix)]
    fn training_for_hooks(pause: Option<TrainingPause>) -> Arc<Training> {
        let config: crate::config::RunnerConfig = serde_json::from_value(json!({
            "server_url": "http://127.0.0.1:9", "runner_id": "r", "platform": "linux"
        }))
        .unwrap();
        Arc::new(Training {
            api: ApiClient::new(&config, "t".into()).unwrap(),
            root: std::env::temp_dir(),
            docker: "docker".into(),
            pause,
            state: Mutex::new(State::default()),
        })
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn pause_commands_run_in_order_without_a_shell_and_are_logged() {
        let marker = std::env::temp_dir().join(format!("xtm-pause-{}", std::process::id()));
        let _ = std::fs::remove_file(&marker);
        let pause = TrainingPause {
            before: vec![
                vec![
                    "sh".into(),
                    "-c".into(),
                    format!("echo stop >> {}", marker.display()),
                ],
                // One argument, never split or expanded: a shell would run `touch`.
                vec!["echo".into(), "a; touch /nonexistent/x".into()],
            ],
            after: vec![],
            timeout_seconds: 10,
        };
        let training = training_for_hooks(Some(pause.clone()));
        let mut batch = Batch::default();
        training
            .run_hooks("before", &pause, &pause.before, &mut batch)
            .await
            .unwrap();
        assert_eq!(std::fs::read_to_string(&marker).unwrap(), "stop\n");
        assert_eq!(batch.logs.len(), 3);
        assert!(batch.logs[2].starts_with("runner: local services paused in "));
        let _ = std::fs::remove_file(&marker);
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_failing_or_slow_pause_command_stops_the_side_and_is_named() {
        let pause = TrainingPause {
            before: vec![
                vec!["sh".into(), "-c".into(), "echo nope >&2; exit 3".into()],
                vec!["sh".into(), "-c".into(), "echo never".into()],
            ],
            after: vec![vec!["sleep".into(), "5".into()]],
            timeout_seconds: 1,
        };
        let training = training_for_hooks(Some(pause.clone()));
        let mut batch = Batch::default();
        let err = training
            .run_hooks("before", &pause, &pause.before, &mut batch)
            .await
            .unwrap_err()
            .to_string();
        assert!(
            err.contains("exited with 3") && err.contains("nope"),
            "{err}"
        );
        assert!(batch.logs.is_empty());
        let err = training
            .run_hooks("after", &pause, &pause.after, &mut batch)
            .await
            .unwrap_err()
            .to_string();
        assert!(err.contains("took more than 1s"), "{err}");
    }

    #[test]
    fn a_runner_phase_is_sent_like_a_trainer_phase() {
        let mut batch = Batch::default();
        batch.runner_phase("pausing_local_services");
        assert_eq!(batch.events[0]["type"], "phase");
        assert_eq!(batch.events[0]["phase"], "pausing_local_services");
    }

    #[test]
    fn an_event_line_is_an_event_and_any_other_line_is_log() {
        let mut batch = Batch::default();
        batch.push(r#"XTM-TRAINER-EVENT {"v":1,"type":"metric","step":5}"#.into());
        batch.push("Loading checkpoint shards: 100%".into());
        batch.push(r#"XTM-TRAINER-EVENT {"v":1,"type":"finished","status":"completed"}"#.into());
        batch.push("XTM-TRAINER-EVENT {broken".into());
        assert_eq!(batch.events.len(), 2);
        assert_eq!(
            batch.logs,
            vec![
                "Loading checkpoint shards: 100%",
                "XTM-TRAINER-EVENT {broken"
            ]
        );
        assert_eq!(batch.finished.as_deref(), Some("completed"));
    }

    #[test]
    fn an_artifact_path_is_reported_where_it_is_on_the_machine() {
        let dir = Path::new("/var/lib/runner/training/jobs/j1");
        assert_eq!(
            host_path(dir, "/work/output/adapter").as_deref(),
            Some("/var/lib/runner/training/jobs/j1/output/adapter")
        );
        assert_eq!(host_path(dir, "/workspace/x"), None);
        assert_eq!(host_path(dir, "/work/../etc"), None);
        let mut batch = Batch {
            work_dir: Some(dir.to_path_buf()),
            ..Batch::default()
        };
        batch.push(
            r#"XTM-TRAINER-EVENT {"v":1,"type":"artifact","kind":"lora","path":"/work/output/adapter"}"#
                .into(),
        );
        assert_eq!(
            batch.events[0]["path"],
            "/var/lib/runner/training/jobs/j1/output/adapter"
        );
    }

    #[test]
    fn a_long_log_line_is_cut_on_a_char_boundary_and_old_lines_go_first() {
        let mut batch = Batch::default();
        batch.push("é".repeat(MAX_LOG_LINE));
        assert!(batch.logs[0].len() <= MAX_LOG_LINE);
        for i in 0..MAX_PENDING_LOGS + 5 {
            batch.push(format!("line {i}"));
        }
        assert_eq!(batch.logs.len(), MAX_PENDING_LOGS);
        assert_eq!(
            batch.logs.last().unwrap(),
            &format!("line {}", MAX_PENDING_LOGS + 4)
        );
    }

    #[test]
    fn image_info_reads_the_label_the_id_and_the_digests() {
        let info =
            parse_image_info(r#"1.261202.1|sha256:abc|["docker.io/xtmone/trainer@sha256:def"]"#);
        assert_eq!(info["version"], "1.261202.1");
        assert_eq!(info["image_id"], "sha256:abc");
        assert_eq!(
            info["repo_digests"][0],
            "docker.io/xtmone/trainer@sha256:def"
        );
        assert!(parse_image_info("<no value>|sha256:abc|[]")["version"].is_null());
    }

    #[test]
    fn install_arguments_cannot_smuggle_a_docker_flag() {
        assert!(check_image("docker.io/xtmone/trainer").is_ok());
        assert!(check_image("--privileged").is_err());
        assert!(check_image("xtmone/trainer@sha256:00").is_err());
        assert!(check_image("XTMONE/trainer").is_err());
        assert!(check_version("1.261202.1").is_ok());
        assert!(check_version("-v").is_err());
        assert!(check_version("1 2").is_err());
        assert!(check_digest(&format!("sha256:{}", "a".repeat(64))).is_ok());
        assert!(check_digest(&format!("sha256:{}", "A".repeat(64))).is_err());
        assert!(check_digest("sha256:abc").is_err());
        assert!(check_job_id("0f3d0b54-2000-4000-8000-000000000001").is_ok());
        assert!(check_job_id("../../etc/passwd-000000000000000000000").is_err());
    }

    #[test]
    fn nvidia_smi_rows_are_parsed() {
        let gpus = parse_nvidia_smi("0, NVIDIA GB10, 122880, 580.95\n");
        assert_eq!(gpus[0]["name"], "NVIDIA GB10");
        assert_eq!(gpus[0]["memory_total_mb"], 122880);
        assert!(parse_nvidia_smi("garbage").is_empty());
    }

    #[test]
    fn a_tail_never_splits_a_character() {
        assert_eq!(tail("abcdé", 1), "");
        assert_eq!(tail("abcdé", 2), "é");
        assert_eq!(tail("abc", 10), "abc");
    }
}
