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

//! The browser the runner launches and owns for `browser_control`
//! (feature = "browser"): the default, unless the person chose to attach to a
//! browser they started (`attach_browser` in the config).
//!
//! - **Profile**: every launch gets a NEW, EMPTY profile in the runner's own
//!   local data folder (`browser-profiles/` under the per-user local app data:
//!   `%LOCALAPPDATA%` on Windows, whose ACL is the user's; `0700` on macOS and
//!   Linux), never the person's everyday profile. The person signs in there
//!   when a task needs a session.
//! - **DevTools**: the browser starts with `--remote-debugging-pipe`, so it
//!   opens no port. It speaks CDP over two pipes only the runner holds (fds 3
//!   and 4 on macOS and Linux, the handles `--remote-debugging-io-pipes` names
//!   on Windows). The CDP client (chromiumoxide) speaks WebSocket only, so a
//!   relay joins the two: it listens on a loopback port for the ONE connection
//!   the runner makes, at a path holding a 256-bit secret kept in memory, and
//!   refuses any other. It stops listening as soon as that connection is made.
//! - **Lifetime**: the browser and its profile end together, on `close`, after
//!   [`IDLE_CLOSE`] without a browser command, when the browser exits (its
//!   window closed: the next command launches a new one), and when the runner
//!   stops ([`end_all_now`] for an exit that runs no destructor). A profile a
//!   crash left behind is removed when the runner starts ([`Profiles::sweep`]).

use std::ffi::OsStr;
use std::fs::File;
use std::io::{Read, Write};
use std::net::Ipv4Addr;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use anyhow::{anyhow, Context, Result};
use chromiumoxide::browser::Browser;
use chromiumoxide::Handler;
use futures_util::{SinkExt, StreamExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::process::{Child, Command};
use tokio::sync::mpsc;
use tokio_tungstenite::tungstenite::handshake::server::{ErrorResponse, Request, Response};
use tokio_tungstenite::tungstenite::http::StatusCode;
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::WebSocketStream;

use crate::capabilities::shell::{kill_tree, kill_tree_now, own_process_group};

/// The runner's browser closes, and its profile is deleted, after this long
/// without a browser command.
pub(crate) const IDLE_CLOSE: Duration = Duration::from_secs(10 * 60);
/// How long a launch may take, from the spawn to the first CDP answer.
pub(crate) const LAUNCH_TIMEOUT: Duration = Duration::from_secs(30);
/// How long a browser asked to close may take to exit before it is killed.
const EXIT_TIMEOUT: Duration = Duration::from_secs(5);
/// How long a connection to the relay may take to complete its handshake: a
/// connection that never finishes it cannot hold the relay up.
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(5);
/// How long a profile folder is retried for removal while the browser's
/// processes release it (Windows keeps a file of an ending process locked).
const REMOVAL_BUDGET: Duration = Duration::from_secs(10);
/// Every profile folder the runner creates starts with this; the sweep
/// removes nothing else.
const PROFILE_PREFIX: &str = "profile-";

/// The browser's flags besides the pipe and the profile. chromiumoxide's own
/// defaults are not used: they store passwords in clear (`--password-store=basic`)
/// and encrypt cookies with a fixed key on macOS (`--use-mock-keychain`).
const BROWSER_ARGS: &[&str] = &[
    "--remote-debugging-pipe",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-sync",
    // The "controlled by automated test software" bar: the person sees which
    // window the agent drives.
    "--enable-automation",
];

const NO_BROWSER: &str = "no Chrome or Edge was found on this machine: install one (or set \
     the CHROME environment variable to its executable), or attach to a browser you \
     started (\"Use a browser I started\" in the app's settings; `attach_browser` in a \
     headless runner's config.json)";

/// The folder holding the profiles of the browsers the runner launches.
#[derive(Debug, Clone)]
pub(crate) struct Profiles {
    root: PathBuf,
}

impl Profiles {
    pub(crate) fn new(root: PathBuf) -> Self {
        Self { root }
    }

    /// Remove the profiles a runner that stopped without closing its browser
    /// left behind (a crash, a forced quit). Only folders this module names,
    /// and never one a browser still uses: one this process runs, or one whose
    /// browser holds its lock (another runner process on the machine).
    pub(crate) fn sweep(&self) {
        let Ok(entries) = std::fs::read_dir(&self.root) else {
            return;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            if !is_profile_name(&entry.file_name()) || is_running(&path) || in_use(&path) {
                continue;
            }
            if let Err(err) = std::fs::remove_dir_all(&path) {
                tracing::warn!(
                    "browser_control: could not remove the leftover profile {}: {err}",
                    path.display()
                );
            }
        }
    }

    /// A new, empty profile folder only its owner can open.
    fn create(&self) -> Result<PathBuf> {
        private_dir_all(&self.root).with_context(|| format!("creating {}", self.root.display()))?;
        let path = self.root.join(format!(
            "{PROFILE_PREFIX}{}",
            hex::encode(random_bytes::<8>()?)
        ));
        private_dir(&path).with_context(|| format!("creating {}", path.display()))?;
        Ok(path)
    }
}

fn is_profile_name(name: &OsStr) -> bool {
    name.to_str()
        .is_some_and(|name| name.starts_with(PROFILE_PREFIX))
}

/// Whether a running browser holds the profile: on macOS and Linux its
/// `SingletonLock` link names a live process (`<host>-<pid>`).
#[cfg(unix)]
fn in_use(profile: &Path) -> bool {
    let Ok(target) = std::fs::read_link(profile.join("SingletonLock")) else {
        return false;
    };
    let Some(pid) = target
        .to_str()
        .and_then(|target| target.rsplit('-').next())
        .and_then(|pid| pid.parse::<i32>().ok())
        .filter(|pid| *pid > 0)
    else {
        return false;
    };
    // SAFETY: kill(2) with signal 0 only checks the process exists.
    let alive = unsafe { libc::kill(pid, 0) } == 0;
    alive || std::io::Error::last_os_error().raw_os_error() == Some(libc::EPERM)
}

/// Windows: a running browser keeps its profile's `lockfile` open, so it
/// cannot be deleted.
#[cfg(windows)]
fn in_use(profile: &Path) -> bool {
    match std::fs::remove_file(profile.join("lockfile")) {
        Ok(()) => false,
        Err(err) => err.kind() != std::io::ErrorKind::NotFound,
    }
}

#[cfg(not(any(unix, windows)))]
fn in_use(_profile: &Path) -> bool {
    false
}

#[cfg(unix)]
fn private_dir_all(path: &Path) -> std::io::Result<()> {
    use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(path)?;
    // An existing folder keeps its mode through `create`: set it.
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o700))
}

