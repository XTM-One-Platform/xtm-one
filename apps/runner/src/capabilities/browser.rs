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

//! Real-browser control over the Chrome DevTools Protocol (feature = "browser").
//!
//! By default the runner drives a browser it launches itself: a visible Chrome
//! or Edge window on a profile of its own for each person its commands act for
//! (`profile`, named by the platform), kept across launches, reached over a
//! pipe (no DevTools port), and ended when left unused, when another person's
//! command comes, or when the runner stops ([`super::managed_browser`]). A
//! person signs in there once when a task needs a session. A runner set to attach (`attach_browser`) drives
//! instead a browser the person started with a DevTools endpoint at the
//! configured CDP URL, and never closes it. Either way the connection is held across commands so a
//! `navigate` then `screenshot` then `click` sequence operates on the same tab.
//!
//! The connection survives what a user does in that browser: a message
//! the protocol crate cannot parse - a newer browser's event, which a sign-in or
//! a new tab sends - is skipped instead of ending the CDP handler, and a
//! connection that is gone anyway is rebuilt on the next command, re-attached
//! to the tab being driven (or the browser's active tab once that one is
//! closed). `list_tabs` / `select_tab` choose the tab explicitly, `open_tab`
//! and `close_tab` open and close one, and any other action takes a `tab_id`:
//! it then acts on that tab, and the driven one stays driven.
//!
//! `evaluate` runs a JavaScript expression in the driven tab (promises awaited,
//! the result as text, cut at [`EVALUATE_MAX_CHARS`]), the contract of the
//! platform's headless browser tool. `click`, `type` and `get_content` take an
//! optional `frame` (a CSS selector of an iframe of the top document); a
//! `click` or `type` whose selector the top document does not match also walks
//! its same-origin iframes, breadth first, and acts at the element's centre in
//! the top viewport. A cross-origin iframe's document is out of reach of the
//! top document: the error names the ones it could not search.
//!
//! DevTools does not go through the OS input desktop, so all of this keeps
//! working on a locked session, where `computer_action` is refused.
//!
//! Note: a CDP page screenshot captures the page viewport, not the OS window
//! chrome. For evidence that must show the browser frame + OS clock, the
//! full-desktop `screenshot` capability is the authoritative path; this tool is
//! for driving the page and capturing its content.

use std::collections::VecDeque;
use std::sync::{Arc, Weak};
use std::time::Duration;

use anyhow::{anyhow, bail, Context, Result};
use chromiumoxide::browser::Browser;
use chromiumoxide::cdp::browser_protocol::input::{
    DispatchMouseEventParams, DispatchMouseEventType, InsertTextParams,
};
use chromiumoxide::cdp::browser_protocol::page::{
    CaptureScreenshotFormat, HandleJavaScriptDialogParams, NavigateParams,
};
use chromiumoxide::cdp::browser_protocol::target::{
    CloseTargetParams, CreateTargetParams, GetTargetsParams, TargetId, TargetInfo,
};
use chromiumoxide::cdp::js_protocol::runtime::{EvaluateParams, TerminateExecutionParams};
use chromiumoxide::error::{CdpError, ChannelError};
use chromiumoxide::layout::Point;
use chromiumoxide::page::ScreenshotParams;
use chromiumoxide::Page;
use futures_util::StreamExt;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use tokio::sync::Mutex;
use tokio::time::Instant;

use crate::capabilities::managed_browser::{self, Launched, Profiles, IDLE_CLOSE, LAUNCH_TIMEOUT};
use crate::config::BrowserTarget;
use crate::protocol::{CommandOutcome, FilePart};
use crate::version::AGENT_VERSION;

/// How long a tab fetched from the browser may take to be attached by the CDP
/// handler before `get_page` finds it.
const ATTACH_TIMEOUT: Duration = Duration::from_secs(5);
/// Bound on a request to the DevTools HTTP endpoint (`/json/list`).
const DEVTOOLS_HTTP_TIMEOUT: Duration = Duration::from_secs(5);
/// `evaluate`: the default and the largest time an expression may run.
const EVALUATE_DEFAULT_TIMEOUT_SECS: f64 = 30.0;
const EVALUATE_MAX_TIMEOUT_SECS: f64 = 120.0;
/// `evaluate`: the result text is cut there, as the headless browser tool does.
const EVALUATE_MAX_CHARS: usize = 20_000;
/// Locating a `click` / `type` target in the iframes the top document misses.
const FRAME_LOOKUP_TIMEOUT: Duration = Duration::from_secs(10);
/// The bound on one browser action inside the runner ([`action_bound`]), well
/// under the platform's wait for the command: a page that stops answering
/// fails the command on its own and frees the browser for the next one,
/// instead of holding the runner's turn until the outer ceiling.
const ACTION_BOUND: Duration = Duration::from_secs(30);
/// `navigate` and `open_tab`: the page load may take longer than a click.
const NAVIGATE_BOUND: Duration = Duration::from_secs(60);
/// `open_tab`: how long its page may load, inside [`NAVIGATE_BOUND`], so the
/// answer still names the tab that is open.
const OPEN_TAB_LOAD: Duration = Duration::from_secs(45);
/// `type`: its stages are bounded by [`TYPE_STAGE_TIMEOUT`] each.
const TYPE_BOUND: Duration = Duration::from_secs(90);
/// `evaluate`: the inner evaluation waits a little past the command's bound,
/// so the bound fires first and the tab is freed ([`recover_after_stuck`]).
const EVALUATE_MARGIN: Duration = Duration::from_secs(5);
/// Each step that frees a tab after a stuck command (dismiss a dialog, stop
/// the running script, check the tab answers, close it).
const UNWEDGE_TIMEOUT: Duration = Duration::from_secs(3);

/// Find `__SELECTOR__` in the top document or the iframe `__FRAME__` (`null`:
/// the top document), then their same-origin iframes breadth first; scroll it
/// into view (and focus it when `__FOCUS__`), and answer its centre in the top
/// viewport, or why it was not found.
const FIND_IN_FRAMES_JS: &str = r#"(() => {
  const selector = __SELECTOR__;
  const frameSelector = __FRAME__;
  const focus = __FOCUS__;
  const crossOrigin = [];
  const isFrame = (el) => !!el && /^i?frame$/i.test(el.tagName);
  const docOf = (el) => { try { return el.contentDocument; } catch (e) { return null; } };
  const label = (el) => el.id ? `${el.tagName.toLowerCase()}#${el.id}`
    : (el.getAttribute('name') ? `${el.tagName.toLowerCase()}[name="${el.getAttribute('name')}"]`
    : (el.getAttribute('src') || el.tagName.toLowerCase()));
  let start = document;
  let chain = [];
  if (frameSelector !== null) {
    let f;
    try { f = document.querySelector(frameSelector); } catch (e) { return { found: false, reason: `invalid frame selector: ${e.message}` }; }
    if (!isFrame(f)) return { found: false, reason: `no iframe matches the frame selector '${frameSelector}' in the top document` };
    const inner = docOf(f);
    if (!inner) return { found: false, reason: `the iframe '${frameSelector}' (${f.src || 'no src'}) is cross-origin: its document cannot be reached from the top document` };
    start = inner;
    chain = [f];
  }
  const queue = [[start, chain]];
  let hit = null;
  while (queue.length && !hit) {
    const [doc, path] = queue.shift();
    let el;
    try { el = doc.querySelector(selector); } catch (e) { return { found: false, reason: `invalid selector: ${e.message}` }; }
    if (el) { hit = [el, path]; break; }
    for (const f of doc.querySelectorAll('iframe, frame')) {
      const inner = docOf(f);
      if (inner) queue.push([inner, path.concat([f])]);
      else crossOrigin.push(f.src || label(f));
    }
  }
  if (!hit) {
    const where = frameSelector !== null ? `in the iframe '${frameSelector}' or its same-origin iframes` : 'in the top document or its same-origin iframes';
    const skipped = crossOrigin.length ? `; cross-origin iframes not searched: ${crossOrigin.slice(0, 5).join(', ')}` : '';
    return { found: false, reason: `no element matches '${selector}' ${where}${skipped}` };
  }
  const [el, path] = hit;
  el.scrollIntoView({ block: 'center', inline: 'center' });
  if (focus && typeof el.focus === 'function') el.focus();
  const r = el.getBoundingClientRect();
  let x = r.left + r.width / 2;
  let y = r.top + r.height / 2;
  for (const f of path) {
    const fr = f.getBoundingClientRect();
    x += fr.left + f.clientLeft;
    y += fr.top + f.clientTop;
  }
  return { found: true, x, y, frame: path.length ? path.map(label).join(' > ') : null };
})()"#;

/// The HTML of the iframe `__FRAME__` of the top document, or why it cannot
/// be read.
const FRAME_CONTENT_JS: &str = r#"(() => {
  const frameSelector = __FRAME__;
  let f;
  try { f = document.querySelector(frameSelector); } catch (e) { return { ok: false, reason: `invalid frame selector: ${e.message}` }; }
  if (!f || !/^i?frame$/i.test(f.tagName)) return { ok: false, reason: `no iframe matches the frame selector '${frameSelector}' in the top document` };
  let doc = null;
  try { doc = f.contentDocument; } catch (e) { doc = null; }
  if (!doc) return { ok: false, reason: `the iframe '${frameSelector}' (${f.src || 'no src'}) is cross-origin: its document cannot be reached from the top document` };
  return { ok: true, content: doc.documentElement ? doc.documentElement.outerHTML : '' };
})()"#;

/// What an attaching runner says when the person's browser does not answer.
/// It speaks to the person, who chose to attach: it never sends the agent
/// after a browser to start.
const UNREACHABLE_ADVICE: &str = "This runner is set to drive a browser you started \
     (\"Use a browser I started\" in the app's settings; `attach_browser` in a headless \
     runner's config.json): start that browser as you set it up, or turn the setting off \
     so the runner launches a browser of its own.";

/// How often an unused browser the runner launched is checked for
/// [`IDLE_CLOSE`].
const IDLE_CHECK: Duration = Duration::from_secs(30);
/// How long a browser the runner launched may take to answer a request to
/// close.
const CLOSE_REQUEST_TIMEOUT: Duration = Duration::from_secs(5);
/// How long a browser the runner launched may take to list its tabs before a
/// command (a browser that does not answer is not taken for closed).
const TAB_CHECK_TIMEOUT: Duration = Duration::from_secs(5);

/// Holds the live CDP connection and the tab it drives across commands.
pub struct BrowserController {
    inner: Arc<Mutex<State>>,
    /// The profiles of the runner's own browser.
    profiles: Profiles,
    /// The DevTools URL of a browser the person started, driven for every
    /// command; `None`: the runner's own browser.
    attach_url: Option<String>,
}

/// The browser the commands drive ([`BrowserController::target`]).
enum Target<'a> {
    /// The runner's own, launched on one of these profiles.
    Managed(&'a Profiles),
    /// One the person started, at this DevTools URL.
    Attach(&'a str),
}

/// The browsers the commands drive: one per person (`profile`) for the
/// runner's own, at most [`BROWSERS_KEPT`], or the one the person started.
#[derive(Default)]
struct State {
    slots: Vec<Slot>,
    /// Why a profile's browser ended, oldest first (at most [`ENDED_KEPT`]),
    /// until that profile's next command is told.
    ended: VecDeque<(String, &'static str)>,
    /// Whether the task closing unused launched browsers runs.
    watching_idle: bool,
}

/// One browser and the tab it drives across commands.
struct Slot {
    /// The profile it runs on ([`ATTACHED`] for the person's browser).
    profile: String,
    session: Option<Session>,
    /// The tab being driven (its CDP target id), kept across a reconnect so the
    /// new session re-attaches to it while it is open.
    tab: Option<String>,
    /// The last command, or the person's last move in the window, for
    /// [`IDLE_CLOSE`] and for which browser makes room.
    last_used: Instant,
    /// The open tabs (id and address) as the idle watch last saw them.
    seen: Vec<(String, String)>,
    /// The page the running command acts in when it is not the driven tab
    /// ([`named_page`]): the one to free if the command gets stuck.
    named: Option<Page>,
}

impl Slot {
    fn new(profile: String) -> Self {
        Self {
            profile,
            session: None,
            tab: None,
            last_used: Instant::now(),
            seen: Vec::new(),
            named: None,
        }
    }
}

/// The slot of the browser the person started.
const ATTACHED: &str = "attached";
/// How many of the runner's own browsers run at once, one per person.
const BROWSERS_KEPT: usize = 3;
/// How many profiles whose browser ended are remembered, to tell them.
const ENDED_KEPT: usize = 32;

const WINDOW_CLOSED: &str = "its window was closed, or it stopped";
const SAT_UNUSED: &str = "it sat unused for 10 minutes";
const MADE_ROOM: &str = "more people's agents used the runner's browser at once than it keeps \
     open (3): the one used least recently was closed";

/// The profile a payload names: the platform names it at delivery (a digest
/// of the person the command acts for); a platform that predates it names
/// none, and every command shares the `default` profile.
fn profile_of(payload: &Value) -> Result<String> {
    match payload.get("profile") {
        None | Some(Value::Null) => Ok("default".to_string()),
        Some(Value::String(key))
            if (1..=64).contains(&key.len())
                && key
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) =>
        {
            Ok(key.clone())
        }
        Some(_) => Err(anyhow!("the command names an invalid browser profile")),
    }
}

impl State {
    /// Remember why `profile`'s browser ended, dropping the oldest notice past
    /// [`ENDED_KEPT`].
    fn note_ended(&mut self, profile: &str, reason: &'static str) {
        self.ended.retain(|(ended, _)| ended != profile);
        if self.ended.len() >= ENDED_KEPT {
            self.ended.pop_front();
        }
        self.ended.push_back((profile.to_string(), reason));
    }

    /// Take why `profile`'s browser ended, if it is still to be told.
    fn take_ended(&mut self, profile: &str) -> Option<&'static str> {
        let at = self.ended.iter().position(|(ended, _)| ended == profile)?;
        self.ended.remove(at).map(|(_, reason)| reason)
    }
}

struct Session {
    // Held for the lifetime of the session: dropping the `Browser` closes the
    // CDP connection, which would invalidate `page`.
    browser: Browser,
    page: Page,
    handler: HandlerTask,
    /// The browser the runner launched for this session; `None` when attached
    /// to the person's. Dropped last: the browser is killed once the
    /// connection to it is gone.
    launched: Option<Launched>,
}

/// The task polling the CDP handler. It owns the WebSocket, so a session that
/// is replaced, or fails halfway through connecting, must not leave it running.
struct HandlerTask(tokio::task::JoinHandle<()>);

impl Drop for HandlerTask {
    fn drop(&mut self) {
        self.0.abort();
    }
}

/// How a failed command relates to the CDP connection.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Lost {
    /// The connection was already gone: the command never reached the browser.
    BeforeSending,
    /// The connection dropped while the command ran: it may have taken effect.
    WhileRunning,
}

