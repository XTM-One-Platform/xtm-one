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
//! (feature = "browser"): the default, unless the runner is set to attach to a
//! browser the person started (`attach_browser` in the config).
//!
//! - **Profiles**: one profile per person the platform names (`profile` of a
//!   command: a digest of the user it acts for), in the runner's local data
//!   folder (`browser-profiles/<key>/` under the per-user local app data:
//!   `%LOCALAPPDATA%` on Windows, whose ACL is the user's; `0700` on macOS and
//!   Linux), never the person's everyday profile. Each is kept from one launch
//!   to the next, so a site a person signed in to once stays signed in for
//!   their scheduled tasks, and no other person's agents ever drive it.
//! - **DevTools**: the browser starts with `--remote-debugging-pipe`, so it
//!   opens no port. It speaks CDP over two pipes only the runner holds (fds 3
//!   and 4 on macOS and Linux, the handles `--remote-debugging-io-pipes` names
//!   on Windows). The CDP client (chromiumoxide) speaks WebSocket only, so a
//!   relay joins the two: it listens on a loopback port for the ONE connection
//!   the runner makes, at a path holding a 256-bit secret kept in memory, and
//!   refuses any other. It stops listening as soon as that connection is made.
//! - **Lifetime**: a browser ends after [`IDLE_CLOSE`] unused, when its window
//!   closes, when a fourth person needs room, and when the runner stops
//!   ([`end_all_now`]); its command pipe is closed first, so it saves its
//!   cookies before any kill. Profiles stay.

use std::fs::File;
use std::io::{Read, Write};
use std::net::Ipv4Addr;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use anyhow::{anyhow, bail, Context, Result};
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

/// The runner's browser closes after this long without a browser command.
pub(crate) const IDLE_CLOSE: Duration = Duration::from_secs(10 * 60);
/// How long a launch may take, from the spawn to the first CDP answer.
pub(crate) const LAUNCH_TIMEOUT: Duration = Duration::from_secs(30);
/// How long a browser asked to close may take to exit before it is killed.
const EXIT_TIMEOUT: Duration = Duration::from_secs(5);
/// How long a launch waits for a browser still holding its profile to let it
/// go ([`Profiles::prepare`]).
const LOCK_WAIT: Duration = Duration::from_secs(10);
/// How long a connection to the relay may take to complete its handshake: a
/// connection that never finishes it cannot hold the relay up.
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(5);

