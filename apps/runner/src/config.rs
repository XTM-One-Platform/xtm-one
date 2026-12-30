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

//! Persistent runner configuration.
//!
//! Split deliberately from the credential: non-secret state (which server, this
//! machine's runner id, tuning) lives in a JSON file under the OS config dir;
//! the `run-` credential goes to the OS keychain ([`crate::credential`], with a
//! 0600 file fallback on hosts that have none). That way a config file is safe
//! to inspect and back up, and the secret is never mixed into it.

use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};

const QUALIFIER: &str = "one";
const ORGANIZATION: &str = "Filigran";
const APPLICATION: &str = "xtm-one-runner";

/// The persisted, non-secret runner configuration.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RunnerConfig {
    /// Base URL of the XTM One platform, e.g. `https://one.filigran.io`.
    pub server_url: String,
    /// This machine's runner id (returned at enrollment).
    pub runner_id: String,
    /// Human-friendly runner name (server-assigned or the machine hostname).
    /// Non-secret, display-only - surfaced in the GUI overview and tray tooltip.
    #[serde(default)]
    pub name: Option<String>,
    /// OS family reported at enrollment: `windows` | `macos` | `linux`.
    pub platform: String,
    /// Heartbeat cadence the server told us to use (seconds).
    #[serde(default = "default_heartbeat")]
    pub heartbeat_interval_seconds: u64,
    /// Long-poll hold time the server told us to use (seconds).
    #[serde(default = "default_long_poll")]
    pub long_poll_timeout_seconds: u64,
    /// CDP endpoint of a browser the person started, driven only when the
    /// runner attaches ([`RunnerConfig::attaches_browser`], feature = "browser").
    #[serde(default = "default_cdp_url")]
    pub cdp_url: String,
    /// Drive the browser the person started at `cdp_url` instead of the one
    /// the runner launches on a profile of its own
    /// (`capabilities::managed_browser`). Read it through
    /// [`RunnerConfig::attaches_browser`]: `None` is a config written before
    /// this field, which attached to `cdp_url` whatever it held.
    #[serde(default)]
    pub attach_browser: Option<bool>,
    /// Whether the runner may apply signature-verified self-updates on its own.
    /// Default true: a fleet of thousands stays current without operator touch.
    /// Set false (edit config.json) to only LOG that a newer build exists and
    /// update out-of-band. Signature verification is enforced either way — this
    /// only governs auto-*apply*, never whether an unsigned build is trusted.
    #[serde(default = "default_auto_update")]
    pub auto_update: bool,
    /// Whether the GUI app registers itself to start at login. Stored here
    /// (and not only read back from the OS autostart entry) so the desktop app
    /// can re-apply it on every launch - an upgrade moves the executable on
    /// Windows, and re-applying rewrites the entry's path.
    ///
    /// `None` is a config written by a build without this field, which kept this choice
    /// only in the OS entry: the GUI reads that entry once at launch (it is
    /// registered under the technical name the old build used too) and records
    /// what it says, so a person who had turned autostart OFF is not turned
    /// back on by the upgrade. Enrollment writes `Some(true)` - the historical
    /// default.
    #[serde(default)]
    pub launch_at_login: Option<bool>,
    /// Local services a training job pauses (#3862), set by hand in this file:
    /// the platform never sends a command to run. On a machine that also
    /// serves a model, the inference server holds the GPU memory a job needs.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub training_pause: Option<TrainingPause>,
}

/// The commands run around each training job, each an argv run as is, without
/// a shell: `before` once the job's files are ready and before its container
/// starts, `after` once the job has ended, whatever its status, and also when
/// a `before` command failed (it may have stopped part of what it pauses).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct TrainingPause {
    #[serde(default)]
    pub before: Vec<Vec<String>>,
    #[serde(default)]
    pub after: Vec<Vec<String>>,
    /// The most one command may take before it is stopped and counted failed.
    #[serde(default = "default_pause_timeout")]
    pub timeout_seconds: u64,
}

fn default_pause_timeout() -> u64 {
    600
}

/// The browsers `browser_control` may drive ([`RunnerConfig::browser_target`]).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BrowserTarget {
    /// The folder holding the profiles of the runner's own browser, one per
    /// person, each kept across launches.
    pub profiles_dir: PathBuf,
    /// The DevTools URL of a browser the person started, driven for every
    /// command; `None`: the runner's own browser.
    pub attach_url: Option<String>,
}

fn default_heartbeat() -> u64 {
    30
}

fn default_long_poll() -> u64 {
    25
}

fn default_cdp_url() -> String {
    "http://127.0.0.1:9222".to_string()
}

fn default_auto_update() -> bool {
    true
}

/// Whether the runner's own browser opens a window a person can sign in to: a
/// desktop build with a browser to launch, a display, and not run as root
/// (where it refuses to launch).
#[cfg(feature = "browser")]
fn own_browser_shows() -> bool {
    cfg!(feature = "desktop")
        && has_display()
        && !crate::capabilities::managed_browser::runs_as_root()
        && crate::capabilities::managed_browser::can_launch()
}