/// One open page tab, as the DevTools HTTP endpoint lists it.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
struct Tab {
    id: String,
    title: String,
    url: String,
}

impl BrowserController {
    /// A controller for `target`.
    pub fn new(target: BrowserTarget) -> Self {
        Self {
            inner: Arc::default(),
            profiles: Profiles::new(target.profiles_dir),
            attach_url: target.attach_url,
        }
    }

    /// The browser the commands drive: the one the person started when the
    /// runner is set to attach, else the runner's own.
    fn target(&self) -> Target<'_> {
        match &self.attach_url {
            Some(cdp_url) => Target::Attach(cdp_url),
            None => Target::Managed(&self.profiles),
        }
    }

    /// Run one command, each action bounded by its own time and by `budget`
    /// (the command's budget from the platform).
    pub async fn execute_within(&self, payload: &Value, budget: Duration) -> CommandOutcome {
        match self.execute_inner(payload, budget).await {
            Ok(outcome) => outcome,
            Err(err) => CommandOutcome::failed(format!("browser_control failed: {err:#}")),
        }
    }

    #[cfg(test)]
    async fn execute(&self, payload: &Value) -> CommandOutcome {
        self.execute_within(payload, Duration::from_secs(150)).await
    }

    async fn execute_inner(&self, payload: &Value, budget: Duration) -> Result<CommandOutcome> {
        let action = payload
            .get("action")
            .and_then(|v| v.as_str())
            .ok_or_else(|| anyhow!("missing 'action'"))?;

        let mut state = self.inner.lock().await;
        let target = self.target();
        let managed = matches!(target, Target::Managed(_));
        let at = if managed {
            let profile = profile_of(payload)?;
            self.launched_slot(&mut state, starts_again(action, payload), profile)
                .await?
        } else {
            attached_slot(&mut state)
        };
        let slot = &mut state.slots[at];
        slot.last_used = Instant::now();
        let bound = action_bound(action, payload, budget);
        let outcome = bounded(slot, &target, action, payload, bound).await;
        match outcome {
            Ok(outcome) => Ok(outcome),
            Err(err) => {
                let Some(lost) = connection_loss(&err) else {
                    return Err(err);
                };
                // The session is dead: the next attempt reconnects and re-attaches.
                slot.session = None;
                if managed {
                    // Its browser is gone with it: a retry would run in a new
                    // browser, without the pages of this one.
                    return Err(err.context(format!(
                        "the browser the runner launched closed while '{action}' ran (its \
                         window was closed, or it stopped); the next command opens it again, \
                         signed in as before but without the earlier pages"
                    )));
                }
                if !retry_after_reconnect(action, lost) {
                    return Err(err.context(format!(
                        "the browser connection dropped while '{action}' ran; it was not \
                         run again because it may already have taken effect (the next \
                         command reconnects)"
                    )));
                }
                tracing::warn!(
                    "browser_control: the CDP connection was lost ({err:#}); reconnecting \
                     and running '{action}' again"
                );
                bounded(slot, &target, action, payload, bound)
                    .await
                    .context("after reconnecting to the browser")
            }
        }
    }

    /// The slot of `profile`'s browser, made ready for a command: a browser
    /// that ended on its own is reported once to the command that would
    /// otherwise run on a blank tab (not to one that [`starts_again`]),
    /// and a new person's browser makes room past [`BROWSERS_KEPT`].
    async fn launched_slot(
        &self,
        state: &mut State,
        starts_again: bool,
        profile: String,
    ) -> Result<usize> {
        let at = match state.slots.iter().position(|slot| slot.profile == profile) {
            Some(at) => at,
            None => {
                if state.slots.len() >= BROWSERS_KEPT {
                    let freed = slot_to_free(
                        state
                            .slots
                            .iter()
                            .map(|slot| (slot.session.is_some(), slot.last_used)),
                    )
                    .expect("the slots are full");
                    let mut evicted = state.slots.remove(freed);
                    if evicted.session.is_some() {
                        tracing::info!(
                            "browser_control: closing the browser used least recently to make \
                             room for another person's"
                        );
                        end_session(&mut evicted).await;
                        state.note_ended(&evicted.profile, MADE_ROOM);
                    }
                }
                state.slots.push(Slot::new(profile.clone()));
                state.slots.len() - 1
            }
        };
        let slot = &mut state.slots[at];
        let mut ended = None;
        if slot.session.as_mut().is_some_and(Session::ended) {
            slot.session = None;
            slot.tab = None;
            ended = Some(WINDOW_CLOSED);
        } else if let Some(session) = slot.session.as_ref() {
            // On macOS the browser keeps running once its last window is
            // closed: no tab left is the person closing it.
            let tabs =
                tokio::time::timeout(TAB_CHECK_TIMEOUT, launched_tabs(&session.browser)).await;
            if matches!(tabs, Ok(Ok(tabs)) if tabs.is_empty()) {
                end_session(slot).await;
                ended = Some(WINDOW_CLOSED);
            }
        }
        if let Some(reason) = ended {
            state.note_ended(&profile, reason);
        }
        self.watch_idle(state);
        if let Some(reason) = state.take_ended(&profile) {
            if !starts_again {
                return Err(anyhow!(
                    "the browser the runner launched was closed ({reason}): its pages are \
                     gone, its sign-ins are kept. Navigate to a page to open it again."
                ));
            }
        }
        Ok(at)
    }

    /// Start the task that ends a launched browser left unused for
    /// [`IDLE_CLOSE`]. It holds the state weakly: it ends with the controller,
    /// whose drop ends the browser.
    fn watch_idle(&self, state: &mut State) {
        if state.watching_idle {
            return;
        }
        state.watching_idle = true;
        tokio::spawn(close_when_idle(Arc::downgrade(&self.inner)));
    }
}

/// The slot that makes room for another person's browser: one with no
/// browser open, else the one used least recently.
fn slot_to_free(slots: impl Iterator<Item = (bool, Instant)>) -> Option<usize> {
    slots
        .enumerate()
        .min_by_key(|&(_, (open, last_used))| (open, last_used))
        .map(|(at, _)| at)
}

/// The slot of the browser the person started (its only one).
fn attached_slot(state: &mut State) -> usize {
    if state.slots.is_empty() {
        state.slots.push(Slot::new(ATTACHED.to_string()));
    }
    0
}

/// End each launched browser once nothing happened in it for [`IDLE_CLOSE`]:
/// no command, no tab opened, closed or moved to another address, and (with
/// a window) not the window in front.
async fn close_when_idle(state: Weak<Mutex<State>>) {
    loop {
        tokio::time::sleep(IDLE_CHECK).await;
        let Some(state) = state.upgrade() else {
            return;
        };
        let mut state = state.lock().await;
        let mut ended = Vec::new();
        for slot in &mut state.slots {
            // Only the runner's own browser is closed when unused: a browser
            // the person started stays theirs.
            if !slot.session.as_ref().is_some_and(|s| s.launched.is_some()) {
                continue;
            }
            if slot.session.as_mut().is_some_and(Session::ended) {
                slot.session = None;
                slot.tab = None;
                ended.push((slot.profile.clone(), WINDOW_CLOSED));
                continue;
            }
            if let Some(session) = slot.session.as_ref() {
                // One bound for the whole check: it runs under the state lock.
                let moved =
                    tokio::time::timeout(TAB_CHECK_TIMEOUT, person_moved(session, &mut slot.seen))
                        .await;
                if matches!(moved, Ok(true)) {
                    slot.last_used = Instant::now();
                }
            }
            if slot.last_used.elapsed() >= IDLE_CLOSE {
                tracing::info!(
                    "browser_control: closing a browser the runner launched, unused for {} min",
                    IDLE_CLOSE.as_secs() / 60
                );
                end_session(slot).await;
                ended.push((slot.profile.clone(), SAT_UNUSED));
            }
        }
        for (profile, reason) in ended {
            state.note_ended(&profile, reason);
        }
        let running = state
            .slots
            .iter()
            .any(|slot| slot.session.as_ref().is_some_and(|s| s.launched.is_some()));
        if !running {
            state.watching_idle = false;
            return;
        }
    }
}

/// Whether the person used the browser since the last check: a tab opened,
/// closed or moved to another address (a title changing on its own is not a
/// move), or, with a window, the window in front.
async fn person_moved(session: &Session, seen: &mut Vec<(String, String)>) -> bool {
    let mut moved = false;
    if let Ok(tabs) = launched_tabs(&session.browser).await {
        let now: Vec<(String, String)> = tabs.into_iter().map(|tab| (tab.id, tab.url)).collect();
        if now != *seen {
            *seen = now;
            moved = true;
        }
    }
    if cfg!(feature = "desktop") && !moved {
        moved = window_in_front(&session.browser).await;
    }
    moved
}

/// Whether a tab of the browser has the focus: its window is in front.
async fn window_in_front(browser: &Browser) -> bool {
    const FOCUS_TIMEOUT: Duration = Duration::from_secs(2);
    let Ok(pages) = browser.pages().await else {
        return false;
    };
    for page in pages {
        let focused =
            tokio::time::timeout(FOCUS_TIMEOUT, page.evaluate("document.hasFocus()")).await;
        if let Ok(Ok(focused)) = focused {
            if focused.into_value::<bool>().unwrap_or(false) {
                return true;
            }
        }
    }
    false
}

/// End the session. A browser the runner launched is asked to close, then
/// ended (its profile stays). A browser the person started is never closed:
/// only the connection to it is dropped.
async fn end_session(state: &mut Slot) {
    state.tab = None;
    state.seen.clear();
    let Some(mut session) = state.session.take() else {
        return;
    };
    let Some(launched) = session.launched.take() else {
        return;
    };
    let _ = tokio::time::timeout(CLOSE_REQUEST_TIMEOUT, session.browser.close()).await;
    drop(session);
    launched.end().await;
}

/// How long `action` may run inside the runner: its own bound, never past the
/// command's `budget`. The executor's ceiling (budget plus its grace) leaves
/// the time to free the tab after it ([`recover_after_stuck`]).
fn action_bound(action: &str, payload: &Value, budget: Duration) -> Duration {
    let own = match action {
        "evaluate" => evaluate_timeout(payload),
        "navigate" | "open_tab" => NAVIGATE_BOUND,
        "type" => TYPE_BOUND,
        _ => ACTION_BOUND,
    };
    own.min(budget).max(Duration::from_secs(1))
}

/// Run `action` within `bound`. One that does not finish frees the tab, or
/// resets the session when the tab no longer answers, and fails saying so: a
/// stuck command never holds the browser, nor the runner's turn, for the next
/// one.
async fn bounded(
    slot: &mut Slot,
    target: &Target<'_>,
    action: &str,
    payload: &Value,
    bound: Duration,
) -> Result<CommandOutcome> {
    slot.named = None;
    let finished = tokio::time::timeout(bound, run(slot, target, action, payload)).await;
    match finished {
        Ok(outcome) => {
            slot.named = None;
            outcome
        }
        Err(_) => {
            let recovery = recover_after_stuck(slot).await;
            tracing::warn!(
                "browser_control: '{action}' did not finish within {} s ({recovery:?})",
                bound.as_secs()
            );
            Err(anyhow!(stuck_message(action, bound, &recovery)))
        }
    }
}