#[cfg(unix)]
fn private_dir(path: &Path) -> std::io::Result<()> {
    use std::os::unix::fs::DirBuilderExt;
    std::fs::DirBuilder::new().mode(0o700).create(path)
}

/// Windows: the folder inherits the ACL of the user's local app data, which
/// grants the user (and SYSTEM and the administrators) only.
#[cfg(not(unix))]
fn private_dir_all(path: &Path) -> std::io::Result<()> {
    std::fs::create_dir_all(path)
}

#[cfg(not(unix))]
fn private_dir(path: &Path) -> std::io::Result<()> {
    std::fs::create_dir(path)
}

fn random_bytes<const N: usize>() -> Result<[u8; N]> {
    let mut bytes = [0u8; N];
    getrandom::getrandom(&mut bytes).map_err(|e| anyhow!("reading random bytes: {e}"))?;
    Ok(bytes)
}

/// The profiles of the browsers this process launched, kept until each folder
/// is gone, with the browser's process id while it may run: [`end_all_now`]
/// ends what is left, and the sweep skips them.
struct Running {
    pid: Option<u32>,
    profile: PathBuf,
}

static RUNNING: Mutex<Vec<Running>> = Mutex::new(Vec::new());

fn remember(pid: Option<u32>, profile: &Path) {
    if let Ok(mut running) = RUNNING.lock() {
        running.push(Running {
            pid,
            profile: profile.to_path_buf(),
        });
    }
}

/// The browser of `profile` is gone: never signal its pid again (it may be
/// reused), but keep the profile listed until it is removed.
fn ended(profile: &Path) {
    if let Ok(mut running) = RUNNING.lock() {
        for entry in running.iter_mut().filter(|entry| entry.profile == profile) {
            entry.pid = None;
        }
    }
}

fn forget(profile: &Path) {
    if let Ok(mut running) = RUNNING.lock() {
        running.retain(|entry| entry.profile != profile);
    }
}

fn is_running(profile: &Path) -> bool {
    RUNNING
        .lock()
        .is_ok_and(|running| running.iter().any(|entry| entry.profile == profile))
}

/// End every browser this process launched and remove its profile, now and
/// synchronously, the ones whose removal is under way included: for an exit
/// that runs no destructor, or would end a removal thread mid-way (the
/// desktop app's quit and update restart, the end of `run`).
pub fn end_all_now() {
    let running: Vec<(Option<u32>, PathBuf)> = RUNNING
        .lock()
        .map(|running| {
            running
                .iter()
                .map(|entry| (entry.pid, entry.profile.clone()))
                .collect()
        })
        .unwrap_or_default();
    for (pid, profile) in running {
        if let Some(pid) = pid {
            kill_tree_now(pid);
        }
        remove_profile(&profile, Duration::from_secs(3));
        forget(&profile);
    }
}