/// The browser's flags besides the pipe and the profile. chromiumoxide's own
/// defaults are not used: they store passwords in clear (`--password-store=basic`)
/// and encrypt cookies with a fixed key on macOS (`--use-mock-keychain`).
const BROWSER_ARGS: &[&str] = &[
    "--remote-debugging-pipe",
    // Keeps the session cookies (no expiry, as single sign-on often sets)
    // across launches; the tabs to restore are deleted first ([`Profiles::prepare`]).
    "--restore-last-session",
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

/// Why the runner does not launch its own browser as root outside the
/// headless flavor: the browser would run without its sandbox, on a desktop
/// where pages the agent opens could then reach the whole machine.
const ROOT_REFUSED: &str = "the runner runs as root, and its browser would then run without the \
     browser's sandbox: run the runner as a regular user (or set it to drive a browser you \
     started)";

/// The profiles of the browser the runner launches: one folder per person
/// the platform names (`profile` of a command), each kept across launches.
#[derive(Debug, Clone)]
pub(crate) struct Profiles {
    root: PathBuf,
}

impl Profiles {
    pub(crate) fn new(root: PathBuf) -> Self {
        Self { root }
    }

    /// The folder of profile `key`, created when missing, owner-only, its
    /// lock checked ([`lock_of`]) and its tabs to restore deleted.
    async fn prepare(&self, key: &str) -> Result<PathBuf> {
        let path = self.root.join(key);
        private_dir_all(&self.root)
            .and_then(|()| private_dir_all(&path))
            .with_context(|| format!("creating {}", path.display()))?;
        let deadline = tokio::time::Instant::now() + LOCK_WAIT;
        loop {
            match lock_of(&path) {
                Lock::Free => break,
                Lock::Stale => {
                    clear_lock(&path);
                    break;
                }
                Lock::Ending if tokio::time::Instant::now() < deadline => {
                    tokio::time::sleep(Duration::from_millis(200)).await;
                }
                Lock::Ending | Lock::Held => bail!(
                    "the runner's browser profile ({}) is held by another browser: close any \
                     browser started on it (another runner process on this machine?), then try \
                     again",
                    path.display()
                ),
            }
        }
        // `--restore-last-session` keeps the session cookies; the tabs it
        // would reopen (and load again) are not wanted.
        let default = path.join("Default");
        for tabs in ["Sessions", "Sessions_Encrypted"] {
            let _ = std::fs::remove_dir_all(default.join(tabs));
        }
        keep_preferences(&default)
            .with_context(|| format!("preparing the preferences of {}", path.display()))?;
        Ok(path)
    }
}

/// Give a profile preferences before its first launch. The browser counts a
/// profile without them as new and ignores `--restore-last-session` for it;
/// on Windows and Linux it then deletes the session cookies when its last
/// window closes, the sign-ins of the very first launch included.
fn keep_preferences(default: &Path) -> std::io::Result<()> {
    std::fs::create_dir_all(default)?;
    match std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(default.join("Preferences"))
    {
        Ok(mut file) => file.write_all(b"{}"),
        Err(err) if err.kind() == std::io::ErrorKind::AlreadyExists => Ok(()),
        Err(err) => Err(err),
    }
}

/// Who holds a profile's lock.
#[derive(Debug, PartialEq, Eq)]
// Windows tells only a held lock from a free one.
#[cfg_attr(not(unix), allow(dead_code))]
enum Lock {
    Free,
    /// A browser this process launched, still shutting down: wait for it.
    Ending,
    /// Another browser on this machine (another runner process): refuse.
    Held,
    /// Left by a browser that is gone (killed, a crash, another host name):
    /// the browser itself would refuse it, so it is removed.
    Stale,
}

/// macOS and Linux: the `SingletonLock` link names `<host>-<pid>`. It holds
/// the profile only while that pid is a browser on this host, as the
/// browser's own check has it.
#[cfg(unix)]
fn lock_of(profile: &Path) -> Lock {
    let Ok(target) = std::fs::read_link(profile.join("SingletonLock")) else {
        return Lock::Free;
    };
    let Some((host, pid)) = target
        .to_str()
        .and_then(|target| target.rsplit_once('-'))
        .and_then(|(host, pid)| Some((host, pid.parse::<u32>().ok()?)))
    else {
        return Lock::Stale;
    };
    if is_ours(pid) {
        Lock::Ending
    } else if host == host_name() && is_browser(pid) {
        Lock::Held
    } else {
        Lock::Stale
    }
}

/// Windows: a running browser keeps its profile's `lockfile` open, so it
/// cannot be deleted (a stale one is deleted here).
#[cfg(windows)]
fn lock_of(profile: &Path) -> Lock {
    match std::fs::remove_file(profile.join("lockfile")) {
        Err(err) if err.kind() != std::io::ErrorKind::NotFound => Lock::Ending,
        _ => Lock::Free,
    }
}

#[cfg(not(any(unix, windows)))]
fn lock_of(_profile: &Path) -> Lock {
    Lock::Free
}

/// Remove a stale lock and the files that go with it.
fn clear_lock(profile: &Path) {
    for file in ["SingletonLock", "SingletonSocket", "SingletonCookie"] {
        let _ = std::fs::remove_file(profile.join(file));
    }
}

#[cfg(unix)]
fn host_name() -> String {
    hostname::get()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_default()
}

/// Whether `pid` runs a Chromium-based browser (Chrome, Edge, Chromium).
#[cfg(unix)]
fn is_browser(pid: u32) -> bool {
    process_name(pid).is_some_and(|name| {
        let name = name.to_lowercase();
        ["chrome", "chromium", "edge"]
            .iter()
            .any(|browser| name.contains(browser))
    })
}

#[cfg(target_os = "macos")]
fn process_name(pid: u32) -> Option<String> {
    let mut name = [0u8; 256];
    // SAFETY: proc_name(3) writes at most `buffersize` bytes into the buffer.
    let len = unsafe {
        libc::proc_name(
            i32::try_from(pid).ok()?,
            name.as_mut_ptr().cast(),
            name.len() as u32,
        )
    };
    (len > 0).then(|| String::from_utf8_lossy(&name[..len as usize]).into_owned())
}

#[cfg(all(unix, not(target_os = "macos")))]
fn process_name(pid: u32) -> Option<String> {
    std::fs::read_to_string(format!("/proc/{pid}/comm")).ok()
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

/// Windows: the folder inherits the ACL of the user's local app data, which
/// grants the user (and SYSTEM and the administrators) only.
#[cfg(not(unix))]
fn private_dir_all(path: &Path) -> std::io::Result<()> {
    std::fs::create_dir_all(path)
}

fn random_bytes<const N: usize>() -> Result<[u8; N]> {
    let mut bytes = [0u8; N];
    getrandom::getrandom(&mut bytes).map_err(|e| anyhow!("reading random bytes: {e}"))?;
    Ok(bytes)
}

/// The browser's end of its command pipe, shared by the relay's writer and
/// the paths that end the browser: closing it asks the browser to shut down
/// cleanly (it saves its cookies), which a kill does not.
type BrowserInput = Arc<Mutex<Option<File>>>;

/// Close the browser's command pipe: the browser shuts down within a moment.
fn close_input(input: &BrowserInput) {
    if let Ok(mut input) = input.lock() {
        input.take();
    }
}

/// How long a browser whose pipe was closed may take to shut down before it
/// is killed.
const GRACEFUL_EXIT: Duration = Duration::from_secs(3);

/// The browsers this process launched that may still run: [`end_all_now`]
/// ends them.
static RUNNING: Mutex<Vec<(u32, BrowserInput)>> = Mutex::new(Vec::new());

fn remember(pid: Option<u32>, input: &BrowserInput) {
    if let (Some(pid), Ok(mut running)) = (pid, RUNNING.lock()) {
        running.push((pid, Arc::clone(input)));
    }
}

/// The browser of `pid` is gone: never signal that pid again (it may be
/// reused).
fn forget(pid: Option<u32>) {
    if let (Some(pid), Ok(mut running)) = (pid, RUNNING.lock()) {
        running.retain(|(running, _)| *running != pid);
    }
}

/// Whether `pid` is one of the browsers this process launched.
#[cfg_attr(not(unix), allow(dead_code))]
fn is_ours(pid: u32) -> bool {
    RUNNING
        .lock()
        .is_ok_and(|running| running.iter().any(|(running, _)| *running == pid))
}

/// End every browser this process launched, now and synchronously, for an
/// exit that runs no destructor (the app's quit and update restart, a daemon
/// restart, the end of `run`): each is asked to shut down, then killed.
pub fn end_all_now() {
    let running = RUNNING
        .lock()
        .map(|mut running| std::mem::take(&mut *running))
        .unwrap_or_default();
    if running.is_empty() {
        return;
    }
    for (_, input) in &running {
        close_input(input);
    }
    for pid in still_running(running.iter().map(|(pid, _)| *pid), GRACEFUL_EXIT) {
        kill_tree_now(pid);
    }
}

/// Wait up to `budget` for the processes `pids` (children of this process)
/// to exit; answers those still running.
#[cfg(unix)]
fn still_running(pids: impl Iterator<Item = u32>, budget: Duration) -> Vec<u32> {
    let mut waiting: Vec<u32> = pids.collect();
    let deadline = std::time::Instant::now() + budget;
    loop {
        // SAFETY: waitpid(2) with WNOHANG on a child pid; it reads no memory
        // (a null status pointer). A child already reaped answers ECHILD.
        waiting.retain(|&pid| {
            i32::try_from(pid).is_ok_and(
                |pid| unsafe { libc::waitpid(pid, std::ptr::null_mut(), libc::WNOHANG) } == 0,
            )
        });
        if waiting.is_empty() || std::time::Instant::now() >= deadline {
            return waiting;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

/// Windows: wait on each process's handle, within one `budget` for them all.
#[cfg(windows)]
fn still_running(pids: impl Iterator<Item = u32>, budget: Duration) -> Vec<u32> {
    use windows_sys::Win32::Foundation::{CloseHandle, WAIT_OBJECT_0};
    use windows_sys::Win32::System::Threading::{
        OpenProcess, WaitForSingleObject, PROCESS_SYNCHRONIZE,
    };
    let deadline = std::time::Instant::now() + budget;
    pids.filter(|&pid| {
        // SAFETY: OpenProcess returns a handle this function owns, or null
        // for a process that is gone.
        let handle = unsafe { OpenProcess(PROCESS_SYNCHRONIZE, 0, pid) };
        if handle.is_null() {
            return false;
        }
        let left = deadline.saturating_duration_since(std::time::Instant::now());
        let millis = u32::try_from(left.as_millis()).unwrap_or(u32::MAX);
        // SAFETY: waits on, then closes, the handle opened above.
        let exited = unsafe {
            let exited = WaitForSingleObject(handle, millis) == WAIT_OBJECT_0;
            CloseHandle(handle);
            exited
        };
        !exited
    })
    .collect()
}

#[cfg(not(any(unix, windows)))]
fn still_running(pids: impl Iterator<Item = u32>, budget: Duration) -> Vec<u32> {
    std::thread::sleep(budget);
    pids.collect()
}

/// A browser the runner launched: its process and the relay to its pipe,
/// ended together, the browser always asked to shut down before a kill.
pub(crate) struct Launched {
    /// Taken by the drop, which ends it on a thread.
    child: Option<Child>,
    pid: Option<u32>,
    input: BrowserInput,
    relay: tokio::task::JoinHandle<()>,
    /// The browser launched: `chrome`, `edge`, `chromium`, or `CHROME` (the
    /// environment variable's executable).
    pub(crate) browser: &'static str,
}

impl Launched {
    /// Wait for the browser, asked to close, to exit; kill it past
    /// [`EXIT_TIMEOUT`].
    pub(crate) async fn end(mut self) {
        close_input(&self.input);
        // The child stays in `self` while waited for: an end cancelled here
        // leaves it to the drop, which still lets it shut down, then forgets it.
        if let Some(child) = self.child.as_mut() {
            if tokio::time::timeout(EXIT_TIMEOUT, child.wait())
                .await
                .is_err()
            {
                kill_tree(self.pid, child).await;
                let _ = tokio::time::timeout(EXIT_TIMEOUT, child.wait()).await;
            }
        }
        self.child = None;
        self.relay.abort();
        forget(self.pid);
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
        self.relay.abort();
        let Some(mut child) = self.child.take() else {
            return;
        };
        let pid = self.pid;
        close_input(&self.input);
        // Off the async runtime, which a drop may run on: the browser gets a
        // moment to save its cookies, and ending the tree waits for
        // `taskkill` on Windows.
        std::thread::spawn(move || {
            let deadline = std::time::Instant::now() + GRACEFUL_EXIT;
            while std::time::Instant::now() < deadline
                && !matches!(child.try_wait(), Ok(Some(_)) | Err(_))
            {
                std::thread::sleep(Duration::from_millis(50));
            }
            if !matches!(child.try_wait(), Ok(Some(_)) | Err(_)) {
                // The tree first: on Windows it is found from the browser's pid.
                if let Some(pid) = pid {
                    kill_tree_now(pid);
                }
                let _ = child.start_kill();
            }
            forget(pid);
        });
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

/// Launch the browser on profile `key` and connect the CDP client to it
/// through the relay. The browser is ended if any step fails.
pub(crate) async fn launch(profiles: &Profiles, key: &str) -> Result<(Browser, Handler, Launched)> {
    if runs_as_root() {
        if cfg!(feature = "desktop") {
            bail!(ROOT_REFUSED);
        }
        tracing::warn!(
            "browser_control: the runner runs as root, so its browser runs without the \
             browser's sandbox (a container is then the only boundary); run it as a regular \
             user where you can"
        );
    }
    let (browser, executable) = pick_browser()?;
    let profile = profiles.prepare(key).await?;

    let pipes = pipes::Pipes::create().context("opening the browser's DevTools pipes")?;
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
    let (child, to_browser, from_browser) = pipes
        .spawn(command)
        .with_context(|| format!("starting the browser {}", executable.display()))?;
    let pid = child.id();
    let input: BrowserInput = Arc::new(Mutex::new(Some(to_browser)));
    remember(pid, &input);
    let mut launched = Launched {
        child: Some(child),
        pid,
        input: Arc::clone(&input),
        relay: tokio::spawn(async {}),
        browser,
    };
    let (url, relay) = start_relay(input, from_browser).await?;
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
    if runs_as_root() {
        // The browser refuses to start as root with its sandbox on; only the
        // headless flavor gets here ([`launch`]).
        args.push("--no-sandbox".to_string());
    }
    args
}

/// Whether the runner runs as root (Linux): the browser starts there only
/// without its sandbox.
pub(crate) fn runs_as_root() -> bool {
    #[cfg(target_os = "linux")]
    {
        // SAFETY: geteuid(2) has no failure mode and reads no memory.
        unsafe { libc::geteuid() == 0 }
    }
    #[cfg(not(target_os = "linux"))]
    {
        false
    }
}

/// Start the relay between the CDP client and the browser's pipes. Answers
/// the WebSocket URL to connect to (a loopback port and a secret path) and the
/// relay's task.
async fn start_relay(
    to_browser: BrowserInput,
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
async fn relay(socket: WebSocketStream<TcpStream>, to_browser: BrowserInput, from_browser: File) {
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

/// Write each message to the browser, NUL-terminated, until the relay ends
/// or the pipe is closed; then close it.
fn write_messages(pipe: BrowserInput, messages: std::sync::mpsc::Receiver<Vec<u8>>) {
    for mut message in messages {
        message.push(0);
        let Ok(mut input) = pipe.lock() else {
            return;
        };
        let written = input
            .as_mut()
            .is_some_and(|input| input.write_all(&message).is_ok());
        if !written {
            input.take();
            return;
        }
    }
    close_input(&pipe);
}

/// Stops the thread reading the browser's pipe when the relay ends: its read
/// would otherwise wait for every holder of the pipe's other end, which on
/// Windows may include a process started while the browser launched.
struct StopReader {
    thread: std::thread::JoinHandle<()>,
    stop: Arc<AtomicBool>,
}

impl Drop for StopReader {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if !cfg!(windows) {
            // Nothing to cancel: the read ends when the browser closes its end.
            return;
        }
        // Cancelled again until the thread ends: one that had not entered its
        // read yet would otherwise block in it once there.
        for _ in 0..20 {
            if self.thread.is_finished() {
                return;
            }
            pipes::cancel_read(&self.thread);
            std::thread::sleep(Duration::from_millis(50));
        }
    }
}

/// Read the browser's NUL-terminated messages until it closes its end.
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
        let args = browser_args(Path::new("/runner/browser-profiles/a11ce"));
        assert!(args.iter().any(|arg| arg == "--remote-debugging-pipe"));
        assert!(args
            .iter()
            .any(|arg| arg == "--user-data-dir=/runner/browser-profiles/a11ce"));
        assert!(!args
            .iter()
            .any(|arg| arg.starts_with("--remote-debugging-port")));
        assert!(!args.iter().any(|arg| arg.starts_with("--password-store")));
        assert!(!args.iter().any(|arg| arg == "--use-mock-keychain"));
        // The sandbox stays on, except for the headless flavor run as root.
        assert_eq!(args.iter().any(|arg| arg == "--no-sandbox"), runs_as_root());
    }

    fn scratch(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "xtm-runner-profile-{name}-{}",
            hex::encode(random_bytes::<6>().unwrap())
        ));
        let _ = std::fs::remove_dir_all(&dir);
        dir
    }

    #[tokio::test]
    async fn each_profile_is_a_folder_only_its_owner_opens_and_it_is_kept() {
        let root = scratch("create");
        let profiles = Profiles::new(root.clone());
        let alice = profiles.prepare("a11ce").await.unwrap();
        assert_eq!(alice, root.join("a11ce"));
        std::fs::write(alice.join("Cookies"), b"x").unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            // A folder opened wider (by hand, an older build) is closed again.
            std::fs::set_permissions(&alice, std::fs::Permissions::from_mode(0o755)).unwrap();
        }
        assert_eq!(profiles.prepare("a11ce").await.unwrap(), alice);
        assert!(
            alice.join("Cookies").exists(),
            "a launch keeps what the profile holds"
        );
        // Another person's profile is another folder, holding only empty
        // preferences.
        let bob = profiles.prepare("b0b").await.unwrap();
        assert_ne!(bob, alice);
        let names = |dir: &Path| -> Vec<String> {
            std::fs::read_dir(dir)
                .unwrap()
                .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
                .collect()
        };
        assert_eq!(names(&bob), ["Default"]);
        assert_eq!(names(&bob.join("Default")), ["Preferences"]);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            for dir in [&root, &alice, &bob] {
                let mode = std::fs::metadata(dir).unwrap().permissions().mode();
                assert_eq!(mode & 0o777, 0o700, "{}", dir.display());
            }
        }
        std::fs::remove_dir_all(&root).unwrap();
    }

    #[cfg(unix)]
    #[tokio::test(start_paused = true)]
    async fn a_launch_waits_only_for_its_own_browser_and_clears_a_stale_lock() {
        let root = scratch("lock");
        let profiles = Profiles::new(root.clone());
        let profile = profiles.prepare("a11ce").await.unwrap();
        let lock = profile.join("SingletonLock");
        let set_lock = |target: String| {
            let _ = std::fs::remove_file(&lock);
            std::os::unix::fs::symlink(target, &lock).unwrap();
        };
        let input: BrowserInput = Arc::new(Mutex::new(None));

        // The runner's own browser still shutting down: waited for.
        let ending = 2_000_000_001;
        remember(Some(ending), &input);
        set_lock(format!("{}-{ending}", host_name()));
        assert_eq!(lock_of(&profile), Lock::Ending);
        let releasing = tokio::spawn({
            let lock = lock.clone();
            async move {
                tokio::time::sleep(Duration::from_secs(2)).await;
                forget(Some(ending));
                std::fs::remove_file(&lock).unwrap();
            }
        });
        assert_eq!(profiles.prepare("a11ce").await.unwrap(), profile);
        releasing.await.unwrap();
        // Past the wait: refused, and said why.
        remember(Some(ending), &input);
        set_lock(format!("{}-{ending}", host_name()));
        let refused = profiles.prepare("a11ce").await.unwrap_err().to_string();
        assert!(refused.contains("held by another browser"), "{refused}");
        forget(Some(ending));

        // A lock no live browser holds is cleared, and the launch goes on: a
        // pid that is gone, one reused by a process that is no browser (this
        // test), another host name, a lock that names nothing.
        for target in [
            format!("{}-2147483646", host_name()),
            format!("{}-{}", host_name(), std::process::id()),
            format!("another-host-{}", std::process::id()),
            "garbage".to_string(),
        ] {
            set_lock(target.clone());
            std::fs::write(profile.join("SingletonCookie"), b"x").unwrap();
            assert_eq!(
                profiles.prepare("a11ce").await.unwrap(),
                profile,
                "{target}"
            );
            assert!(std::fs::symlink_metadata(&lock).is_err(), "{target}");
            assert!(!profile.join("SingletonCookie").exists(), "{target}");
        }
        assert_eq!(lock_of(&root.join("no-such-profile")), Lock::Free);
        std::fs::remove_dir_all(&root).unwrap();
    }

    #[tokio::test]
    async fn a_launch_drops_the_tabs_to_restore_and_keeps_the_sign_ins() {
        let root = scratch("restore");
        let profiles = Profiles::new(root.clone());
        let profile = profiles.prepare("a11ce").await.unwrap();
        let default = profile.join("Default");
        for tabs in ["Sessions", "Sessions_Encrypted"] {
            std::fs::create_dir_all(default.join(tabs)).unwrap();
        }
        std::fs::write(default.join("Cookies"), b"x").unwrap();
        // A new profile gets empty preferences, so the browser restores its
        // session from the first launch on; the browser's own are kept.
        assert_eq!(std::fs::read(default.join("Preferences")).unwrap(), b"{}");
        std::fs::write(default.join("Preferences"), br#"{"profile":{}}"#).unwrap();
        profiles.prepare("a11ce").await.unwrap();
        assert!(!default.join("Sessions").exists());
        assert!(!default.join("Sessions_Encrypted").exists());
        assert!(default.join("Cookies").exists());
        assert_eq!(
            std::fs::read(default.join("Preferences")).unwrap(),
            br#"{"profile":{}}"#
        );
        assert!(browser_args(&profile)
            .iter()
            .any(|arg| arg == "--restore-last-session"));
        std::fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn closing_the_input_closes_the_pipe_once() {
        let dir = scratch("input");
        std::fs::create_dir_all(&dir).unwrap();
        let file = File::create(dir.join("pipe")).unwrap();
        let input: BrowserInput = Arc::new(Mutex::new(Some(file)));
        close_input(&input);
        assert!(input.lock().unwrap().is_none());
        close_input(&input);
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_browser_gone_is_never_signalled_again() {
        let input: BrowserInput = Arc::new(Mutex::new(None));
        remember(Some(u32::MAX), &input);
        assert!(is_ours(u32::MAX));
        forget(Some(u32::MAX));
        assert!(!is_ours(u32::MAX));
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
        let secret = format!("ws://127.0.0.1:{port}/devtools/browser/secret");
        let (_socket, _) = tokio_tungstenite::connect_async(&secret).await.unwrap();
        assert!(accepting.await.unwrap().is_some());
        // The relay stopped listening once its connection was made: a second
        // client, even with the secret path, never gets through. (A bare TCP
        // connect is no proof here: on macOS a process another test forks
        // while the listener opens may inherit it, and its kernel backlog
        // accepts the connection although nobody answers it.)
        let second = tokio::time::timeout(
            Duration::from_secs(1),
            tokio_tungstenite::connect_async(&secret),
        )
        .await;
        assert!(!matches!(second, Ok(Ok(_))));
    }
}