/// What freeing the tab after a stuck command did.
#[derive(Debug, PartialEq)]
enum Recovery {
    /// The tab answers again; the steps that freed it.
    Freed(Vec<&'static str>),
    /// A tab the command named, not the driven one, did not answer: it stays
    /// open, and the session goes on with the others.
    NamedTabStuck,
    /// The tab did not answer: the session was dropped (a launched browser
    /// ended, its profile kept), the next command starts a new one.
    Reset,
}

/// Free the tab a command ran in after it outran its bound: dismiss a
/// JavaScript dialog, stop the script running in the page, then check the tab
/// answers within [`UNWEDGE_TIMEOUT`]. A driven tab that still does not answer
/// ends the session, so the next command reconnects (attached browser) or opens
/// the browser again on its profile, sign-ins kept (launched browser).
async fn recover_after_stuck(slot: &mut Slot) -> Recovery {
    let named = slot.named.take();
    let driven = slot.session.as_ref().map(|session| session.page.clone());
    let Some(page) = named.clone().or(driven) else {
        return Recovery::Reset;
    };
    let mut steps = Vec::new();
    let dialog = page.execute(HandleJavaScriptDialogParams::new(false));
    if matches!(
        tokio::time::timeout(UNWEDGE_TIMEOUT, dialog).await,
        Ok(Ok(_))
    ) {
        steps.push("dismissed a dialog");
    }
    let script = page.execute(TerminateExecutionParams::default());
    if matches!(
        tokio::time::timeout(UNWEDGE_TIMEOUT, script).await,
        Ok(Ok(_))
    ) {
        steps.push("stopped the running script");
    }
    let answers = tokio::time::timeout(UNWEDGE_TIMEOUT, page.evaluate("1")).await;
    if matches!(answers, Ok(Ok(_))) {
        return Recovery::Freed(steps);
    }
    if named.is_some() {
        return Recovery::NamedTabStuck;
    }
    end_session(slot).await;
    Recovery::Reset
}

/// The error of a command that outran its bound, with what was done about it.
fn stuck_message(action: &str, bound: Duration, recovery: &Recovery) -> String {
    let head = format!(
        "session reset after stuck command: '{action}' did not finish within {} s",
        bound.as_secs()
    );
    match recovery {
        Recovery::Freed(steps) if steps.is_empty() => format!(
            "{head}; the tab answers again. Check the page (screenshot) before running it again"
        ),
        Recovery::Freed(steps) => format!(
            "{head}; the tab was freed ({}) and answers again. Check the page (screenshot) \
             before running it again",
            steps.join(", ")
        ),
        Recovery::NamedTabStuck => format!(
            "{head}; the tab it names stopped answering and was left open (close_tab closes it). \
             The other tabs are untouched"
        ),
        Recovery::Reset => format!(
            "{head}; the tab stopped answering, so the browser session was dropped. The next \
             command reconnects (a browser the runner launched opens again, signed in as \
             before, without the earlier pages)"
        ),
    }
}

async fn run(
    state: &mut Slot,
    target: &Target<'_>,
    action: &str,
    payload: &Value,
) -> Result<CommandOutcome> {
    match action {
        "list_tabs" => return list_tabs(state, target).await,
        "select_tab" => return select_tab(state, target, payload).await,
        "open_tab" => return open_tab(state, target, payload).await,
        "close_tab" => return close_tab(state, target, payload).await,
        _ => {}
    }
    let Some(id) = requested_tab(payload) else {
        let page = attach(state, target).await?.page.clone();
        return act(&page, action, payload).await;
    };
    let page = named_page(state, target, id).await?;
    let mut outcome = act(&page, action, payload).await?;
    if let Some(Value::Object(result)) = outcome.result.as_mut() {
        result.insert("tab_id".to_string(), json!(id));
        if matches!(action, "type" | "screenshot") {
            result.insert("brought_to_front".to_string(), json!(true));
        }
    }
    Ok(outcome)
}

/// Run `action` on `page`, the driven tab or the one the command names.
async fn act(page: &Page, action: &str, payload: &Value) -> Result<CommandOutcome> {
    match action {
        "navigate" => {
            let url = payload
                .get("url")
                .and_then(|v| v.as_str())
                .ok_or_else(|| anyhow!("'navigate' requires 'url'"))?;
            load(page, url).await?;
            let current = page.url().await.ok().flatten();
            Ok(CommandOutcome::completed(json!({
                "action": "navigate",
                "url": current,
                "ok": true,
            })))
        }
        "click" => {
            let selector = payload
                .get("selector")
                .and_then(|v| v.as_str())
                .ok_or_else(|| anyhow!("'click' requires 'selector'"))?;
            let frame = frame_selector(payload);
            // The element's own click waits for an animation frame, which a
            // hidden tab never gets: a tab the command names is clicked at the
            // element's centre.
            if frame.is_none() && requested_tab(payload).is_none() {
                if let Ok(element) = page.find_element(selector).await {
                    element.click().await.context("clicking")?;
                    return Ok(CommandOutcome::completed(json!({
                        "action": "click", "selector": selector, "ok": true,
                    })));
                }
            }
            let found = locate_in_frames(page, selector, frame, false).await?;
            page.click(found.point).await.context("clicking")?;
            Ok(CommandOutcome::completed(json!({
                "action": "click", "selector": selector, "frame": found.frame, "ok": true,
            })))
        }
        "hover" => {
            // The pointer moved over the element's centre, as a person's mouse:
            // menus and tooltips that open on hover open.
            let selector = payload
                .get("selector")
                .and_then(|v| v.as_str())
                .ok_or_else(|| anyhow!("'hover' requires 'selector'"))?;
            let frame = frame_selector(payload);
            let found = locate_in_frames(page, selector, frame, false).await?;
            let moved = DispatchMouseEventParams::new(
                DispatchMouseEventType::MouseMoved,
                found.point.x,
                found.point.y,
            );
            page.execute(moved).await.context("moving the pointer")?;
            Ok(CommandOutcome::completed(json!({
                "action": "hover", "selector": selector, "frame": found.frame, "ok": true,
            })))
        }
        "type" => {
            let selector = payload
                .get("selector")
                .and_then(|v| v.as_str())
                .ok_or_else(|| anyhow!("'type' requires 'selector'"))?;
            let text = payload
                .get("text")
                .and_then(|v| v.as_str())
                .ok_or_else(|| anyhow!("'type' requires 'text'"))?;
            let frame = frame_selector(payload);
            // Keys only reach the focused element of the foreground tab: show
            // the driven tab first, click the field as a person would, then
            // focus it in the page (a click on an overlay or a hidden tab
            // leaves the focus on the body), and insert the whole text in one
            // CDP call: per-key dispatch could outlast the command budget on a
            // password field and leave it empty. Each stage is bounded and a
            // timeout names the stage that hung.
            staged("bringing the tab to the front", page.bring_to_front()).await?;
            let found = staged(
                "locating the field",
                locate_in_frames(page, selector, frame, false),
            )
            .await?;
            staged("clicking the field", page.click(found.point))
                .await
                .ok();
            let found_frame = staged(
                "focusing the field",
                locate_in_frames(page, selector, frame, true),
            )
            .await?
            .frame;
            staged(
                "inserting the text",
                page.execute(InsertTextParams::new(text)),
            )
            .await?;
            // The length of what the focused field holds now, never its value:
            // the text may be a password.
            let value_length = staged(
                "reading the field back",
                evaluate_value(page, FOCUSED_VALUE_LENGTH, TYPE_STAGE_TIMEOUT),
            )
            .await
            .ok()
            .and_then(|(value, _)| value)
            .and_then(|value| value.as_u64());
            let text_length = text.chars().count();
            check_typed(selector, text_length, value_length)?;
            Ok(CommandOutcome::completed(json!({
                "action": "type",
                "selector": selector,
                "frame": found_frame,
                "text_length": text_length,
                "value_length": value_length,
                "ok": true,
            })))
        }
        "get_content" => {
            let content = match frame_selector(payload) {
                None => page.content().await.context("reading content")?,
                Some(frame) => frame_content(page, frame).await?,
            };
            Ok(CommandOutcome::completed(json!({
                "action": "get_content",
                "frame": frame_selector(payload),
                "content": content,
            })))
        }
        "evaluate" => {
            let expression = payload
                .get("expression")
                .and_then(|v| v.as_str())
                .filter(|s| !s.trim().is_empty())
                .ok_or_else(|| anyhow!("'evaluate' requires 'expression'"))?;
            // Past the command's bound ([`action_bound`]): the bound fires
            // first and frees the tab, a promise that never settles included.
            let timeout = evaluate_timeout(payload) + EVALUATE_MARGIN;
            let (value, description) = evaluate_value(page, expression, timeout).await?;
            let (result, truncated) = evaluation_text(value.as_ref(), description.as_deref());
            Ok(CommandOutcome::completed(json!({
                "action": "evaluate",
                "result": result,
                "truncated": truncated,
            })))
        }
        "screenshot" => {
            // A tab in the background produces no frame to capture: show the
            // driven tab first, as the evidence is about it.
            page.bring_to_front()
                .await
                .context("bringing the tab to the front")?;
            let bytes = page
                .screenshot(
                    ScreenshotParams::builder()
                        .format(CaptureScreenshotFormat::Png)
                        .full_page(false)
                        .build(),
                )
                .await
                .context("capturing page screenshot")?;
            // Evidence provenance: WHERE the capture was taken (live URL +
            // page title of the authenticated session) and the hash of the
            // exact bytes, computed on the capturing machine. The platform
            // re-hashes on receipt and records the verification verdict.
            let url = page.url().await.ok().flatten();
            let title: Option<String> = page
                .evaluate("document.title")
                .await
                .ok()
                .and_then(|r| r.into_value::<String>().ok());
            let sha256 = hex::encode(Sha256::digest(&bytes));
            let now = chrono::Utc::now();
            let result = json!({
                "action": "screenshot",
                "captured_at": now.to_rfc3339(),
                "bytes": bytes.len(),
                "sha256": sha256,
                "url": url,
                "title": title,
            });
            let filename = format!("browser-{}.png", now.format("%Y%m%dT%H%M%SZ"));
            Ok(CommandOutcome::completed_file(
                result,
                FilePart {
                    bytes,
                    filename,
                    content_type: "image/png".to_string(),
                },
            ))
        }
        other => Err(unknown_action(other)),
    }
}

/// An action this build does not have: most likely one the platform added
/// since.
fn unknown_action(action: &str) -> anyhow::Error {
    anyhow!(
        "unknown browser action '{action}': this runner is version {AGENT_VERSION}; if the \
         platform offers the action, update the runner (Check for updates in XTM One Desktop)"
    )
}

/// Go to `url` and wait for its load.
async fn load(page: &Page, url: &str) -> Result<()> {
    page.goto(url).await.context("navigating")?;
    page.wait_for_navigation()
        .await
        .context("waiting for navigation")?;
    Ok(())
}

/// The `frame` of a payload: a CSS selector of an iframe of the top document,
/// `None` when absent or blank.
fn frame_selector(payload: &Value) -> Option<&str> {
    payload
        .get("frame")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
}

/// `type`: the bound on each of its stages (locate, focus, insert, read back),
/// so a field that never answers fails well inside the command budget.
const TYPE_STAGE_TIMEOUT: Duration = Duration::from_secs(15);

/// The length of the focused field's value (inside same-origin iframes too),
/// or of the text of a focused contenteditable element; `null` when the
/// focused element holds no text (the body, a button).
const FOCUSED_VALUE_LENGTH: &str = "(() => { let el = document.activeElement; \
    while (el && el.contentDocument && el.contentDocument.activeElement) { el = el.contentDocument.activeElement; } \
    if (el && typeof el.value === 'string') return el.value.length; \
    return el && el.isContentEditable ? (el.textContent || '').length : null; })()";

/// A `type` of a non-empty text that left the focused field empty (or left the
/// focus on an element that holds no text) failed: say so instead of `ok`.
/// The error names the selector, never the text, which may be a secret.
fn check_typed(selector: &str, text_length: usize, value_length: Option<u64>) -> Result<()> {
    if text_length == 0 || value_length.is_some_and(|length| length > 0) {
        return Ok(());
    }
    Err(anyhow!(
        "nothing typed into '{selector}': the focused element held no text afterwards \
         (the field could not take the focus, or the tab is not in the foreground); \
         check the selector, or select_tab the tab first"
    ))
}

/// Run one stage of a `type` within [`TYPE_STAGE_TIMEOUT`]; a timeout or an
/// error names the stage.
async fn staged<T, E, F>(stage: &str, future: F) -> Result<T>
where
    F: std::future::Future<Output = std::result::Result<T, E>>,
    E: Into<anyhow::Error>,
{
    match tokio::time::timeout(TYPE_STAGE_TIMEOUT, future).await {
        Err(_) => Err(anyhow!(
            "typing: {stage} did not finish within {} s",
            TYPE_STAGE_TIMEOUT.as_secs()
        )),
        Ok(result) => result
            .map_err(Into::<anyhow::Error>::into)
            .with_context(|| format!("typing: {stage}")),
    }
}

/// How long an `evaluate` may run: `timeout` seconds, 30 by default, within
/// 1 to 120.
fn evaluate_timeout(payload: &Value) -> Duration {
    let secs = payload
        .get("timeout")
        .and_then(Value::as_f64)
        .filter(|s| s.is_finite())
        .unwrap_or(EVALUATE_DEFAULT_TIMEOUT_SECS)
        .clamp(1.0, EVALUATE_MAX_TIMEOUT_SECS);
    Duration::from_secs_f64(secs)
}

/// The text of an evaluation result: a string as it is, any other JSON value
/// serialised, a value that does not serialise (a DOM node, a function) by its
/// description; cut at [`EVALUATE_MAX_CHARS`] characters, with whether it was.
fn evaluation_text(value: Option<&Value>, description: Option<&str>) -> (String, bool) {
    let text = match value {
        Some(Value::String(text)) => text.clone(),
        Some(other) => other.to_string(),
        None => description.unwrap_or("undefined").to_string(),
    };
    match text.char_indices().nth(EVALUATE_MAX_CHARS) {
        Some((end, _)) => (text[..end].to_string(), true),
        None => (text, false),
    }
}

/// A script with its `__NAME__` placeholders replaced by JSON literals, which
/// are valid JavaScript literals whatever quotes or newlines a selector holds.
fn with_literals(script: &str, literals: &[(&str, Value)]) -> String {
    literals
        .iter()
        .fold(script.to_string(), |script, (name, value)| {
            script.replace(name, &value.to_string())
        })
}

/// Run `expression` in the tab, promises awaited, the value returned by value.
/// Answers the value (`None` when it has no JSON form) and the remote object's
/// description.
async fn evaluate_value(
    page: &Page,
    expression: &str,
    timeout: Duration,
) -> Result<(Option<Value>, Option<String>)> {
    let params = EvaluateParams::builder()
        .expression(expression)
        .await_promise(true)
        .return_by_value(true)
        .build()
        .map_err(|e| anyhow!("building the evaluation: {e}"))?;
    let evaluated = tokio::time::timeout(timeout, page.evaluate_expression(params))
        .await
        .map_err(|_| {
            anyhow!(
                "the expression did not finish within {} s",
                timeout.as_secs_f64()
            )
        })?
        .context("evaluating the expression")?;
    Ok((
        evaluated.value().cloned(),
        evaluated.object().description.clone(),
    ))
}

/// Where a `click` / `type` target found in an iframe is.
#[derive(Debug)]
struct Located {
    /// Its centre in the top viewport, where a CDP mouse event lands.
    point: Point,
    /// The iframes it was found through (`None`: the top document).
    frame: Option<String>,
}

/// Find `selector` in the iframe `frame`, or in the top document's same-origin
/// iframes, and answer where to click it ([`FIND_IN_FRAMES_JS`]).
async fn locate_in_frames(
    page: &Page,
    selector: &str,
    frame: Option<&str>,
    focus: bool,
) -> Result<Located> {
    let script = with_literals(
        FIND_IN_FRAMES_JS,
        &[
            ("__SELECTOR__", json!(selector)),
            ("__FRAME__", json!(frame)),
            ("__FOCUS__", json!(focus)),
        ],
    );
    let (value, _) = evaluate_value(page, &script, FRAME_LOOKUP_TIMEOUT)
        .await
        .with_context(|| format!("finding '{selector}'"))?;
    located(value.unwrap_or(Value::Null), selector)
}

/// The answer of [`FIND_IN_FRAMES_JS`] as a [`Located`], or its reason.
fn located(answer: Value, selector: &str) -> Result<Located> {
    if answer.get("found").and_then(Value::as_bool) != Some(true) {
        let reason = answer
            .get("reason")
            .and_then(Value::as_str)
            .map(str::to_string)
            .unwrap_or_else(|| format!("no element matches '{selector}'"));
        return Err(anyhow!(reason));
    }
    let coordinate = |key: &str| {
        answer
            .get(key)
            .and_then(Value::as_f64)
            .filter(|v| v.is_finite())
            .ok_or_else(|| anyhow!("'{selector}' was found but has no position on the page"))
    };
    Ok(Located {
        point: Point::new(coordinate("x")?, coordinate("y")?),
        frame: answer
            .get("frame")
            .and_then(Value::as_str)
            .map(str::to_string),
    })
}

/// The HTML of the iframe `frame` of the top document ([`FRAME_CONTENT_JS`]).
async fn frame_content(page: &Page, frame: &str) -> Result<String> {
    let script = with_literals(FRAME_CONTENT_JS, &[("__FRAME__", json!(frame))]);
    let (value, _) = evaluate_value(page, &script, FRAME_LOOKUP_TIMEOUT)
        .await
        .with_context(|| format!("reading the iframe '{frame}'"))?;
    let answer = value.unwrap_or(Value::Null);
    if answer.get("ok").and_then(Value::as_bool) != Some(true) {
        let reason = answer
            .get("reason")
            .and_then(Value::as_str)
            .unwrap_or("the iframe could not be read");
        return Err(anyhow!(reason.to_string()));
    }
    Ok(answer
        .get("content")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string())
}

/// The session, connected and attached to the tab being driven.
///
/// Reconnects when there is no session or its CDP handler ended (the
/// connection closed), and re-attaches when the driven tab was closed: to the
/// same tab while it is open, else to the browser's active tab. A runner that
/// launches its own browser launches one when none runs.
async fn attach<'a>(state: &'a mut Slot, target: &Target<'_>) -> Result<&'a mut Session> {
    if state.session.as_mut().is_some_and(Session::ended) {
        tracing::warn!("browser_control: the CDP connection had ended; reconnecting");
        state.session = None;
    }
    let cdp_url = match target {
        Target::Managed(profiles) => return attach_launched(state, profiles).await,
        Target::Attach(cdp_url) => cdp_url,
    };
    let tabs = open_tabs(cdp_url).await?;
    let wanted = choose_tab(&tabs, state.tab.as_deref()).map(|tab| tab.id.clone());
    let session = match state.session.take() {
        Some(mut session) => {
            if wanted.as_deref() != Some(session.page.target_id().as_ref()) {
                session.page = page_for(&session.browser, wanted.as_deref()).await?;
            }
            session
        }
        None => Session::connect(cdp_url, wanted.as_deref()).await?,
    };
    state.tab = Some(session.page.target_id().as_ref().to_string());
    Ok(state.session.insert(session))
}

/// [`attach`] for a browser the runner launches. The session stays in the
/// state while the tab is chosen, so a tab that fails to attach never ends the
/// browser.
async fn attach_launched<'a>(state: &'a mut Slot, profiles: &Profiles) -> Result<&'a mut Session> {
    let Slot {
        session: slot,
        tab,
        profile,
        ..
    } = state;
    if slot.is_none() {
        *tab = None;
        *slot = Some(Session::launch(profiles, profile).await?);
    }
    let session = slot.as_mut().expect("a session was just launched");
    let mut tabs = launched_tabs(&session.browser).await?;
    if !tabs
        .iter()
        .any(|open| Some(open.id.as_str()) == tab.as_deref())
    {
        // The driven tab is gone: take the one in front.
        order_by_activity(&session.browser, &mut tabs).await;
    }
    let wanted = choose_tab(&tabs, tab.as_deref()).map(|tab| tab.id.clone());
    if wanted.as_deref() != Some(session.page.target_id().as_ref()) {
        session.page = page_for(&session.browser, wanted.as_deref()).await?;
    }
    *tab = Some(session.page.target_id().as_ref().to_string());
    Ok(session)
}