/// A browser the runner launched: its process, the relay to its pipe and its
/// profile, ended together. Dropping it kills the browser and removes the
/// profile on a thread; [`Launched::end`] lets a browser asked to close exit
/// and removes the profile before it returns.
pub(crate) struct Launched {
    /// Taken by the drop, which ends it on a thread.
    child: Option<Child>,
    pid: Option<u32>,
    relay: tokio::task::JoinHandle<()>,
    profile: PathBuf,
    /// The browser launched: `chrome`, `edge`, `chromium`, or `CHROME` (the
    /// environment variable's executable).
    pub(crate) browser: &'static str,
    removed: bool,
}

impl Launched {
    /// Wait for the browser, asked to close, to exit; kill it past
    /// [`EXIT_TIMEOUT`]; then remove its profile. Answers whether it is gone.
    pub(crate) async fn end(mut self) -> bool {
        if let Some(child) = self.child.as_mut() {
            if tokio::time::timeout(EXIT_TIMEOUT, child.wait())
                .await
                .is_err()
            {
                kill_tree(self.pid, child).await;
                let _ = tokio::time::timeout(EXIT_TIMEOUT, child.wait()).await;
            }
        }
        self.relay.abort();
        ended(&self.profile);
        let profile = self.profile.clone();
        let removed = tokio::task::spawn_blocking(move || remove_profile(&profile, REMOVAL_BUDGET))
            .await
            .unwrap_or(false);
        if removed {
            forget(&self.profile);
            self.removed = true;
        }
        removed
    }

    /// Whether the browser process is gone.
    pub(crate) fn exited(&mut self) -> bool {
        self.child
            .as_mut()
            .is_none_or(|child| matches!(child.try_wait(), Ok(Some(_)) | Err(_)))
    }
}

impl Drop for Launched {
    fn drop(&mut self) {
        if self.removed {
            return;
        }
        self.relay.abort();
        let (child, pid) = (self.child.take(), self.pid);
        ended(&self.profile);
        let profile = self.profile.clone();
        // Off the async runtime, which a drop may run on: ending the process
        // tree waits for `taskkill` on Windows, and the browser's processes may
        // hold the folder for a moment after the kill. The profile stays
        // listed until it is gone, so an exit meanwhile still removes it
        // (`end_all_now`).
        std::thread::spawn(move || {
            if let Some(mut child) = child {
                // The tree first: on Windows it is found from the browser's pid.
                if !matches!(child.try_wait(), Ok(Some(_))) {
                    if let Some(pid) = pid {
                        kill_tree_now(pid);
                    }
                    let _ = child.start_kill();
                }
            }
            if remove_profile(&profile, REMOVAL_BUDGET) {
                forget(&profile);
            }
        });
    }
}

/// Remove a profile folder, retried within `budget` while it is still held.
/// Answers whether it is gone.
fn remove_profile(path: &Path, budget: Duration) -> bool {
    let deadline = std::time::Instant::now() + budget;
    loop {
        match std::fs::remove_dir_all(path) {
            Ok(()) => return true,
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => return true,
            Err(err) if std::time::Instant::now() >= deadline => {
                tracing::warn!(
                    "browser_control: could not remove the profile {} ({err}); the next \
                     runner start removes it",
                    path.display()
                );
                return false;
            }
            Err(_) => std::thread::sleep(Duration::from_millis(200)),
        }
    }
}

/// Whether this machine has a browser the runner can launch: the `CHROME`
/// environment variable's executable, or an installed Chrome, Edge or
/// Chromium. A server that only reaches a browser elsewhere (a sidecar
/// container) has none.
pub(crate) fn can_launch() -> bool {
    std::env::var_os("CHROME").is_some_and(|path| PathBuf::from(path).is_file())
        || !crate::host_facts::launchable_browsers().is_empty()
}

/// The browser to launch: the `CHROME` environment variable's executable,
/// else the first installed Chrome, Edge or Chromium (the host facts' list)
/// whose remote debugging no policy turns off.
fn pick_browser() -> Result<(&'static str, PathBuf)> {
    if let Some(path) = std::env::var_os("CHROME").map(PathBuf::from) {
        if path.is_file() {
            return Ok(("CHROME", path));
        }
    }
    let mut blocked = Vec::new();
    for (name, path) in crate::host_facts::launchable_browsers() {
        match crate::capabilities::browser::policy_block_of(name) {
            Some(block) => blocked.push(block),
            None => return Ok((name, path)),
        }
    }
    if blocked.is_empty() {
        Err(anyhow!(NO_BROWSER))
    } else {
        Err(anyhow!(
            "{}: the runner cannot drive it. Ask the administrator to allow it, or attach \
             to a browser you started (\"Use a browser I started\" in the app's settings)",
            blocked.join("; ")
        ))
    }
}