/// Linux: a graphical session to open a window on (`DISPLAY` or
/// `WAYLAND_DISPLAY`); macOS and Windows always have one.
#[cfg(feature = "browser")]
fn has_display() -> bool {
    !cfg!(target_os = "linux")
        || ["DISPLAY", "WAYLAND_DISPLAY"]
            .iter()
            .any(|var| std::env::var_os(var).is_some_and(|value| !value.is_empty()))
}

#[cfg(not(feature = "browser"))]
fn own_browser_shows() -> bool {
    false
}

impl RunnerConfig {
    /// The directory holding the config file (created on demand).
    pub fn config_dir() -> Result<PathBuf> {
        let dirs = directories::ProjectDirs::from(QUALIFIER, ORGANIZATION, APPLICATION)
            .context("could not resolve an OS config directory")?;
        Ok(dirs.config_dir().to_path_buf())
    }

    /// The directory for this machine's local data (training jobs, created on
    /// demand by their users).
    pub fn data_dir() -> Result<PathBuf> {
        let dirs = directories::ProjectDirs::from(QUALIFIER, ORGANIZATION, APPLICATION)
            .context("could not resolve an OS data directory")?;
        Ok(dirs.data_local_dir().to_path_buf())
    }

    fn config_path() -> Result<PathBuf> {
        Ok(Self::config_dir()?.join("config.json"))
    }

    /// The browser `browser_control` drives: the runner's own, launched on a
    /// profile under the per-user local data directory (`%LOCALAPPDATA%` on
    /// Windows), or the one the person started at `cdp_url`.
    pub fn browser_target(&self) -> Result<BrowserTarget> {
        Ok(BrowserTarget {
            profiles_dir: Self::browser_profiles_dir()?,
            attach_url: self.attaches_browser().then(|| self.cdp_url.clone()),
        })
    }

    /// Whether `browser_control` drives the browser at `cdp_url` (a DevTools
    /// port open) instead of the runner's own (none). Without the setting,
    /// only where nobody could sign in to the runner's own browser.
    pub fn attaches_browser(&self) -> bool {
        self.attach_browser.unwrap_or_else(|| !own_browser_shows())
    }

    /// A config written before `attach_browser` existed gets the choice
    /// [`Self::attaches_browser`] makes for it, once: written down, it no longer
    /// follows the browsers installed or the environment of a later start.
    /// Made where commands are served (`daemon::serve`), never by a command
    /// such as `status` run from a shell with another environment. Answers
    /// whether it changed.
    pub(crate) fn settle_browser_choice(&mut self) -> bool {
        if self.attach_browser.is_some() {
            return false;
        }
        self.attach_browser = Some(self.attaches_browser());
        true
    }

    /// Where the runner's own browser keeps its profiles: `browser-profiles`
    /// under the per-user local data folder (`%LOCALAPPDATA%` on Windows).
    pub fn browser_profiles_dir() -> Result<PathBuf> {
        let dirs = directories::ProjectDirs::from(QUALIFIER, ORGANIZATION, APPLICATION)
            .context("could not resolve an OS local data directory")?;
        Ok(dirs.data_local_dir().join("browser-profiles"))
    }

    /// Delete the profiles of the runner's own browser, with every sign-in in
    /// them: an unenrolled machine keeps none for the next instance it joins.
    pub fn delete_browser_profiles() {
        let Ok(dir) = Self::browser_profiles_dir() else {
            return;
        };
        if let Err(err) = std::fs::remove_dir_all(&dir) {
            if err.kind() != std::io::ErrorKind::NotFound {
                tracing::warn!(
                    "could not delete the browser profiles at {}: {err}",
                    dir.display()
                );
            }
        }
    }

    /// Load the persisted config, or `None` if the runner is not yet enrolled.
    pub fn load() -> Result<Option<Self>> {
        let path = Self::config_path()?;
        if !path.exists() {
            return Ok(None);
        }
        let raw = std::fs::read_to_string(&path)
            .with_context(|| format!("reading config at {}", path.display()))?;
        let cfg: RunnerConfig = serde_json::from_str(&raw)
            .with_context(|| format!("parsing config at {}", path.display()))?;
        Ok(Some(cfg))
    }

    /// Persist the config (pretty JSON, 0600 on unix).
    pub fn save(&self) -> Result<()> {
        let dir = Self::config_dir()?;
        std::fs::create_dir_all(&dir)
            .with_context(|| format!("creating config dir {}", dir.display()))?;
        let path = Self::config_path()?;
        let raw = serde_json::to_string_pretty(self)?;
        std::fs::write(&path, raw)
            .with_context(|| format!("writing config at {}", path.display()))?;
        restrict_permissions(&path);
        Ok(())
    }