impl Session {
    async fn connect(cdp_url: &str, tab: Option<&str>) -> Result<Self> {
        let (browser, handler) = Browser::connect(browser_socket(cdp_url).await?)
            .await
            .map_err(|e| unreachable_error(cdp_url, &e.to_string()))?;
        let handler = HandlerTask::spawn(handler);
        // The handler's target discovery reports the tabs already open; never
        // `fetch_targets`, whose answer re-creates every target and attaches it
        // again, leaving a tab with several sessions that its events split over.
        let page = page_for(&browser, tab).await?;
        Ok(Self {
            browser,
            page,
            handler,
            launched: None,
        })
    }

    /// Launch the runner's own browser and drive its first tab. A browser that
    /// does not answer within [`LAUNCH_TIMEOUT`] is ended.
    async fn launch(profiles: &Profiles, profile: &str) -> Result<Self> {
        let (browser, handler, launched) = managed_browser::launch(profiles, profile).await?;
        let handler = HandlerTask::spawn(handler);
        let mut launched = Some(launched);
        let answered = tokio::time::timeout(LAUNCH_TIMEOUT, browser.version()).await;
        if !matches!(answered, Ok(Ok(_))) {
            let detail = match answered {
                Ok(Err(err)) => err.to_string(),
                _ => format!("no answer within {} s", LAUNCH_TIMEOUT.as_secs()),
            };
            let exited = launched.as_mut().is_some_and(Launched::exited);
            let name = launched
                .as_ref()
                .map_or("CHROME", |launched| launched.browser);
            let advice = policy_block_of(name)
                .or_else(|| exited.then(sandbox_hint).flatten())
                .unwrap_or_default();
            return Err(anyhow!(
                "the browser the runner launched ({name}) {} ({detail}). {advice}",
                if exited {
                    "exited at once"
                } else {
                    "did not answer"
                }
            ));
        }
        if !profiles.restores_last_session(profile) {
            if let Err(err) = restore_last_session(&browser).await {
                tracing::warn!(
                    "browser_control: could not set the browser to continue where it left off \
                     ({err:#}): closing its window will drop the session cookies"
                );
            }
        }
        let tabs = launched_tabs(&browser).await?;
        let page = page_for(&browser, tabs.first().map(|tab| tab.id.as_str())).await?;
        Ok(Self {
            browser,
            page,
            handler,
            launched,
        })
    }

    /// Whether the connection ended, or the launched browser exited.
    fn ended(&mut self) -> bool {
        self.handler.0.is_finished() || self.launched.as_mut().is_some_and(Launched::exited)
    }
}

/// How long the browser's settings page may take to set
/// [`restore_last_session`].
const SETTING_TIMEOUT: Duration = Duration::from_secs(10);

/// Set the browser's own "continue where you left off" (`session.restore_on_startup`
/// 1). Without it, on Windows and Linux the browser deletes the session
/// cookies when a profile's last window closes: `--restore-last-session` only
/// holds while it starts. The setting is signed by the browser, so it is set
/// through its settings page, in a background tab closed right after.
async fn restore_last_session(browser: &Browser) -> Result<()> {
    let params = CreateTargetParams::builder()
        .url("about:blank")
        .background(true)
        .build()
        .map_err(|e| anyhow!("building the settings tab: {e}"))?;
    // One bound for all of it: it runs under the state lock, while launching.
    let deadline = Instant::now() + SETTING_TIMEOUT;
    let page = tokio::time::timeout_at(deadline, browser.new_page(params))
        .await
        .map_err(|_| anyhow!("its settings tab did not open"))?
        .context("opening a tab for the browser's settings")?;
    let set = tokio::time::timeout_at(deadline, async {
        // Navigated without waiting for its load: Edge redirects it to
        // edge://settings, a load the client would wait for in vain.
        page.execute(NavigateParams::new("chrome://settings/onStartup"))
            .await
            .context("opening the browser's settings")?;
        // Tried again until the page has loaded its settings API.
        loop {
            match evaluate_value(&page, RESTORE_LAST_SESSION, TAB_CHECK_TIMEOUT).await {
                Ok((Some(Value::Bool(true)), _)) => return Ok(()),
                Ok((Some(Value::Bool(false)), _)) => {
                    bail!("the browser refused it (a policy may set it)")
                }
                _ => tokio::time::sleep(Duration::from_millis(100)).await,
            }
        }
    })
    .await
    .unwrap_or_else(|_| Err(anyhow!("its settings page did not answer")));
    let _ = tokio::time::timeout(TAB_CHECK_TIMEOUT, page.close()).await;
    set
}

/// Sets "continue where you left off" in the settings page; answers whether
/// it holds.
const RESTORE_LAST_SESSION: &str = r#"(async () => {
  if (typeof chrome !== 'object' || !chrome.settingsPrivate) return null;
  const name = 'session.restore_on_startup';
  if ((await chrome.settingsPrivate.getPref(name)).value === 1) return true;
  await chrome.settingsPrivate.setPref(name, 1, '');
  return (await chrome.settingsPrivate.getPref(name)).value === 1;
})()"#;

impl HandlerTask {
    fn spawn(mut handler: chromiumoxide::Handler) -> Self {
        Self(tokio::spawn(async move {
            // A message the protocol crate cannot parse is skipped: ending the
            // handler on it dropped the command channel, and every later
            // command failed with "send failed because receiver is gone".
            // Only a broken connection ends the handler.
            while let Some(event) = handler.next().await {
                match event {
                    Ok(()) => {}
                    Err(err @ (CdpError::Ws(_) | CdpError::Io(_))) => {
                        tracing::warn!("browser_control: the CDP connection broke: {err}");
                        break;
                    }
                    Err(err) => tracing::debug!("browser_control: CDP message skipped: {err}"),
                }
            }
        }))
    }
}

/// The open page tabs of a browser the runner launched, read over CDP: it has
/// no DevTools HTTP endpoint.
async fn launched_tabs(browser: &Browser) -> Result<Vec<Tab>> {
    let targets = browser
        .execute(GetTargetsParams::default())
        .await
        .context("listing the browser's tabs")?;
    Ok(target_tabs(&targets.result.target_infos))
}