/// Launch a browser on a new profile and connect the CDP client to it through
/// the relay. The browser is ended, and its profile removed, if any step fails.
pub(crate) async fn launch(profiles: &Profiles) -> Result<(Browser, Handler, Launched)> {
    let (browser, executable) = pick_browser()?;
    let profile = profiles.create()?;

    let spawned = pipes::Pipes::create().and_then(|pipes| {
        let mut command = Command::new(&executable);
        command
            .args(browser_args(&profile))
            .args(pipes.child_args())
            .arg("about:blank")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .kill_on_drop(true);
        own_process_group(&mut command);
        pipes.spawn(command)
    });
    let (child, to_browser, from_browser) = match spawned {
        Ok(spawned) => spawned,
        Err(err) => {
            remove_profile(&profile, Duration::ZERO);
            return Err(anyhow::Error::from(err)
                .context(format!("starting the browser {}", executable.display())));
        }
    };
    let pid = child.id();
    remember(pid, &profile);
    let mut launched = Launched {
        child: Some(child),
        pid,
        relay: tokio::spawn(async {}),
        profile,
        browser,
        removed: false,
    };
    let (url, relay) = start_relay(to_browser, from_browser).await?;
    launched.relay = relay;
    let (cdp, handler) = Browser::connect(url)
        .await
        .map_err(|e| anyhow!("connecting to the browser the runner launched: {e}"))?;
    Ok((cdp, handler, launched))
}

fn browser_args(profile: &Path) -> Vec<String> {
    let mut args: Vec<String> = BROWSER_ARGS.iter().map(|arg| arg.to_string()).collect();
    args.push(format!("--user-data-dir={}", profile.display()));
    if cfg!(not(feature = "desktop")) {
        // The headless flavor runs on servers and in containers: no display,
        // and a `/dev/shm` too small for a page (Docker gives 64 MB).
        args.push("--headless=new".to_string());
        args.push("--disable-dev-shm-usage".to_string());
    }
    #[cfg(target_os = "linux")]
    {
        // SAFETY: geteuid(2) has no failure mode and reads no memory.
        if unsafe { libc::geteuid() } == 0 {
            // The browser refuses to start as root with its sandbox on.
            args.push("--no-sandbox".to_string());
        }
    }
    args
}

/// Start the relay between the CDP client and the browser's pipes. Answers
/// the WebSocket URL to connect to (a loopback port and a secret path) and the
/// relay's task.
async fn start_relay(
    to_browser: File,
    from_browser: File,
) -> Result<(String, tokio::task::JoinHandle<()>)> {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
        .await
        .context("opening the browser relay")?;
    let port = listener
        .local_addr()
        .context("reading the browser relay's port")?
        .port();
    let path = format!("/devtools/browser/{}", hex::encode(random_bytes::<32>()?));
    let url = format!("ws://127.0.0.1:{port}{path}");
    let task = tokio::spawn(async move {
        let Some(socket) = accept_one(listener, path).await else {
            return;
        };
        relay(socket, to_browser, from_browser).await;
    });
    Ok((url, task))
}

/// The first connection that completes the handshake at `path`; every other
/// one is refused. The listener is closed when this returns.
async fn accept_one(listener: TcpListener, path: String) -> Option<WebSocketStream<TcpStream>> {
    let (accepted_tx, mut accepted_rx) = mpsc::channel(1);
    // Each handshake runs on its own, bounded: a connection that stalls cannot
    // hold up the runner's own. Dropping the set ends those still running.
    let mut handshakes = tokio::task::JoinSet::new();
    let deadline = tokio::time::sleep(LAUNCH_TIMEOUT);
    tokio::pin!(deadline);
    loop {
        tokio::select! {
            connection = listener.accept() => {
                let Ok((stream, _)) = connection else { return None };
                let (accepted_tx, path) = (accepted_tx.clone(), path.clone());
                handshakes.spawn(async move {
                    if let Ok(Ok(socket)) =
                        tokio::time::timeout(HANDSHAKE_TIMEOUT, handshake(stream, &path)).await
                    {
                        let _ = accepted_tx.send(socket).await;
                    }
                });
            }
            Some(socket) = accepted_rx.recv() => return Some(socket),
            () = &mut deadline => return None,
        }
    }
}