    /// Remove the persisted config (used by `reset`).
    pub fn delete() -> Result<()> {
        let path = Self::config_path()?;
        if path.exists() {
            std::fs::remove_file(&path)
                .with_context(|| format!("removing config at {}", path.display()))?;
        }
        Ok(())
    }

    /// Normalized base URL without a trailing slash.
    pub fn base_url(&self) -> String {
        self.server_url.trim_end_matches('/').to_string()
    }

    /// REST base, e.g. `https://host/api/v1/runners`.
    pub fn api_base(&self) -> String {
        format!("{}/api/v1/runners", self.base_url())
    }

    /// WebSocket connect URL.
    ///
    /// The `run-` credential is NOT in the URL: it travels in an
    /// `Authorization: Bearer` header set by the transport, because query
    /// strings are routinely retained by reverse proxies, load balancers and
    /// access logs, and this credential grants OS control. The runner `version`
    /// DOES ride the query string (it is not sensitive) so the server can gate
    /// an out-of-date runner on the WS fast path, exactly as the long-poll
    /// `?version=` parameter does. `process` says this runner confirms its
    /// commands, and under which name ([`crate::executor::Executor::process_id`]).
    pub fn ws_connect_url(&self, version: &str, process_id: &str) -> String {
        let base = self.base_url();
        let ws = if let Some(rest) = base.strip_prefix("https://") {
            format!("wss://{rest}")
        } else if let Some(rest) = base.strip_prefix("http://") {
            format!("ws://{rest}")
        } else {
            base
        };
        let version = urlencode(version);
        let process = urlencode(process_id);
        format!("{ws}/api/v1/runners/connect?version={version}&process={process}")
    }
}

/// Minimal percent-encoding for a query parameter value (belt-and-braces for
/// the `version` string, which is a dotted-int build version).
fn urlencode(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for byte in value.bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(byte as char)
            }
            _ => out.push_str(&format!("%{byte:02X}")),
        }
    }
    out
}

#[cfg(unix)]
pub(crate) fn restrict_permissions(path: &Path) {
    use std::os::unix::fs::PermissionsExt;
    if let Ok(meta) = std::fs::metadata(path) {
        let mut perms = meta.permissions();
        perms.set_mode(0o600);
        let _ = std::fs::set_permissions(path, perms);
    }
}

#[cfg(not(unix))]
pub(crate) fn restrict_permissions(_path: &Path) {
    // Windows: the file inherits the user profile's ACL, which is per-user.
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config(extra: serde_json::Value) -> RunnerConfig {
        let mut raw = serde_json::json!({
            "server_url": "https://one.example",
            "runner_id": "r1",
            "platform": "linux",
        });
        raw.as_object_mut()
            .unwrap()
            .extend(extra.as_object().unwrap().clone());
        serde_json::from_value(raw).unwrap()
    }

    #[test]
    fn a_training_pause_is_read_with_its_default_timeout_and_absent_by_default() {
        assert_eq!(config(serde_json::json!({})).training_pause, None);
        let pause = config(serde_json::json!({"training_pause": {
            "before": [["systemctl", "--user", "stop", "llm"]],
            "after": [["systemctl", "--user", "start", "llm"]],
        }}))
        .training_pause
        .unwrap();
        assert_eq!(
            pause.before,
            vec![vec!["systemctl", "--user", "stop", "llm"]]
        );
        assert_eq!(pause.after.len(), 1);
        assert_eq!(pause.timeout_seconds, 600);
    }

    #[test]
    fn a_config_written_before_the_choice_attaches_only_where_nobody_could_sign_in() {
        // A desktop build with a browser to launch moves to its own browser,
        // with no DevTools port; elsewhere the install keeps its browser.
        for extra in [
            serde_json::json!({}),
            serde_json::json!({"cdp_url": "http://127.0.0.1:9222"}),
            serde_json::json!({"cdp_url": "http://chrome:9222"}),
        ] {
            assert_eq!(config(extra).attaches_browser(), !own_browser_shows());
        }
    }

    #[test]
    fn the_choice_of_a_config_written_before_it_is_settled_once() {
        let mut legacy = config(serde_json::json!({}));
        assert!(legacy.settle_browser_choice(), "written down");
        assert_eq!(legacy.attach_browser, Some(!own_browser_shows()));
        assert!(!legacy.settle_browser_choice(), "never recomputed");
        let mut chosen = config(serde_json::json!({"attach_browser": true}));
        assert!(!chosen.settle_browser_choice());
        assert_eq!(chosen.attach_browser, Some(true));
    }

    #[test]
    fn the_choice_once_made_wins_over_the_url() {
        let choice = |attach: bool, url: &str| {
            config(serde_json::json!({"attach_browser": attach, "cdp_url": url})).attaches_browser()
        };
        assert!(choice(true, "http://127.0.0.1:9222"));
        assert!(!choice(false, "http://chrome:9222"));
    }
}