/// The page tabs among CDP targets, in the order the browser gives them.
fn target_tabs(targets: &[TargetInfo]) -> Vec<Tab> {
    targets
        .iter()
        .filter(|target| is_tab(&target.r#type, &target.url))
        .map(|target| Tab {
            id: target.target_id.as_ref().to_string(),
            title: target.title.clone(),
            url: target.url.clone(),
        })
        .collect()
}

/// A page target is a tab; a DevTools window is not.
fn is_tab(kind: &str, url: &str) -> bool {
    kind == "page" && !url.starts_with("devtools://")
}

/// The open tabs of the browser being driven, the one the person uses first:
/// the HTTP endpoint of a browser the person started lists them most recently
/// active first; for a launched one, read over CDP (unordered), the tabs in
/// front of their window come first ([`order_by_activity`]).
async fn tabs_of(state: &mut Slot, target: &Target<'_>) -> Result<Vec<Tab>> {
    match target {
        Target::Attach(cdp_url) => open_tabs(cdp_url).await,
        Target::Managed(_) => {
            let session = attach(state, target).await?;
            let mut tabs = launched_tabs(&session.browser).await?;
            order_by_activity(&session.browser, &mut tabs).await;
            Ok(tabs)
        }
    }
}

/// Put first the tabs in front of their window (`document.visibilityState`
/// is `visible`), the most recent target first among them: a sign-in window
/// opened over the first one wins. Best-effort: a tab that does not answer
/// within a moment counts as hidden.
async fn order_by_activity(browser: &Browser, tabs: &mut [Tab]) {
    const VISIBILITY_TIMEOUT: Duration = Duration::from_secs(2);
    let Ok(pages) = browser.pages().await else {
        return;
    };
    let mut visible = Vec::new();
    for page in pages {
        let state = tokio::time::timeout(
            VISIBILITY_TIMEOUT,
            page.evaluate("document.visibilityState"),
        )
        .await;
        if let Ok(Ok(state)) = state {
            if state.into_value::<String>().ok().as_deref() == Some("visible") {
                visible.push(page.target_id().as_ref().to_string());
            }
        }
    }
    let rank = |tab: &Tab, index: usize| {
        let shown = visible.contains(&tab.id);
        // Visible first, then the later targets (opened more recently) first.
        (!shown, std::cmp::Reverse(index))
    };
    let mut ranked: Vec<(usize, Tab)> = tabs.iter().cloned().enumerate().collect();
    ranked.sort_by_key(|(index, tab)| rank(tab, *index));
    for (slot, (_, tab)) in tabs.iter_mut().zip(ranked) {
        *slot = tab;
    }
}

/// The page of tab `tab`, or a new blank tab when the browser has none open.
async fn page_for(browser: &Browser, tab: Option<&str>) -> Result<Page> {
    let Some(id) = tab else {
        return browser
            .new_page("about:blank")
            .await
            .context("opening a tab");
    };
    // The handler attaches a discovered tab asynchronously and initialises it
    // before it answers any of the page's messages: wait for its main frame,
    // bounded.
    let deadline = tokio::time::Instant::now() + ATTACH_TIMEOUT;
    loop {
        let attached = match browser.get_page(TargetId::from(id.to_string())).await {
            Ok(page) => match page.mainframe().await {
                Ok(Some(_)) => return Ok(page),
                Ok(None) => None,
                Err(err) => Some(err),
            },
            Err(CdpError::NotFound) => None,
            Err(err) => Some(err),
        };
        if let Some(err) = attached {
            return Err(anyhow::Error::from(err).context(format!("attaching to tab {id}")));
        }
        if tokio::time::Instant::now() >= deadline {
            return Err(anyhow!(
                "tab {id} was not ready within {}s; select another tab with select_tab",
                ATTACH_TIMEOUT.as_secs()
            ));
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

async fn list_tabs(state: &mut Slot, target: &Target<'_>) -> Result<CommandOutcome> {
    let tabs = tabs_of(state, target).await?;
    Ok(CommandOutcome::completed(json!({
        "action": "list_tabs",
        "count": tabs.len(),
        "tabs": tabs_json(&tabs, state.tab.as_deref()),
    })))
}

/// The tabs as `list_tabs` reports them: `active` is the tab the user used
/// last, `driven` the one browser_control acts on.
fn tabs_json(tabs: &[Tab], driven: Option<&str>) -> Vec<Value> {
    tabs.iter()
        .enumerate()
        .map(|(index, tab)| {
            json!({
                "tab_id": tab.id,
                "title": tab.title,
                "url": tab.url,
                "active": index == 0,
                "driven": Some(tab.id.as_str()) == driven,
            })
        })
        .collect()
}

/// The `tab_id` a payload names, `None` when absent or blank.
fn requested_tab(payload: &Value) -> Option<&str> {
    payload
        .get("tab_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|id| !id.is_empty())
}

fn no_open_tab(id: &str) -> anyhow::Error {
    anyhow!("no open tab has id '{id}': list_tabs gives the ids of the open tabs")
}

async fn select_tab(
    state: &mut Slot,
    target: &Target<'_>,
    payload: &Value,
) -> Result<CommandOutcome> {
    let tabs = tabs_of(state, target).await?;
    let tab = match requested_tab(payload) {
        Some(id) => tabs
            .iter()
            .find(|tab| tab.id == id)
            .ok_or_else(|| no_open_tab(id))?,
        None => tabs
            .first()
            .ok_or_else(|| anyhow!("the browser has no open tab"))?,
    }
    .clone();
    state.tab = Some(tab.id.clone());
    let session = attach(state, target).await?;
    session
        .page
        .bring_to_front()
        .await
        .context("bringing the tab to the front")?;
    Ok(CommandOutcome::completed(json!({
        "action": "select_tab",
        "tab_id": tab.id,
        "title": tab.title,
        "url": tab.url,
    })))
}

/// The page of the open tab `id`, for a command that names one: the driven
/// tab stays the driven one. An id no open tab has is refused, and the command
/// acts on no other tab. A tab other than the driven one is noted in the slot
/// ([`Slot::named`]), so it is the one freed when the command gets stuck.
async fn named_page(state: &mut Slot, target: &Target<'_>, id: &str) -> Result<Page> {
    let session = attach(state, target).await?;
    let tabs = current_tabs(&session.browser, target).await?;
    if !tabs.iter().any(|tab| tab.id == id) {
        return Err(no_open_tab(id));
    }
    if session.page.target_id().as_ref() == id {
        return Ok(session.page.clone());
    }
    let page = page_for(&session.browser, Some(id)).await?;
    state.named = Some(page.clone());
    Ok(page)
}

/// The open tabs, whatever their order.
async fn current_tabs(browser: &Browser, target: &Target<'_>) -> Result<Vec<Tab>> {
    match target {
        Target::Attach(cdp_url) => open_tabs(cdp_url).await,
        Target::Managed(_) => launched_tabs(browser).await,
    }
}

/// Open a tab, at `url` when given. It becomes the driven tab, in front,
/// unless `background`: the driven tab then stays both. The tab opens blank
/// first, so an address that does not load still answers with the tab's id.
async fn open_tab(
    state: &mut Slot,
    target: &Target<'_>,
    payload: &Value,
) -> Result<CommandOutcome> {
    let url = payload
        .get("url")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|url| !url.is_empty());
    let background = payload
        .get("background")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let params = CreateTargetParams::builder()
        .url("about:blank")
        .background(background)
        .build()
        .map_err(|e| anyhow!("building the new tab: {e}"))?;
    let session = attach(state, target).await?;
    let page = session
        .browser
        .new_page(params)
        .await
        .context("opening a tab")?;
    let id = page.target_id().as_ref().to_string();
    if background {
        state.named = Some(page.clone());
    } else {
        session.page = page.clone();
        state.tab = Some(id.clone());
        page.bring_to_front()
            .await
            .context("bringing the new tab to the front")?;
    }
    if let Some(url) = url {
        let loaded = tokio::time::timeout(OPEN_TAB_LOAD, load(&page, url))
            .await
            .unwrap_or_else(|_| {
                Err(anyhow!(
                    "the page did not finish loading within {} s",
                    OPEN_TAB_LOAD.as_secs()
                ))
            });
        loaded.with_context(|| format!("the new tab {id} is open, but not its page"))?;
    }
    Ok(CommandOutcome::completed(json!({
        "action": "open_tab",
        "tab_id": id,
        "url": page.url().await.ok().flatten(),
        "driven": !background,
        "driven_tab_id": state.tab,
    })))
}

/// Close the tab `tab_id`, and answer the driven one afterwards: the same, or
/// the active tab when the driven one was closed. The browser's last tab
/// leaves a blank one, so its window stays.
async fn close_tab(
    state: &mut Slot,
    target: &Target<'_>,
    payload: &Value,
) -> Result<CommandOutcome> {
    let id = requested_tab(payload)
        .ok_or_else(|| anyhow!("'close_tab' requires 'tab_id' (list_tabs gives them)"))?;
    let session = attach(state, target).await?;
    let tabs = current_tabs(&session.browser, target).await?;
    if !tabs.iter().any(|tab| tab.id == id) {
        return Err(no_open_tab(id));
    }
    if tabs.len() == 1 {
        page_for(&session.browser, None).await?;
    }
    session
        .browser
        .execute(CloseTargetParams::new(TargetId::from(id.to_string())))
        .await
        .context("closing the tab")?;
    let deadline = Instant::now() + ATTACH_TIMEOUT;
    while current_tabs(&session.browser, target)
        .await?
        .iter()
        .any(|tab| tab.id == id)
    {
        if Instant::now() >= deadline {
            bail!(
                "tab {id} was still open {} s after it was asked to close",
                ATTACH_TIMEOUT.as_secs()
            );
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    // Takes the active tab when the driven one is gone.
    let page = attach(state, target).await?.page.clone();
    Ok(CommandOutcome::completed(json!({
        "action": "close_tab",
        "closed_tab_id": id,
        "driven_tab_id": state.tab,
        "url": page.url().await.ok().flatten(),
    })))
}

/// The open page tabs, most recently active first.
async fn open_tabs(cdp_url: &str) -> Result<Vec<Tab>> {
    let list = devtools_json(cdp_url, "list")
        .await
        .context("listing the browser's tabs")?;
    Ok(page_tabs(&list))
}

/// The WebSocket address of the browser behind `cdp_url`. Asked here, never by
/// chromiumoxide: its own HTTP client panics in a process where nothing has
/// chosen a TLS provider yet.
async fn browser_socket(cdp_url: &str) -> Result<String> {
    let cdp_url = cdp_url.trim();
    if !cdp_url.starts_with("http") {
        return Ok(cdp_url.to_string());
    }
    let version = devtools_json(cdp_url, "version")
        .await
        .context("asking the browser for its address")?;
    version
        .get("webSocketDebuggerUrl")
        .and_then(Value::as_str)
        .map(str::to_string)
        .ok_or_else(|| unreachable_error(cdp_url, "it names no WebSocket address"))
}

/// The answer of the DevTools endpoint's `/json/{what}`.
async fn devtools_json(cdp_url: &str, what: &str) -> Result<Value> {
    let base = devtools_http_base(cdp_url)?;
    let client = reqwest::Client::builder()
        .timeout(DEVTOOLS_HTTP_TIMEOUT)
        // The endpoint is on this machine: an environment proxy has no business
        // relaying it.
        .no_proxy()
        .build()
        .context("building the DevTools HTTP client")?;
    let response = client
        .get(format!("{base}/json/{what}"))
        .send()
        .await
        .map_err(|e| unreachable_error(cdp_url, &e.to_string()))?;
    response
        .error_for_status()
        .context("the DevTools endpoint refused")?
        .json()
        .await
        .context("reading the DevTools endpoint's answer")
}

/// The page tabs of a `/json/list` answer, in its order: the browser lists its
/// targets most recently active first. DevTools windows are not tabs.
fn page_tabs(list: &Value) -> Vec<Tab> {
    list.as_array()
        .into_iter()
        .flatten()
        .filter_map(|target| {
            let url = target
                .get("url")
                .and_then(Value::as_str)
                .unwrap_or_default();
            if !is_tab(target.get("type")?.as_str()?, url) {
                return None;
            }
            Some(Tab {
                id: target.get("id")?.as_str()?.to_string(),
                title: target
                    .get("title")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string(),
                url: url.to_string(),
            })
        })
        .collect()
}

/// The tab to drive: `driven` while it is open, else the active one.
fn choose_tab<'a>(tabs: &'a [Tab], driven: Option<&str>) -> Option<&'a Tab> {
    driven
        .and_then(|id| tabs.iter().find(|tab| tab.id == id))
        .or_else(|| tabs.first())
}

/// The HTTP origin of the DevTools endpoint, from its `http(s)` or `ws(s)` URL.
fn devtools_http_base(cdp_url: &str) -> Result<String> {
    let url = url::Url::parse(cdp_url.trim())
        .with_context(|| format!("the browser CDP URL '{cdp_url}' is not a URL"))?;
    let scheme = match url.scheme() {
        "http" | "ws" => "http",
        "https" | "wss" => "https",
        other => {
            return Err(anyhow!(
                "the browser CDP URL '{cdp_url}' must be http(s) or ws(s), not {other}"
            ))
        }
    };
    let host = url
        .host_str()
        .ok_or_else(|| anyhow!("the browser CDP URL '{cdp_url}' names no host"))?;
    Ok(match url.port() {
        Some(port) => format!("{scheme}://{host}:{port}"),
        None => format!("{scheme}://{host}"),
    })
}

/// How a failed command relates to the CDP connection, `None` when it is not
/// about the connection at all.
fn connection_loss(err: &anyhow::Error) -> Option<Lost> {
    err.chain()
        .find_map(|cause| match cause.downcast_ref::<CdpError>()? {
            CdpError::ChannelSendError(ChannelError::Send(_)) => Some(Lost::BeforeSending),
            CdpError::ChannelSendError(ChannelError::Canceled(_)) | CdpError::Ws(_) => {
                Some(Lost::WhileRunning)
            }
            _ => None,
        })
}

/// Whether an action is run again once the connection is back. A command that
/// never reached the browser always is; one cut while it ran only when running
/// it twice changes nothing (a read, a navigation to the same address).
fn retry_after_reconnect(action: &str, lost: Lost) -> bool {
    lost == Lost::BeforeSending
        || matches!(
            action,
            "navigate" | "screenshot" | "get_content" | "select_tab"
        )
}

/// Whether a command may start again in a browser that was closed: it needs
/// none of its pages. One that names a tab does.
fn starts_again(action: &str, payload: &Value) -> bool {
    matches!(action, "list_tabs" | "open_tab")
        || (action == "navigate" && requested_tab(payload).is_none())
}

fn unreachable_error(cdp_url: &str, detail: &str) -> anyhow::Error {
    let advice = browser_policy_block().unwrap_or_else(|| UNREACHABLE_ADVICE.to_string());
    anyhow!("could not reach the browser's DevTools endpoint at {cdp_url} ({detail}). {advice}")
}

/// The browsers whose remote debugging an enterprise policy can turn off: the
/// short name the host facts give it, its name, the policy registry key
/// (Windows) and the managed policy folder (Linux).
const POLICY_BROWSERS: &[(&str, &str, &str, &str)] = &[
    (
        "edge",
        "Microsoft Edge",
        r"SOFTWARE\Policies\Microsoft\Edge",
        "/etc/opt/edge/policies/managed",
    ),
    (
        "chrome",
        "Google Chrome",
        r"SOFTWARE\Policies\Google\Chrome",
        "/etc/opt/chrome/policies/managed",
    ),
    (
        "chromium",
        "Chromium",
        r"SOFTWARE\Policies\Chromium",
        "/etc/chromium/policies/managed",
    ),
];

/// One line naming a browser whose `RemoteDebuggingAllowed` policy is off, if
/// any: for a browser the person started, whichever it may be.
///
/// Such a browser starts with `--remote-debugging-port` and exits at once, so
/// "could not reach the endpoint" alone sends the user after the wrong cause.
fn browser_policy_block() -> Option<String> {
    POLICY_BROWSERS.iter().find_map(|(_, name, key, folder)| {
        policy_source(key, folder).map(|source| {
            format!(
                "{name} blocks remote debugging by policy (RemoteDebuggingAllowed is off in \
                 {source}): it cannot expose a DevTools endpoint on this machine - use \
                 another browser, or ask the administrator to allow it."
            )
        })
    })
}

/// Why the browser `short` (a host facts name: `chrome`, `edge`, `chromium`)
/// cannot be driven, when a policy turns its remote debugging off.
pub(crate) fn policy_block_of(short: &str) -> Option<String> {
    let (_, name, key, folder) = POLICY_BROWSERS.iter().find(|(known, ..)| *known == short)?;
    policy_source(key, folder).map(|source| {
        format!(
            "{name} blocks remote debugging by policy (RemoteDebuggingAllowed is off in {source})"
        )
    })
}

/// A browser that exits at once on Linux, not run as root, is most often one
/// whose sandbox the machine cannot give (a container without user
/// namespaces).
fn sandbox_hint() -> Option<String> {
    cfg!(target_os = "linux").then(|| {
        "On Linux this is most often a browser sandbox the machine cannot give (a container \
         without user namespaces): allow unprivileged user namespaces, or run the runner as \
         root."
            .to_string()
    })
}

#[cfg(windows)]
fn policy_source(key: &str, _folder: &str) -> Option<String> {
    use windows_sys::Win32::System::Registry::{
        RegGetValueW, HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE, RRF_RT_REG_DWORD,
    };

    let wide = |text: &str| text.encode_utf16().chain([0]).collect::<Vec<u16>>();
    let (subkey, value) = (wide(key), wide("RemoteDebuggingAllowed"));
    for (hive, label) in [(HKEY_LOCAL_MACHINE, "HKLM"), (HKEY_CURRENT_USER, "HKCU")] {
        let mut data: u32 = 1;
        let mut size = std::mem::size_of::<u32>() as u32;
        // SAFETY: both names are NUL-terminated UTF-16 buffers that outlive the
        // call, and `data` / `size` describe the 4-byte buffer RRF_RT_REG_DWORD
        // writes; nothing else is written.
        let status = unsafe {
            RegGetValueW(
                hive,
                subkey.as_ptr(),
                value.as_ptr(),
                RRF_RT_REG_DWORD,
                std::ptr::null_mut(),
                (&mut data as *mut u32).cast(),
                &mut size,
            )
        };
        if status == 0 && data == 0 {
            return Some(format!(r"{label}\{key}"));
        }
    }
    None
}

#[cfg(all(unix, not(target_os = "macos")))]
fn policy_source(_key: &str, folder: &str) -> Option<String> {
    std::fs::read_dir(folder)
        .ok()?
        .flatten()
        .map(|entry| entry.path())
        .filter(|path| path.extension().is_some_and(|ext| ext == "json"))
        .find_map(|path| {
            let policy: Value = serde_json::from_str(&std::fs::read_to_string(&path).ok()?).ok()?;
            policy_disallows_debugging(&policy).then(|| path.display().to_string())
        })
}

#[cfg(target_os = "macos")]
fn policy_source(_key: &str, _folder: &str) -> Option<String> {
    // Managed preferences are binary property lists; not read here.
    None
}

/// Whether a managed policy document turns remote debugging off.
#[cfg(any(test, all(unix, not(target_os = "macos"))))]
fn policy_disallows_debugging(policy: &Value) -> bool {
    match policy.get("RemoteDebuggingAllowed") {
        Some(Value::Bool(allowed)) => !allowed,
        Some(Value::Number(number)) => number.as_u64() == Some(0),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tab(id: &str) -> Tab {
        Tab {
            id: id.to_string(),
            title: format!("title {id}"),
            url: format!("https://{id}.example"),
        }
    }

    #[test]
    fn the_tab_list_keeps_pages_in_the_browsers_order_and_drops_the_rest() {
        let list = json!([
            {"id": "B", "type": "page", "title": "Signed in", "url": "https://app.example/home"},
            {"id": "W", "type": "service_worker", "url": "https://app.example/sw.js"},
            {"id": "D", "type": "page", "url": "devtools://devtools/bundled/inspector.html"},
            {"id": "A", "type": "page", "title": "Login", "url": "https://app.example/login"},
            {"type": "page", "url": "https://no-id.example"},
        ]);
        let tabs = page_tabs(&list);
        assert_eq!(
            tabs.iter().map(|t| t.id.as_str()).collect::<Vec<_>>(),
            ["B", "A"]
        );
        assert_eq!(tabs[0].title, "Signed in");
        assert!(page_tabs(&json!({"not": "a list"})).is_empty());
    }

    #[test]
    fn the_driven_tab_is_kept_while_open_else_the_active_one_is_taken() {
        let tabs = [tab("new"), tab("old")];
        assert_eq!(choose_tab(&tabs, Some("old")).unwrap().id, "old");
        assert_eq!(choose_tab(&tabs, Some("closed")).unwrap().id, "new");
        assert_eq!(choose_tab(&tabs, None).unwrap().id, "new");
        assert!(choose_tab(&[], Some("old")).is_none());
    }

    #[test]
    fn list_tabs_marks_the_active_and_the_driven_tab() {
        let listed = tabs_json(&[tab("new"), tab("old")], Some("old"));
        assert_eq!(listed[0]["active"], true);
        assert_eq!(listed[0]["driven"], false);
        assert_eq!(listed[1]["active"], false);
        assert_eq!(listed[1]["driven"], true);
        assert_eq!(listed[1]["tab_id"], "old");
    }

    #[test]
    fn the_http_base_comes_from_an_http_or_a_websocket_url() {
        for (url, base) in [
            ("http://127.0.0.1:9222", "http://127.0.0.1:9222"),
            (
                "http://127.0.0.1:9222/json/version",
                "http://127.0.0.1:9222",
            ),
            (
                "ws://127.0.0.1:9222/devtools/browser/abc",
                "http://127.0.0.1:9222",
            ),
            (
                "wss://cdp.example/devtools/browser/abc",
                "https://cdp.example",
            ),
            ("http://[::1]:9222/", "http://[::1]:9222"),
        ] {
            assert_eq!(devtools_http_base(url).unwrap(), base, "{url}");
        }
        assert!(devtools_http_base("ftp://127.0.0.1:9222").is_err());
        assert!(devtools_http_base("not a url").is_err());
    }

    #[test]
    fn a_command_is_run_again_only_when_that_is_safe() {
        for action in [
            "navigate",
            "screenshot",
            "get_content",
            "select_tab",
            "click",
            "type",
        ] {
            assert!(
                retry_after_reconnect(action, Lost::BeforeSending),
                "{action}"
            );
        }
        for action in ["navigate", "screenshot", "get_content", "select_tab"] {
            assert!(
                retry_after_reconnect(action, Lost::WhileRunning),
                "{action}"
            );
        }
        for action in ["click", "type"] {
            assert!(
                !retry_after_reconnect(action, Lost::WhileRunning),
                "{action}"
            );
        }
    }

    #[test]
    fn an_error_that_is_not_about_the_connection_is_not_a_loss() {
        let err = anyhow::Error::from(CdpError::NotFound).context("attaching");
        assert_eq!(connection_loss(&err), None);
        assert_eq!(connection_loss(&anyhow!("finding '#login'")), None);
    }

    #[tokio::test]
    async fn a_command_after_the_handler_ended_never_reached_the_browser() {
        // The failure: the handler is gone, so the command
        // channel's receiver is too.
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let _socket = tokio_tungstenite::accept_async(stream).await.unwrap();
            std::future::pending::<()>().await;
        });
        let (browser, handler) = Browser::connect(format!("ws://{address}")).await.unwrap();
        drop(handler);
        let err = anyhow::Error::from(browser.pages().await.unwrap_err()).context("listing tabs");
        assert!(format!("{err:#}").contains("receiver is gone"), "{err:#}");
        assert_eq!(connection_loss(&err), Some(Lost::BeforeSending));
    }

    #[tokio::test]
    async fn the_browser_socket_is_asked_of_an_http_endpoint_and_a_ws_one_is_kept() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            let mut request = vec![0; 4096];
            let read = stream.read(&mut request).await.unwrap();
            let body = r#"{"webSocketDebuggerUrl":"ws://127.0.0.1:1/devtools/browser/x"}"#;
            let answer = format!(
                "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n\
                 content-length: {}\r\nconnection: close\r\n\r\n{body}",
                body.len()
            );
            stream.write_all(answer.as_bytes()).await.unwrap();
            String::from_utf8_lossy(&request[..read]).into_owned()
        });
        let socket = browser_socket(&format!("http://{address}/")).await.unwrap();
        assert_eq!(socket, "ws://127.0.0.1:1/devtools/browser/x");
        let request = server.await.unwrap();
        assert!(request.starts_with("GET /json/version "), "{request}");
        let given = "ws://127.0.0.1:9222/devtools/browser/y";
        assert_eq!(browser_socket(given).await.unwrap(), given);
    }

    fn completed(outcome: &CommandOutcome) -> &Value {
        assert_eq!(
            outcome.status,
            crate::protocol::OutcomeStatus::Completed,
            "{:?}",
            outcome.error
        );
        outcome
            .result
            .as_ref()
            .expect("a completed outcome has a result")
    }

    /// Against a real browser: set `XTM_RUNNER_E2E_CDP_URL` to the DevTools
    /// URL of a browser started with `--remote-debugging-port` and run with
    /// `--ignored`. A tab opened the way a user opens one, then a CDP handler
    /// that ended, must not break the next screenshot.
    #[tokio::test]
    #[ignore = "needs a browser with a DevTools endpoint (XTM_RUNNER_E2E_CDP_URL)"]
    async fn a_tab_opened_by_hand_and_a_lost_connection_do_not_break_a_screenshot() {
        let Ok(cdp_url) = std::env::var("XTM_RUNNER_E2E_CDP_URL") else {
            return;
        };
        let controller = BrowserController::new(BrowserTarget {
            profiles_dir: std::env::temp_dir().join("xtm-runner-attach-tests"),
            attach_url: Some(cdp_url.clone()),
        });
        let navigate =
            json!({"action": "navigate", "url": "data:text/html,<title>first</title>one"});
        completed(&controller.execute(&navigate).await);

        // A tab opened by hand (PUT /json/new is what the browser's own "new
        // tab" does over DevTools).
        let base = devtools_http_base(&cdp_url).unwrap();
        reqwest::Client::builder()
            .no_proxy()
            .build()
            .unwrap()
            .put(format!("{base}/json/new?about:blank"))
            .send()
            .await
            .unwrap()
            .error_for_status()
            .unwrap();

        let shot = controller.execute(&json!({"action": "screenshot"})).await;
        assert_eq!(completed(&shot)["title"], "first");
        assert!(shot
            .file
            .as_ref()
            .is_some_and(|file| !file.bytes.is_empty()));

        // The handler ends (what a message it could not parse used to do):
        // the next screenshot reconnects to the same tab.
        {
            let state = controller.inner.lock().await;
            let session = state.slots[0].session.as_ref().unwrap();
            session.handler.0.abort();
            while !session.handler.0.is_finished() {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        }
        let shot = controller.execute(&json!({"action": "screenshot"})).await;
        assert_eq!(completed(&shot)["title"], "first");

        let tabs = controller.execute(&json!({"action": "list_tabs"})).await;
        let listed = completed(&tabs)["tabs"].as_array().unwrap().clone();
        assert!(listed.len() >= 2, "{listed:?}");
        let other = listed.iter().find(|tab| tab["driven"] == false).unwrap();
        let select = json!({"action": "select_tab", "tab_id": other["tab_id"]});
        assert_eq!(
            completed(&controller.execute(&select).await)["tab_id"],
            other["tab_id"]
        );
        completed(&controller.execute(&json!({"action": "screenshot"})).await);
        let refused = controller
            .execute(&json!({"action": "select_tab", "tab_id": "no-such-tab"}))
            .await;
        assert!(refused
            .error
            .unwrap()
            .contains("no open tab has id 'no-such-tab'"));
    }

    /// Against a real browser (`XTM_RUNNER_E2E_CDP_URL`, `--ignored`): a button
    /// and a field inside a same-origin iframe are clicked and typed into, by
    /// walking the iframes and through an explicit `frame`, and `evaluate`
    /// answers the page's title.
    #[tokio::test]
    #[ignore = "needs a browser with a DevTools endpoint (XTM_RUNNER_E2E_CDP_URL)"]
    async fn a_button_inside_a_same_origin_iframe_is_clicked_and_evaluate_reads_the_title() {
        let Ok(cdp_url) = std::env::var("XTM_RUNNER_E2E_CDP_URL") else {
            return;
        };
        let controller = BrowserController::new(BrowserTarget {
            profiles_dir: std::env::temp_dir().join("xtm-runner-attach-tests"),
            attach_url: Some(cdp_url.clone()),
        });
        // `&quot;` keeps the handler's quotes inside the srcdoc attribute.
        let inner = "<button id=go onclick=&quot;parent.document.title='clicked'&quot;>Go</button>\
                     <input id=name>";
        let page = format!(
            "data:text/html,<title>outer</title><p>top</p>\
             <iframe id=blade srcdoc=\"{inner}\" style=\"margin-top:200px\"></iframe>"
        );
        completed(
            &controller
                .execute(&json!({"action": "navigate", "url": page}))
                .await,
        );
        let title = json!({"action": "evaluate", "expression": "document.title"});
        assert_eq!(
            completed(&controller.execute(&title).await)["result"],
            "outer"
        );

        // Not in the top document: found by walking the iframes.
        let click = controller
            .execute(&json!({"action": "click", "selector": "#go"}))
            .await;
        assert_eq!(completed(&click)["frame"], "iframe#blade");
        assert_eq!(
            completed(&controller.execute(&title).await)["result"],
            "clicked"
        );

        // No prior focus on the field: the focus is on the body.
        let blur = json!({"action": "evaluate", "expression": "document.activeElement.blur()"});
        completed(&controller.execute(&blur).await);
        let typed = json!({
            "action": "type", "selector": "#name", "text": "Contoso", "frame": "#blade",
        });
        let typed = controller.execute(&typed).await;
        assert_eq!(completed(&typed)["value_length"], 7);
        let value = json!({
            "action": "evaluate",
            "expression": "document.querySelector('#blade').contentDocument.querySelector('#name').value",
        });
        assert_eq!(
            completed(&controller.execute(&value).await)["result"],
            "Contoso"
        );

        let content = json!({"action": "get_content", "frame": "#blade"});
        let content = controller.execute(&content).await;
        let html = completed(&content)["content"].as_str().unwrap();
        assert!(html.contains("id=\"go\""), "{html}");

        let missing = json!({"action": "click", "selector": "#nowhere"});
        let error = controller.execute(&missing).await.error.unwrap();
        assert!(error.contains("no element matches '#nowhere'"), "{error}");
        assert!(error.contains("same-origin iframes"), "{error}");
    }

    #[test]
    fn the_frame_selector_is_optional_and_trimmed() {
        let blade = json!({"frame": "  #blade "});
        assert_eq!(frame_selector(&blade), Some("#blade"));
        assert_eq!(frame_selector(&json!({"frame": "  "})), None);
        assert_eq!(frame_selector(&json!({})), None);
    }

    #[test]
    fn each_action_is_bounded_under_the_commands_budget() {
        let budget = Duration::from_secs(150);
        let click = json!({"action": "click"});
        assert_eq!(action_bound("click", &click, budget), ACTION_BOUND);
        assert_eq!(action_bound("hover", &click, budget), ACTION_BOUND);
        assert_eq!(action_bound("list_tabs", &click, budget), ACTION_BOUND);
        assert_eq!(action_bound("navigate", &click, budget), NAVIGATE_BOUND);
        assert_eq!(action_bound("open_tab", &click, budget), NAVIGATE_BOUND);
        assert_eq!(action_bound("type", &click, budget), TYPE_BOUND);
        let evaluate = json!({"action": "evaluate", "timeout": 12});
        assert_eq!(
            action_bound("evaluate", &evaluate, budget),
            Duration::from_secs(12)
        );
        // Never past the command's own budget, never zero.
        let short = Duration::from_secs(10);
        assert_eq!(action_bound("navigate", &click, short), short);
        assert_eq!(
            action_bound("click", &click, Duration::ZERO),
            Duration::from_secs(1)
        );
    }

    #[test]
    fn a_stuck_command_says_the_session_was_reset_and_what_was_done() {
        let bound = Duration::from_secs(30);
        let freed = stuck_message(
            "click",
            bound,
            &Recovery::Freed(vec!["dismissed a dialog", "stopped the running script"]),
        );
        assert!(
            freed.starts_with(
                "session reset after stuck command: 'click' did not finish within 30 s"
            ),
            "{freed}"
        );
        assert!(
            freed.contains("(dismissed a dialog, stopped the running script)"),
            "{freed}"
        );
        let reset = stuck_message("evaluate", bound, &Recovery::Reset);
        assert!(reset.contains("the browser session was dropped"), "{reset}");
        let named = stuck_message("evaluate", bound, &Recovery::NamedTabStuck);
        assert!(named.contains("close_tab closes it"), "{named}");
        assert!(!named.contains("session was dropped"), "{named}");
        let quiet = stuck_message("hover", bound, &Recovery::Freed(Vec::new()));
        assert!(quiet.contains("the tab answers again"), "{quiet}");
    }

    /// Against a real browser (`XTM_RUNNER_E2E_CDP_URL`, `--ignored`): an
    /// evaluate awaiting a promise that never settles fails within its timeout
    /// and frees the tab, and the next `list_tabs` and screenshot answer within
    /// 10 s.
    #[tokio::test]
    #[ignore = "needs a browser with a DevTools endpoint (XTM_RUNNER_E2E_CDP_URL)"]
    async fn a_promise_that_never_settles_frees_the_tab_for_the_next_command() {
        let Ok(cdp_url) = std::env::var("XTM_RUNNER_E2E_CDP_URL") else {
            return;
        };
        let controller = BrowserController::new(BrowserTarget {
            profiles_dir: std::env::temp_dir().join("xtm-runner-attach-tests"),
            attach_url: Some(cdp_url),
        });
        let navigate = json!({"action": "navigate", "url": "data:text/html,<title>stuck</title>x"});
        completed(&controller.execute(&navigate).await);

        let started = std::time::Instant::now();
        let hung = json!({
            "action": "evaluate", "expression": "new Promise(() => {})", "timeout": 2,
        });
        let error = controller.execute(&hung).await.error.unwrap();
        assert!(
            error.contains("session reset after stuck command"),
            "{error}"
        );
        assert!(started.elapsed() < Duration::from_secs(15), "{error}");

        for next in [
            json!({"action": "list_tabs"}),
            json!({"action": "screenshot"}),
        ] {
            let started = std::time::Instant::now();
            completed(&controller.execute(&next).await);
            assert!(started.elapsed() < Duration::from_secs(10), "{next}");
        }
        let hover = json!({"action": "hover", "selector": "body"});
        assert_eq!(completed(&controller.execute(&hover).await)["ok"], true);
    }

    #[tokio::test(start_paused = true)]
    async fn a_type_stage_that_hangs_fails_naming_the_stage() {
        let hung = std::future::pending::<std::result::Result<(), anyhow::Error>>();
        let err = staged("inserting the text", hung).await.unwrap_err();
        let expected = "typing: inserting the text did not finish within 15 s";
        assert_eq!(err.to_string(), expected);
    }

    #[tokio::test]
    async fn a_type_stage_error_names_the_stage() {
        let failed = async { Err::<(), _>(anyhow!("no node")) };
        let err = staged("locating the field", failed).await.unwrap_err();
        let chain = format!("{err:#}");
        assert!(chain.starts_with("typing: locating the field"));
        let ok = async { Ok::<u8, anyhow::Error>(7) };
        assert_eq!(staged("reading the field back", ok).await.unwrap(), 7);
    }

    #[test]
    fn a_type_that_left_the_field_empty_fails_without_echoing_the_text() {
        assert!(check_typed("#password", 12, Some(12)).is_ok());
        // An empty text has nothing to land.
        assert!(check_typed("#password", 0, None).is_ok());
        assert!(check_typed("#password", 0, Some(0)).is_ok());
        // The focus stayed on the body (no text value) or the field is empty.
        for read_back in [None, Some(0)] {
            let err = check_typed("#password", 12, read_back)
                .unwrap_err()
                .to_string();
            assert!(err.starts_with("nothing typed into '#password'"), "{err}");
            assert!(err.contains("foreground"), "{err}");
        }
    }

    #[test]
    fn the_evaluate_timeout_defaults_to_30_s_and_stays_within_1_and_120() {
        let timeout = |payload: Value| evaluate_timeout(&payload).as_secs();
        assert_eq!(timeout(json!({})), 30);
        assert_eq!(timeout(json!({"timeout": 5})), 5);
        assert_eq!(timeout(json!({"timeout": 900})), 120);
        assert_eq!(timeout(json!({"timeout": 0})), 1);
    }

    #[test]
    fn an_evaluation_is_answered_as_text_and_cut_past_the_limit() {
        let as_text = |value: Value| evaluation_text(Some(&value), None).0;
        assert_eq!(as_text(json!("Entra")), "Entra");
        assert_eq!(as_text(json!({"a": 1})), r#"{"a":1}"#);
        let node = evaluation_text(None, Some("HTMLDivElement"));
        assert_eq!(node.0, "HTMLDivElement");
        assert_eq!(evaluation_text(None, None).0, "undefined");
        let long = "\u{e9}".repeat(EVALUATE_MAX_CHARS + 5);
        let (cut, truncated) = evaluation_text(Some(&json!(long)), None);
        assert!(truncated);
        assert_eq!(cut.chars().count(), EVALUATE_MAX_CHARS);
    }

    #[test]
    fn a_selector_is_put_in_the_script_as_a_javascript_literal() {
        let selector = json!("button[aria-label=\"Save\"]\n");
        let literals = [
            ("__SELECTOR__", selector),
            ("__FRAME__", Value::Null),
            ("__FOCUS__", json!(false)),
        ];
        let script = with_literals(FIND_IN_FRAMES_JS, &literals);
        let expected = r#"const selector = "button[aria-label=\"Save\"]\n";"#;
        assert!(script.contains(expected), "{script}");
        assert!(script.contains("const frameSelector = null;"));
        assert!(!script.contains("__"));
    }

    #[test]
    fn a_found_element_gives_its_point_and_frame_and_a_miss_its_reason() {
        let answer = json!({"found": true, "x": 10.5, "y": 20.0, "frame": "iframe#blade"});
        let hit = located(answer, "#go").unwrap();
        assert_eq!(hit.point, Point::new(10.5, 20.0));
        assert_eq!(hit.frame.as_deref(), Some("iframe#blade"));
        let miss = json!({"found": false, "reason": "cross-origin"});
        let miss = located(miss, "#go").unwrap_err();
        assert_eq!(miss.to_string(), "cross-origin");
        let empty = located(Value::Null, "#go").unwrap_err();
        assert_eq!(empty.to_string(), "no element matches '#go'");
    }

    #[test]
    fn evaluate_is_not_run_again_after_a_drop_while_it_ran() {
        // An expression may change the page: running it twice is not safe.
        assert!(!retry_after_reconnect("evaluate", Lost::WhileRunning));
        assert!(retry_after_reconnect("evaluate", Lost::BeforeSending));
    }

    #[test]
    fn a_managed_policy_that_turns_debugging_off_is_recognised() {
        assert!(policy_disallows_debugging(
            &json!({"RemoteDebuggingAllowed": false})
        ));
        assert!(policy_disallows_debugging(
            &json!({"RemoteDebuggingAllowed": 0})
        ));
        assert!(!policy_disallows_debugging(
            &json!({"RemoteDebuggingAllowed": true})
        ));
        assert!(!policy_disallows_debugging(
            &json!({"HomepageLocation": "x"})
        ));
    }

    /// The advice speaks to the person who chose to attach, or names the
    /// policy: it never hands the agent flags to start a browser with.
    #[test]
    fn an_unreachable_endpoint_points_at_the_setting_or_names_the_policy() {
        let message = format!(
            "{}",
            unreachable_error("http://127.0.0.1:9222", "connection refused")
        );
        assert!(message.starts_with(
            "could not reach the browser's DevTools endpoint at http://127.0.0.1:9222 (connection refused). "
        ));
        assert!(
            message.contains("Use a browser I started")
                || message.contains("blocks remote debugging by policy"),
            "{message}"
        );
        assert!(!message.contains("--remote-debugging"), "{message}");
        assert!(!message.contains("--user-data-dir"), "{message}");
        assert!(!message.contains('\n'));
    }

    #[tokio::test]
    async fn a_command_after_the_browser_closed_on_its_own_says_so_once() {
        let root = std::env::temp_dir().join("xtm-runner-ended-notice");
        let _ = std::fs::remove_dir_all(&root);
        let controller = BrowserController::new(BrowserTarget {
            profiles_dir: root.clone(),
            attach_url: None,
        });
        controller
            .inner
            .lock()
            .await
            .note_ended("a11ce", SAT_UNUSED);
        let screenshot = json!({"action": "screenshot", "profile": "a11ce"});
        let error = controller.execute(&screenshot).await.error.unwrap();
        assert!(error.contains("sat unused for 10 minutes"), "{error}");
        assert!(error.contains("sign-ins are kept"), "{error}");
        assert!(controller.inner.lock().await.ended.is_empty(), "said once");
        // Nothing was launched to answer it.
        assert!(!root.exists());
    }

    #[test]
    fn the_profile_is_the_platforms_hex_key_or_the_default() {
        assert_eq!(profile_of(&json!({})).unwrap(), "default");
        assert_eq!(profile_of(&json!({"profile": null})).unwrap(), "default");
        let key = "0123456789abcdef0123456789abcdef";
        assert_eq!(profile_of(&json!({ "profile": key })).unwrap(), key);
        // Never a path: the key names a folder under the profiles.
        for bad in [
            json!("../escape"),
            json!("A11CE"),
            json!(""),
            json!("a".repeat(65)),
            json!(42),
            json!("/abs"),
        ] {
            assert!(profile_of(&json!({ "profile": bad })).is_err(), "{bad}");
        }
    }

    #[test]
    fn only_the_latest_ended_profiles_are_remembered_one_dropped_at_a_time() {
        let mut state = State::default();
        for n in 0..ENDED_KEPT {
            state.note_ended(&format!("{n:x}"), SAT_UNUSED);
        }
        // Noted again: still one entry, now the newest.
        state.note_ended("0", WINDOW_CLOSED);
        assert_eq!(state.ended.len(), ENDED_KEPT);
        state.note_ended("ff", SAT_UNUSED);
        assert_eq!(state.ended.len(), ENDED_KEPT);
        // Only the oldest went ("1"); everyone else is still to be told.
        assert_eq!(state.take_ended("1"), None);
        assert_eq!(state.take_ended("2"), Some(SAT_UNUSED));
        assert_eq!(state.take_ended("0"), Some(WINDOW_CLOSED));
        assert_eq!(state.take_ended("0"), None, "told once");
        assert_eq!(state.take_ended("ff"), Some(SAT_UNUSED));
    }

    /// Each person gets a browser slot of their own, at most
    /// [`BROWSERS_KEPT`]: a new person takes the place of the one used least
    /// recently, never of the others.
    #[tokio::test]
    async fn each_person_gets_a_slot_and_the_least_recent_makes_room() {
        let controller = BrowserController::new(BrowserTarget {
            profiles_dir: std::env::temp_dir().join("xtm-runner-slots"),
            attach_url: None,
        });
        let mut state = controller.inner.lock().await;
        for profile in ["a", "b", "c"] {
            controller
                .launched_slot(&mut state, true, profile.into())
                .await
                .unwrap();
        }
        // The same person keeps their slot.
        let b = controller
            .launched_slot(&mut state, true, "b".into())
            .await
            .unwrap();
        assert_eq!(state.slots[b].profile, "b");
        assert_eq!(state.slots.len(), 3);
        // "a" was used least recently: a fourth person takes its place.
        state.slots[b].last_used = Instant::now();
        let c = state.slots.iter().position(|s| s.profile == "c").unwrap();
        state.slots[c].last_used = Instant::now();
        controller
            .launched_slot(&mut state, true, "d".into())
            .await
            .unwrap();
        let mut kept: Vec<_> = state.slots.iter().map(|s| s.profile.as_str()).collect();
        kept.sort_unstable();
        assert_eq!(kept, ["b", "c", "d"]);
        // A slot with no browser open makes room without a notice.
        assert!(state.ended.is_empty());
    }

    /// A slot whose browser already ended makes room before a running
    /// browser, even one used less recently.
    #[test]
    fn a_slot_with_no_browser_makes_room_first() {
        let start = Instant::now();
        let at = |secs| start + Duration::from_secs(secs);
        // A running (least recent), B ended, C running.
        let slots = [(true, at(0)), (false, at(1)), (true, at(2))];
        assert_eq!(slot_to_free(slots.into_iter()), Some(1));
        // Every browser running: the least recent.
        let slots = [(true, at(1)), (true, at(0)), (true, at(2))];
        assert_eq!(slot_to_free(slots.into_iter()), Some(1));
        // None running: the least recent.
        let slots = [(false, at(2)), (false, at(1))];
        assert_eq!(slot_to_free(slots.into_iter()), Some(1));
        assert_eq!(slot_to_free(std::iter::empty()), None);
    }

    /// The runner drives the browser it is set to, for every command: the
    /// person's when set to attach, else its own.
    #[test]
    fn the_commands_drive_the_browser_the_runner_is_set_to() {
        let drives = |attach_url: Option<&str>| {
            let controller = BrowserController::new(BrowserTarget {
                profiles_dir: std::env::temp_dir().join("xtm-runner-target-tests"),
                attach_url: attach_url.map(str::to_string),
            });
            match controller.target() {
                Target::Managed(_) => "own",
                Target::Attach(_) => "attach",
            }
        };
        assert_eq!(drives(Some("http://127.0.0.1:9222")), "attach");
        assert_eq!(drives(None), "own");
    }

    #[tokio::test]
    async fn a_command_for_a_browser_the_person_started_reports_no_closed_launch() {
        // The "browser was closed" notice and the idle watch belong to the
        // runner's own browser only.
        let controller = BrowserController::new(BrowserTarget {
            profiles_dir: std::env::temp_dir().join("xtm-runner-attach-notice"),
            attach_url: Some("http://127.0.0.1:1".into()),
        });
        controller
            .inner
            .lock()
            .await
            .note_ended("default", SAT_UNUSED);
        let error = controller
            .execute(&json!({"action": "screenshot"}))
            .await
            .error
            .unwrap();
        assert!(!error.contains("sat unused"), "{error}");
        assert!(
            !controller.inner.lock().await.watching_idle,
            "no idle watch for the person's browser"
        );
    }

    #[test]
    fn a_tab_is_named_by_a_trimmed_id_and_a_blank_one_names_none() {
        assert_eq!(requested_tab(&json!({"tab_id": " T1 "})), Some("T1"));
        assert_eq!(requested_tab(&json!({"tab_id": "  "})), None);
        assert_eq!(requested_tab(&json!({"tab_id": null})), None);
        assert_eq!(requested_tab(&json!({})), None);
    }

    #[test]
    fn a_closed_browser_starts_again_only_for_a_command_that_needs_none_of_its_pages() {
        let none = json!({});
        for action in ["navigate", "list_tabs", "open_tab"] {
            assert!(starts_again(action, &none), "{action}");
        }
        for action in ["evaluate", "screenshot", "select_tab", "close_tab"] {
            assert!(!starts_again(action, &none), "{action}");
        }
        // The tab it names went with the browser.
        assert!(!starts_again("navigate", &json!({"tab_id": "T1"})));
    }

    #[test]
    fn an_action_this_build_does_not_know_asks_for_an_update() {
        let error = unknown_action("pin_tab").to_string();
        assert!(
            error.contains("unknown browser action 'pin_tab'"),
            "{error}"
        );
        assert!(error.contains("update the runner"), "{error}");
        assert!(error.contains(AGENT_VERSION), "{error}");
    }

    /// Several tabs, in a browser the person started
    /// (`XTM_RUNNER_E2E_CDP_URL`, `--ignored`; runner-ci.yml runs it).
    #[tokio::test]
    #[ignore = "needs a browser with a DevTools endpoint (XTM_RUNNER_E2E_CDP_URL)"]
    async fn tabs_are_opened_named_and_closed_in_an_attached_browser() {
        let cdp_url = std::env::var("XTM_RUNNER_E2E_CDP_URL").expect("XTM_RUNNER_E2E_CDP_URL");
        let controller = BrowserController::new(BrowserTarget {
            profiles_dir: std::env::temp_dir().join("xtm-runner-attach-tests"),
            attach_url: Some(cdp_url),
        });
        tabs_scenario(&controller).await;
    }

    /// Several tabs, in the browser the runner launches (`--ignored`;
    /// runner-ci.yml runs it).
    #[tokio::test]
    #[ignore = "needs Chrome or Edge installed, and a display"]
    async fn tabs_are_opened_named_and_closed_in_a_launched_browser() {
        let root = std::env::temp_dir().join("xtm-runner-e2e-tabs");
        let _ = std::fs::remove_dir_all(&root);
        let controller = BrowserController::new(BrowserTarget {
            profiles_dir: root.clone(),
            attach_url: None,
        });
        tabs_scenario(&controller).await;
        drop(controller);
        managed_browser::end_all_now();
        let _ = std::fs::remove_dir_all(&root);
    }

    /// Evaluate `expression`, in the tab `tab` or the driven one.
    async fn read(controller: &BrowserController, tab: Option<&str>, expression: &str) -> String {
        let read = json!({"action": "evaluate", "expression": expression, "tab_id": tab});
        completed(&controller.execute(&read).await)["result"]
            .as_str()
            .unwrap()
            .to_string()
    }

    /// [`read`] until it answers `expected`: the browser reports a tab going
    /// to the back or the front a moment after.
    async fn becomes(
        controller: &BrowserController,
        tab: Option<&str>,
        expression: &str,
        expected: &str,
    ) {
        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            let answer = read(controller, tab, expression).await;
            if answer == expected {
                return;
            }
            assert!(
                Instant::now() < deadline,
                "{expression} in {tab:?}: {answer}, not {expected}"
            );
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }

    /// The open tabs' ids, and the driven one.
    async fn tabs_and_driven(controller: &BrowserController) -> (Vec<String>, String) {
        let listed = controller.execute(&json!({"action": "list_tabs"})).await;
        let tabs = completed(&listed)["tabs"].as_array().unwrap().clone();
        let id = |tab: &Value| tab["tab_id"].as_str().unwrap().to_string();
        let driven = tabs.iter().find(|tab| tab["driven"] == true).unwrap();
        (tabs.iter().map(id).collect(), id(driven))
    }

    /// The acceptance criteria of several tabs, against a real browser.
    async fn tabs_scenario(controller: &BrowserController) {
        const SHOWN: &str = "document.visibilityState";
        const EVENTS: &str = "window.events.join()";
        const COUNTED: &str = "[window.hovers, window.clicks].join()";
        // Page A counts its clicks and hovers, and records the browser telling
        // it that it went to the back or the front.
        const PAGE_A: &str = "data:text/html,<title>A</title>\
            <button id=go style='position:absolute;left:20px;top:20px' \
             onmouseover='window.hovers=1' onclick='window.clicks=(window.clicks||0)+1'>Go</button>\
            <input id=name style='position:absolute;left:20px;top:80px'>\
            <script>window.events=[];document.addEventListener('visibilitychange',\
            ()=>window.events.push(document.visibilityState))</script>";
        const PAGE_B: &str = "data:text/html,<title>B</title>second";
        let run = |payload: Value| async move { controller.execute(&payload).await };

        completed(&run(json!({"action": "navigate", "url": PAGE_A})).await);
        let (before, a) = tabs_and_driven(controller).await;
        let a = a.as_str();
        becomes(controller, None, SHOWN, "visible").await;
        read(controller, None, "window.kept = 'kept'").await;

        // A new tab becomes the driven one; both are listed.
        let opened = run(json!({"action": "open_tab", "url": PAGE_B})).await;
        let opened = completed(&opened).clone();
        assert_eq!(opened["driven"], true);
        let b = opened["tab_id"].as_str().unwrap();
        assert_ne!(a, b);
        let (open, driven) = tabs_and_driven(controller).await;
        assert_eq!(open.len(), before.len() + 1);
        assert!(open.iter().any(|id| id == a) && open.iter().any(|id| id == b));
        assert_eq!(driven, b);
        assert_eq!(read(controller, None, "document.title").await, "B");

        // A went to the back, and reading it by its id leaves it there.
        becomes(controller, Some(a), SHOWN, "hidden").await;
        let content = run(json!({"action": "get_content", "tab_id": a})).await;
        assert!(completed(&content)["content"]
            .as_str()
            .unwrap()
            .contains("<title>A</title>"));
        assert_eq!(read(controller, Some(a), SHOWN).await, "hidden");
        assert_eq!(read(controller, Some(a), EVENTS).await, "hidden");
        assert_eq!(read(controller, None, SHOWN).await, "visible");

        // A click and a hover reach the hidden tab and leave it hidden.
        for action in ["hover", "click"] {
            let started = Instant::now();
            let acted = run(json!({"action": action, "selector": "#go", "tab_id": a})).await;
            println!("{action} in a hidden tab: {:?}", started.elapsed());
            assert_eq!(completed(&acted)["tab_id"], a);
        }
        becomes(controller, Some(a), COUNTED, "1,1").await;
        assert_eq!(read(controller, Some(a), EVENTS).await, "hidden");
        assert_eq!(tabs_and_driven(controller).await.1, b, "B is still driven");

        // Back to A: it was told it went to the back and to the front, and it
        // was not reloaded.
        completed(&run(json!({"action": "select_tab", "tab_id": a})).await);
        becomes(controller, None, EVENTS, "hidden,visible").await;
        assert_eq!(read(controller, None, SHOWN).await, "visible");
        assert_eq!(read(controller, None, "window.kept").await, "kept");

        // A tab opened in the background leaves A driven and in front, and is
        // navigated there.
        let opened = run(json!({"action": "open_tab", "background": true})).await;
        let opened = completed(&opened).clone();
        assert_eq!(opened["driven"], false);
        assert_eq!(opened["driven_tab_id"], a);
        let c = opened["tab_id"].as_str().unwrap();
        completed(&run(json!({"action": "navigate", "url": PAGE_A, "tab_id": c})).await);
        assert_eq!(read(controller, Some(c), "document.title").await, "A");
        assert_eq!(read(controller, Some(c), SHOWN).await, "hidden");
        assert_eq!(read(controller, None, EVENTS).await, "hidden,visible");

        // A named tab whose script never settles is freed, the driven one
        // untouched.
        let stuck = run(json!({
            "action": "evaluate", "expression": "new Promise(() => {})", "timeout": 1, "tab_id": c,
        }))
        .await;
        assert!(stuck.error.unwrap().contains("did not finish"));
        assert_eq!(read(controller, None, "window.kept").await, "kept");

        // `type` and `screenshot` show the tab, say so, and A stays driven.
        let typed = run(json!({
            "action": "type", "selector": "#name", "text": "Contoso", "tab_id": c,
        }))
        .await;
        assert_eq!(completed(&typed)["value_length"], 7);
        assert_eq!(completed(&typed)["brought_to_front"], true);
        becomes(controller, Some(c), SHOWN, "visible").await;
        let shot = run(json!({"action": "screenshot", "tab_id": b})).await;
        assert_eq!(completed(&shot)["title"], "B");
        assert_eq!(completed(&shot)["brought_to_front"], true);
        assert_eq!(tabs_and_driven(controller).await.1, a);

        // Closing a tab leaves the others as they were.
        let closed = run(json!({"action": "close_tab", "tab_id": b})).await;
        assert_eq!(completed(&closed)["closed_tab_id"], b);
        assert_eq!(completed(&closed)["driven_tab_id"], a);
        assert_eq!(tabs_and_driven(controller).await.0.len(), before.len() + 1);
        assert_eq!(read(controller, None, "window.kept").await, "kept");

        // A closed tab and one that never existed: refused, and no other tab
        // is acted on. The browser first settles on the tab it now shows.
        tokio::time::sleep(Duration::from_millis(500)).await;
        let events = read(controller, None, EVENTS).await;
        for id in [b, "no-such-tab"] {
            for mut payload in [
                json!({"action": "navigate", "url": PAGE_B}),
                json!({"action": "click", "selector": "#go"}),
                json!({"action": "hover", "selector": "#go"}),
                json!({"action": "type", "selector": "#name", "text": "x"}),
                json!({"action": "get_content"}),
                json!({"action": "evaluate", "expression": "window.kept = 'lost'"}),
                json!({"action": "screenshot"}),
                json!({"action": "select_tab"}),
                json!({"action": "close_tab"}),
            ] {
                payload["tab_id"] = json!(id);
                let error = run(payload.clone()).await.error.expect("no such tab");
                assert!(
                    error.contains(&format!("no open tab has id '{id}'")),
                    "{payload}: {error}"
                );
            }
        }
        let (open, driven) = tabs_and_driven(controller).await;
        assert_eq!((open.len(), driven.as_str()), (before.len() + 1, a));
        assert_eq!(read(controller, None, EVENTS).await, events);
        assert_eq!(read(controller, None, "window.kept").await, "kept");
        assert_eq!(read(controller, None, COUNTED).await, "1,1");

        // Closing the driven tab drives another; closing the last one leaves a
        // blank tab.
        let closed = run(json!({"action": "close_tab", "tab_id": a})).await;
        let next = completed(&closed)["driven_tab_id"].clone();
        assert_ne!(next, a);
        let (open, driven) = tabs_and_driven(controller).await;
        assert_eq!(next, driven);
        for id in open {
            completed(&run(json!({"action": "close_tab", "tab_id": id})).await);
        }
        let (open, blank) = tabs_and_driven(controller).await;
        assert_eq!(open, [blank]);
        assert_eq!(read(controller, None, "location.href").await, "about:blank");

        // An address that does not load still answers with the tab's id.
        let unreachable = json!({"action": "open_tab", "url": "http://127.0.0.1:2/"});
        let error = run(unreachable).await.error.expect("nothing listens there");
        let (open, driven) = tabs_and_driven(controller).await;
        assert_eq!(open.len(), 2);
        assert!(
            error.contains(&format!("the new tab {driven} is open")),
            "{error}"
        );
    }
    #[test]
    fn the_tabs_of_a_launched_browser_are_its_page_targets() {
        let target = |id: &str, kind: &str, url: &str| {
            TargetInfo::builder()
                .target_id(TargetId::from(id.to_string()))
                .r#type(kind)
                .title(format!("title {id}"))
                .url(url)
                .attached(false)
                .can_access_opener(false)
                .build()
                .unwrap()
        };
        let tabs = target_tabs(&[
            target("A", "page", "https://app.example/"),
            target("W", "service_worker", "https://app.example/sw.js"),
            target("D", "page", "devtools://devtools/bundled/inspector.html"),
            target("B", "page", "about:blank"),
        ]);
        assert_eq!(
            tabs.iter().map(|t| t.id.as_str()).collect::<Vec<_>>(),
            ["A", "B"]
        );
        assert_eq!(tabs[0].title, "title A");
    }

    /// Against a real Chrome or Edge on this machine (`--ignored`): the runner
    /// launches its own browser over the pipe (no DevTools port), drives it,
    /// keeps each person's sign-ins on a profile of their own, and launches it
    /// again on the same profile once closed.
    #[tokio::test]
    #[ignore = "needs Chrome or Edge installed"]
    async fn the_runner_launches_its_own_browser_over_the_pipe_and_keeps_its_profile() {
        use chromiumoxide::cdp::browser_protocol::network::{
            GetCookiesParams, SetCookieParams, TimeSinceEpoch,
        };
        const SIGNED_IN: &str = "https://sign-in.example/";
        const ALICE: &str = "a11ce";
        const BOB: &str = "b0b";
        let root = std::env::temp_dir().join("xtm-runner-e2e-profiles");
        let _ = std::fs::remove_dir_all(&root);
        let controller = BrowserController::new(BrowserTarget {
            profiles_dir: root.clone(),
            attach_url: None,
        });
        let of = |profile: &str, mut payload: Value| {
            payload["profile"] = json!(profile);
            payload
        };
        let navigate = |profile: &str| {
            of(
                profile,
                json!({"action": "navigate", "url": "data:text/html,<title>own</title>own browser"}),
            )
        };
        let title = |profile: &str| {
            of(
                profile,
                json!({"action": "evaluate", "expression": "document.title"}),
            )
        };
        let session = |state: &State, profile: &str| -> Page {
            state
                .slots
                .iter()
                .find(|slot| slot.profile == profile)
                .and_then(|slot| slot.session.as_ref())
                .expect("a browser open for that profile")
                .page
                .clone()
        };
        let cookies = |page: Page| async move {
            let mut names: Vec<String> = page
                .execute(
                    GetCookiesParams::builder()
                        .urls(vec![SIGNED_IN.to_string()])
                        .build(),
                )
                .await
                .unwrap()
                .result
                .cookies
                .into_iter()
                .map(|cookie| cookie.name)
                .collect();
            names.sort_unstable();
            names
        };
        let sign_in = |page: Page, name: &'static str, kept: bool| async move {
            let mut cookie = SetCookieParams::builder()
                .name(name)
                .value("signed-in")
                .url(SIGNED_IN);
            if kept {
                let in_a_year = std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap()
                    .as_secs_f64()
                    + 365.0 * 86_400.0;
                cookie = cookie.expires(TimeSinceEpoch::new(in_a_year));
            }
            page.execute(cookie.build().unwrap()).await.unwrap();
        };
        let alice = || async { session(&*controller.inner.lock().await, ALICE) };

        completed(&controller.execute(&navigate(ALICE)).await);
        assert_eq!(
            completed(&controller.execute(&title(ALICE)).await)["result"],
            "own"
        );
        let listed = controller
            .execute(&of(ALICE, json!({"action": "list_tabs"})))
            .await;
        assert!(completed(&listed)["count"].as_u64().unwrap() >= 1);
        let alice_dir = root.join(ALICE);
        assert!(alice_dir.join("Local State").exists() || alice_dir.join("Default").exists());
        // A browser that opened a DevTools port writes it there; over the
        // pipe it opens none.
        assert!(!alice_dir.join("DevToolsActivePort").exists());

        // A tab the person opens comes first, and select_tab takes it.
        {
            let state = controller.inner.lock().await;
            let browser = &state.slots[0].session.as_ref().unwrap().browser;
            let opened = browser
                .new_page("data:text/html,<title>second</title>second")
                .await
                .unwrap();
            opened.bring_to_front().await.unwrap();
        }
        let selected = controller
            .execute(&of(ALICE, json!({"action": "select_tab"})))
            .await;
        assert_eq!(completed(&selected)["title"], "second");

        // Alice signs in: a cookie with an expiry, and a session cookie (no
        // expiry, as single sign-on often sets).
        sign_in(alice().await, "persistent", true).await;
        sign_in(alice().await, "session", false).await;
        assert_eq!(cookies(alice().await).await, ["persistent", "session"]);

        // Bob's agent gets a browser of his own, at the same time: Alice's
        // sessions are not there, and her browser stays open.
        completed(&controller.execute(&navigate(BOB)).await);
        let bob = session(&*controller.inner.lock().await, BOB);
        assert!(
            cookies(bob).await.is_empty(),
            "another person never drives what Alice signed in to"
        );
        let shot = controller
            .execute(&of(ALICE, json!({"action": "screenshot"})))
            .await;
        assert_eq!(completed(&shot)["title"], "second", "Alice's browser kept");

        // Alice closes its last tab (on macOS the browser outlives its last
        // window): the next command is told, and the profile stays.
        {
            let state = controller.inner.lock().await;
            let slot = state.slots.iter().find(|s| s.profile == ALICE).unwrap();
            let browser = &slot.session.as_ref().unwrap().browser;
            for tab in launched_tabs(browser).await.unwrap() {
                let _ = browser
                    .execute(
                        chromiumoxide::cdp::browser_protocol::target::CloseTargetParams::new(
                            TargetId::from(tab.id),
                        ),
                    )
                    .await;
            }
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
        let told = controller
            .execute(&of(ALICE, json!({"action": "screenshot"})))
            .await;
        assert!(
            told.error
                .as_deref()
                .is_some_and(|error| error.contains("window was closed")),
            "{:?}",
            told.error
        );
        assert!(alice_dir.exists(), "the profile is kept");
        // The next page opens the browser again, on the same profile: still
        // signed in, the session cookie included.
        completed(&controller.execute(&navigate(ALICE)).await);
        assert_eq!(
            completed(&controller.execute(&title(ALICE)).await)["result"],
            "own"
        );
        assert_eq!(
            cookies(alice().await).await,
            ["persistent", "session"],
            "the sign-in outlives the browser"
        );

        // A sign-in made just before the runner stops is kept: the browser
        // is asked to end before it is killed.
        sign_in(alice().await, "fresh", true).await;
        drop(controller);
        managed_browser::end_all_now();
        let controller = BrowserController::new(BrowserTarget {
            profiles_dir: root.clone(),
            attach_url: None,
        });
        completed(&controller.execute(&navigate(ALICE)).await);
        assert_eq!(
            cookies(session(&*controller.inner.lock().await, ALICE)).await,
            ["fresh", "persistent", "session"],
            "a sign-in just before the runner stopped is kept"
        );
        drop(controller);
        managed_browser::end_all_now();
        // The browser's own "continue where you left off" is set, as the
        // browser signs it: on Windows and Linux it keeps the session cookies
        // when the person closes the window.
        assert!(Profiles::new(root.clone()).restores_last_session(ALICE));
        let _ = std::fs::remove_dir_all(&root);
    }
}