/// Complete a WebSocket handshake whose path is the relay's secret one;
/// refuse any other with 403.
async fn handshake(stream: TcpStream, path: &str) -> Result<WebSocketStream<TcpStream>> {
    // The error type is the one tungstenite's handshake callback returns.
    #[allow(clippy::result_large_err)]
    let check = |request: &Request, response: Response| {
        if constant_time_eq(request.uri().path().as_bytes(), path.as_bytes()) {
            Ok(response)
        } else {
            let mut refusal = ErrorResponse::new(None);
            *refusal.status_mut() = StatusCode::FORBIDDEN;
            Err(refusal)
        }
    };
    let config = WebSocketConfig {
        // A screenshot is one message of several megabytes.
        max_message_size: None,
        max_frame_size: None,
        ..Default::default()
    };
    Ok(tokio_tungstenite::accept_hdr_async_with_config(stream, check, Some(config)).await?)
}

/// Equal in a time that does not depend on where the two first differ.
fn constant_time_eq(left: &[u8], right: &[u8]) -> bool {
    left.len() == right.len()
        && left
            .iter()
            .zip(right)
            .fold(0u8, |diff, (a, b)| diff | (a ^ b))
            == 0
}

/// Carry the CDP messages between the WebSocket and the browser's pipes until
/// either side ends.
async fn relay(socket: WebSocketStream<TcpStream>, to_browser: File, from_browser: File) {
    // The pipes are blocking files: one thread writes, one reads.
    let (to_tx, to_rx) = std::sync::mpsc::channel::<Vec<u8>>();
    std::thread::spawn(move || write_messages(to_browser, to_rx));
    let (from_tx, mut from_rx) = mpsc::channel::<String>(256);
    let stop = Arc::new(AtomicBool::new(false));
    let reader = std::thread::spawn({
        let stop = Arc::clone(&stop);
        move || read_messages(from_browser, from_tx, &stop)
    });
    let _reader = StopReader {
        thread: reader,
        stop,
    };

    let (mut sink, mut stream) = socket.split();
    loop {
        tokio::select! {
            incoming = stream.next() => match incoming {
                Some(Ok(Message::Text(text))) => {
                    if to_tx.send(text.into_bytes()).is_err() {
                        break;
                    }
                }
                Some(Ok(Message::Binary(bytes))) => {
                    if to_tx.send(bytes).is_err() {
                        break;
                    }
                }
                Some(Ok(Message::Ping(_) | Message::Pong(_) | Message::Frame(_))) => {}
                Some(Ok(Message::Close(_)) | Err(_)) | None => break,
            },
            outgoing = from_rx.recv() => match outgoing {
                Some(text) => {
                    if sink.send(Message::Text(text)).await.is_err() {
                        break;
                    }
                }
                // The browser closed its end: it exited.
                None => break,
            },
        }
    }
    // Ends the writer thread, which closes the browser's input pipe.
    drop(to_tx);
    let _ = sink.close().await;
}

/// Write each message to the browser, NUL-terminated, until the relay ends.
fn write_messages(mut pipe: File, messages: std::sync::mpsc::Receiver<Vec<u8>>) {
    for mut message in messages {
        message.push(0);
        if pipe.write_all(&message).is_err() {
            return;
        }
    }
}

/// Read the browser's NUL-terminated messages until it closes its end.
/// Stops the thread reading the browser's pipe when the relay ends, aborted
/// or not. Its read otherwise waits for the end of the pipe, which does not
/// come while another process holds the browser's end of it: one the runner
/// started on another thread while the browser was launched, on Windows, where
/// the browser's ends are inheritable for that moment ([`pipes`]).
struct StopReader {
    thread: std::thread::JoinHandle<()>,
    stop: Arc<AtomicBool>,
}

impl Drop for StopReader {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if !self.thread.is_finished() {
            pipes::cancel_read(&self.thread);
        }
    }
}

fn read_messages(mut pipe: File, messages: mpsc::Sender<String>, stop: &AtomicBool) {
    let mut framer = Framer::default();
    let mut chunk = vec![0u8; 64 * 1024];
    loop {
        if stop.load(Ordering::SeqCst) {
            return;
        }
        let read = match pipe.read(&mut chunk) {
            Ok(0) | Err(_) => return,
            Ok(read) => read,
        };
        for message in framer.push(&chunk[..read]) {
            if messages.blocking_send(message).is_err() {
                return;
            }
        }
    }
}

/// Splits the bytes read from a pipe into the NUL-terminated messages they
/// complete; an incomplete one waits for the next read.
#[derive(Default)]
struct Framer {
    pending: Vec<u8>,
}

impl Framer {
    fn push(&mut self, chunk: &[u8]) -> Vec<String> {
        let mut messages = Vec::new();
        let mut rest = chunk;
        while let Some(end) = rest.iter().position(|byte| *byte == 0) {
            self.pending.extend_from_slice(&rest[..end]);
            let message = std::mem::take(&mut self.pending);
            messages.push(String::from_utf8_lossy(&message).into_owned());
            rest = &rest[end + 1..];
        }
        self.pending.extend_from_slice(rest);
        messages
    }
}

/// The two pipes `--remote-debugging-pipe` reads and writes, and handing the
/// browser its ends.
#[cfg(unix)]
mod pipes {
    use std::fs::File;
    use std::io;
    use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};

    use tokio::process::{Child, Command};

    pub(super) struct Pipes {
        /// The browser reads its commands here (its fd 3).
        child_read: OwnedFd,
        /// The browser writes its answers and events here (its fd 4).
        child_write: OwnedFd,
        to_browser: File,
        from_browser: File,
    }

    impl Pipes {
        pub(super) fn create() -> io::Result<Self> {
            let (child_read, to_browser) = pipe()?;
            let (from_browser, child_write) = pipe()?;
            Ok(Self {
                child_read,
                child_write,
                to_browser: File::from(to_browser),
                from_browser: File::from(from_browser),
            })
        }

        /// The fds are fixed on macOS and Linux: no argument names them.
        pub(super) fn child_args(&self) -> Vec<String> {
            Vec::new()
        }

        /// Spawn the browser with its ends at fds 3 (it reads) and 4 (it
        /// writes); the runner keeps the other ends.
        pub(super) fn spawn(self, mut command: Command) -> io::Result<(Child, File, File)> {
            let (read, write) = (self.child_read.as_raw_fd(), self.child_write.as_raw_fd());
            // SAFETY: between fork and exec the closure only makes the
            // async-signal-safe calls fcntl(2), dup2(2) and close(2) on fds it
            // owns in the child. It copies both ends above 4 first, so neither
            // dup2 overwrites the other end; the copies carry no close-on-exec
            // flag, the originals do, and the copies are closed once moved.
            unsafe {
                command.pre_exec(move || {
                    let read_copy = libc::fcntl(read, libc::F_DUPFD, 10);
                    let write_copy = libc::fcntl(write, libc::F_DUPFD, 10);
                    if read_copy < 0
                        || write_copy < 0
                        || libc::dup2(read_copy, 3) < 0
                        || libc::dup2(write_copy, 4) < 0
                    {
                        return Err(io::Error::last_os_error());
                    }
                    libc::close(read_copy);
                    libc::close(write_copy);
                    Ok(())
                });
            }
            let child = command.spawn();
            // The browser's ends are its own now: closing them here lets the
            // runner see the end of the pipe when the browser exits.
            drop(self.child_read);
            drop(self.child_write);
            Ok((child?, self.to_browser, self.from_browser))
        }
    }

    /// A pipe (read end, write end), both close-on-exec: no other process the
    /// runner starts inherits them. On Linux they are opened so (pipe2(2)): a
    /// process another thread starts at that moment cannot get them either.
    #[cfg(target_os = "linux")]
    fn pipe() -> io::Result<(OwnedFd, OwnedFd)> {
        let mut fds = [0; 2];
        // SAFETY: pipe2(2) writes two fds into the two-int buffer it is given.
        if unsafe { libc::pipe2(fds.as_mut_ptr(), libc::O_CLOEXEC) } != 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: both fds were just opened by pipe2(2) and are owned here only.
        Ok(unsafe { (OwnedFd::from_raw_fd(fds[0]), OwnedFd::from_raw_fd(fds[1])) })
    }

    /// A pipe (read end, write end), both close-on-exec: no other process the
    /// runner starts inherits them. macOS has no pipe2(2): the flag is set
    /// right after, so a process another thread forks in between may get
    /// them; the pipe reader then ends when that process does.
    #[cfg(not(target_os = "linux"))]
    fn pipe() -> io::Result<(OwnedFd, OwnedFd)> {
        let mut fds = [0; 2];
        // SAFETY: pipe(2) writes two fds into the two-int buffer it is given.
        if unsafe { libc::pipe(fds.as_mut_ptr()) } != 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: both fds were just opened by pipe(2) and are owned here only.
        let (read, write) = unsafe { (OwnedFd::from_raw_fd(fds[0]), OwnedFd::from_raw_fd(fds[1])) };
        for fd in [&read, &write] {
            // SAFETY: fcntl(2) on an fd owned here; it reads no memory.
            if unsafe { libc::fcntl(fd.as_raw_fd(), libc::F_SETFD, libc::FD_CLOEXEC) } < 0 {
                return Err(io::Error::last_os_error());
            }
        }
        Ok((read, write))
    }

    /// Nothing to cancel: the browser's ends are never inheritable here but
    /// for the moment macOS takes to mark them ([`pipe`]), so the read ends
    /// with the browser, or with a process that took them by then.
    pub(super) fn cancel_read(_thread: &std::thread::JoinHandle<()>) {}
}

#[cfg(windows)]
mod pipes {
    use std::fs::File;
    use std::io;
    use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};

    use tokio::process::{Child, Command};
    use windows_sys::Win32::Foundation::{SetHandleInformation, HANDLE, HANDLE_FLAG_INHERIT};
    use windows_sys::Win32::System::Pipes::CreatePipe;
    use windows_sys::Win32::System::IO::CancelSynchronousIo;

    pub(super) struct Pipes {
        /// The browser reads its commands here.
        child_read: OwnedHandle,
        /// The browser writes its answers and events here.
        child_write: OwnedHandle,
        to_browser: File,
        from_browser: File,
    }

    impl Pipes {
        pub(super) fn create() -> io::Result<Self> {
            let (child_read, to_browser) = pipe()?;
            let (from_browser, child_write) = pipe()?;
            Ok(Self {
                child_read,
                child_write,
                to_browser: File::from(to_browser),
                from_browser: File::from(from_browser),
            })
        }

        /// The browser's ends, by handle value: the read one first.
        pub(super) fn child_args(&self) -> Vec<String> {
            vec![format!(
                "--remote-debugging-io-pipes={},{}",
                self.child_read.as_raw_handle() as usize,
                self.child_write.as_raw_handle() as usize
            )]
        }

        /// Spawn the browser with its two ends inherited. They are made
        /// inheritable only for this spawn and closed here right after it.
        pub(super) fn spawn(self, mut command: Command) -> io::Result<(Child, File, File)> {
            inheritable(&self.child_read)?;
            inheritable(&self.child_write)?;
            let child = command.spawn();
            drop(self.child_read);
            drop(self.child_write);
            Ok((child?, self.to_browser, self.from_browser))
        }
    }

    /// Cancel the read `thread` is blocked in. The browser's ends are
    /// inheritable for the moment of its launch: a process the runner starts
    /// on another thread then also gets them (std spawns with every
    /// inheritable handle, and offers no way to name the ones a child gets on
    /// a stable toolchain), and the read would wait until that process exits.
    pub(super) fn cancel_read(thread: &std::thread::JoinHandle<()>) {
        // SAFETY: the thread's handle stays open while its JoinHandle lives;
        // CancelSynchronousIo only ends the read the thread is blocked in.
        unsafe {
            CancelSynchronousIo(thread.as_raw_handle() as HANDLE);
        }
    }

    /// An anonymous pipe (read end, write end), neither inheritable.
    fn pipe() -> io::Result<(OwnedHandle, OwnedHandle)> {
        let mut read: HANDLE = std::ptr::null_mut();
        let mut write: HANDLE = std::ptr::null_mut();
        // SAFETY: CreatePipe writes the two handles into the locals it is
        // given; no security attributes, so neither end is inheritable.
        if unsafe { CreatePipe(&mut read, &mut write, std::ptr::null(), 0) } == 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: both handles were just created and are owned here only.
        Ok(unsafe {
            (
                OwnedHandle::from_raw_handle(read as _),
                OwnedHandle::from_raw_handle(write as _),
            )
        })
    }

    fn inheritable(handle: &OwnedHandle) -> io::Result<()> {
        // SAFETY: the handle is open and owned for the duration of the call.
        let done = unsafe {
            SetHandleInformation(
                handle.as_raw_handle() as HANDLE,
                HANDLE_FLAG_INHERIT,
                HANDLE_FLAG_INHERIT,
            )
        };
        if done == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_framer_splits_messages_on_nul_and_keeps_an_incomplete_one() {
        let mut framer = Framer::default();
        assert_eq!(
            framer.push(b"{\"id\":1}\0{\"id\":2}\0{\"id\""),
            ["{\"id\":1}", "{\"id\":2}"]
        );
        assert!(framer.push(b":3").is_empty());
        assert_eq!(framer.push(b"}\0"), ["{\"id\":3}"]);
        assert!(framer.push(b"").is_empty());
    }

    #[test]
    fn the_secret_path_compares_whole() {
        assert!(constant_time_eq(
            b"/devtools/browser/ab",
            b"/devtools/browser/ab"
        ));
        assert!(!constant_time_eq(
            b"/devtools/browser/ab",
            b"/devtools/browser/ac"
        ));
        assert!(!constant_time_eq(
            b"/devtools/browser/a",
            b"/devtools/browser/ab"
        ));
        assert!(!constant_time_eq(b"/", b"/devtools/browser/ab"));
    }

    #[test]
    fn the_browser_runs_on_its_own_profile_over_the_pipe_with_no_port() {
        let args = browser_args(Path::new("/runner/browser-profiles/profile-1"));
        assert!(args.iter().any(|arg| arg == "--remote-debugging-pipe"));
        assert!(args
            .iter()
            .any(|arg| arg == "--user-data-dir=/runner/browser-profiles/profile-1"));
        assert!(!args
            .iter()
            .any(|arg| arg.starts_with("--remote-debugging-port")));
        assert!(!args.iter().any(|arg| arg.starts_with("--password-store")));
        assert!(!args.iter().any(|arg| arg == "--use-mock-keychain"));
    }

    fn scratch(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "xtm-runner-profiles-{name}-{}",
            hex::encode(random_bytes::<6>().unwrap())
        ));
        let _ = std::fs::remove_dir_all(&dir);
        dir
    }

    #[test]
    fn a_profile_is_a_new_folder_under_the_root_that_only_its_owner_opens() {
        let root = scratch("create");
        let profiles = Profiles::new(root.clone());
        let first = profiles.create().unwrap();
        let second = profiles.create().unwrap();
        assert_ne!(first, second);
        for profile in [&first, &second] {
            assert_eq!(profile.parent(), Some(root.as_path()));
            assert!(is_profile_name(profile.file_name().unwrap()));
            assert_eq!(std::fs::read_dir(profile).unwrap().count(), 0);
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            for dir in [&root, &first] {
                let mode = std::fs::metadata(dir).unwrap().permissions().mode();
                assert_eq!(mode & 0o777, 0o700, "{}", dir.display());
            }
        }
        std::fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn the_sweep_removes_leftover_profiles_and_nothing_else() {
        let root = scratch("sweep");
        let profiles = Profiles::new(root.clone());
        let leftover = profiles.create().unwrap();
        std::fs::write(leftover.join("Cookies"), b"x").unwrap();
        let other = root.join("not-a-profile");
        std::fs::create_dir_all(&other).unwrap();
        profiles.sweep();
        assert!(!leftover.exists());
        assert!(other.exists());
        std::fs::remove_dir_all(&root).unwrap();
        // A missing root is nothing to sweep.
        profiles.sweep();
    }

    #[test]
    fn the_sweep_spares_a_profile_this_process_runs_and_an_exit_removes_it() {
        let root = scratch("running");
        let profiles = Profiles::new(root.clone());
        let live = profiles.create().unwrap();
        remember(None, &live);
        profiles.sweep();
        assert!(live.exists(), "a profile this process runs is never swept");
        // Its browser gone, the profile stays listed until it is removed, so
        // an exit meanwhile still removes it.
        ended(&live);
        assert!(is_running(&live));
        end_all_now();
        assert!(!live.exists());
        assert!(!is_running(&live));
        std::fs::remove_dir_all(&root).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn a_profile_whose_browser_holds_its_lock_is_in_use() {
        let root = scratch("lock");
        let profiles = Profiles::new(root.clone());
        let profile = profiles.create().unwrap();
        let lock = profile.join("SingletonLock");
        std::os::unix::fs::symlink(format!("host-{}", std::process::id()), &lock).unwrap();
        assert!(in_use(&profile));
        profiles.sweep();
        assert!(
            profile.exists(),
            "a profile another runner's browser holds is never swept"
        );
        std::fs::remove_file(&lock).unwrap();
        // A lock left by a browser that is gone holds nothing.
        std::os::unix::fs::symlink("host-2147483646", &lock).unwrap();
        assert!(!in_use(&profile));
        assert!(!in_use(&root.join("no-such-profile")));
        std::fs::remove_dir_all(&root).unwrap();
    }

    #[tokio::test]
    async fn the_relay_refuses_a_connection_without_the_secret_path() {
        let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let accepting = tokio::spawn(accept_one(listener, "/devtools/browser/secret".into()));

        let refused = tokio_tungstenite::connect_async(format!(
            "ws://127.0.0.1:{port}/devtools/browser/guess"
        ))
        .await;
        assert!(refused.is_err());
        let (_socket, _) = tokio_tungstenite::connect_async(format!(
            "ws://127.0.0.1:{port}/devtools/browser/secret"
        ))
        .await
        .unwrap();
        assert!(accepting.await.unwrap().is_some());
        // The relay stopped listening once its connection was made.
        assert!(TcpStream::connect((Ipv4Addr::LOCALHOST, port))
            .await
            .is_err());
    }
}
