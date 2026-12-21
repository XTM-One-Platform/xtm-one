// SPDX-License-Identifier: Apache-2.0

/**
 * The XTM Hub as the home dashboard shows it, next to OpenCTI, OpenAEV and
 * OpenCRQ, and the registration of XTM One with it (the card is on Settings >
 * Platform, and also on Filigran Experience while its flag is on; the links to
 * it follow the flag: `xtmHubRegistrationPath`).
 * Those three products register themselves inbound; XTM One registers itself
 * on the Hub, from a Hub page opened in a tab that posts the platform token
 * back. The pill reads that registration first, then the `xtm_hub`
 * integrations the user can see. `startXtmHubHandshake` runs that tab
 * round trip (open, validate the Hub's message, detect cancel, close,
 * time out) without React or the DOM, so it is tested with a fake window and
 * fake timers. Kept free of the `@/` alias and of Vite globals so
 * `yarn test:unit` (Node, no DOM) can import it.
 *
 * The default XTM Hub is the backend's `XTM_HUB_DEFAULT_URL`, served as
 * `default_hub_url` by `GET /xtm-hub/registration/status`: every function
 * here that falls back to it takes it as an argument, `undefined` until that
 * answer arrives.
 */

import { randomId } from "./random-id.ts";

/** The integration provider key of the XTM Hub. */
export const XTM_HUB_PROVIDER = "xtm_hub";

/** The anchor of the registration card, on Settings > Platform and on the Filigran Experience page. */
export const XTM_HUB_ANCHOR = "xtm-hub";

/** The Administration > Filigran Experience page (#3594). */
const FILIGRAN_EXPERIENCE_PATH = "/filigran-experience";

/**
 * Where an administrator registers this platform with the XTM Hub: the
 * Filigran Experience page while its flag is on (#3596), Settings > Platform
 * otherwise (the card is on both while the flag is on). `null` in Copilot mode, where the card does not exist, whatever
 * the flag says: nothing there points to either page. The one place that
 * knows, so a link to the card never branches on the flag itself.
 */
export function xtmHubRegistrationPath({
  xtmOne,
  filigranExperience,
}: {
  xtmOne: boolean;
  filigranExperience: boolean;
}): string | null {
  if (!xtmOne) return null;
  return `${filigranExperience ? FILIGRAN_EXPERIENCE_PATH : "/settings/platform"}#${XTM_HUB_ANCHOR}`;
}

// ---------------------------------------------------------------------------
// Connect from the Hub (deep link, #3605)
// ---------------------------------------------------------------------------

/** The page the Hub's Connect product modal opens: inbound only, nothing in XTM One links to it. */
export const XTM_HUB_CONNECT_PATH = "/redirect/connect-xtm-hub";

/** The query parameter that asks the Filigran Experience page to open the Authorize dialog, read once and removed. */
export const XTM_HUB_CONNECT_PARAM = "connect";

/** The value of `XTM_HUB_CONNECT_PARAM` that asks for the Authorize dialog. */
export const XTM_HUB_CONNECT_VALUE = "xtm-hub";

/**
 * The XTM Hub section of the Filigran Experience page: with `connect`, opened
 * with the Authorize dialog requested. Built from constants only: the Hub's own
 * `from` parameter is never carried, the dialog always shows the configured Hub.
 */
export function xtmHubLandingPath({ connect }: { connect: boolean }): string {
  const query = connect ? `?${XTM_HUB_CONNECT_PARAM}=${XTM_HUB_CONNECT_VALUE}` : "";
  return `${FILIGRAN_EXPERIENCE_PATH}${query}#${XTM_HUB_ANCHOR}`;
}

/** What the deep link does for a visitor already signed in. */
export type XtmHubDeepLinkTarget =
  | { action: "land"; path: string }
  | { action: "home" }
  | { action: "contact-admin" };

/**
 * Where `/redirect/connect-xtm-hub` leads. An administrator lands on the XTM
 * Hub section of the Filigran Experience page, with the Authorize dialog
 * requested unless the platform is a trial (it is neither connected nor
 * disconnected from here: the section is shown, with no Connect). Anyone else is
 * told to ask an administrator, except on a trial platform, where nobody can
 * connect and that message would mislead: they go home.
 */
export function xtmHubDeepLinkTarget({ isAdmin, trial }: { isAdmin: boolean; trial: boolean }): XtmHubDeepLinkTarget {
  if (isAdmin) return { action: "land", path: xtmHubLandingPath({ connect: !trial }) };
  return trial ? { action: "home" } : { action: "contact-admin" };
}

/** Whether a licence is a valid XTM Platform trial: the platform is the XTM Hub trial's own. */
export function isTrialLicense(license: { valid?: boolean; license_type?: string | null } | null | undefined): boolean {
  return license?.valid === true && license.license_type === "trial";
}

/**
 * Where the home dashboard's `Connect XTM Hub` pill leads, or `null` when the
 * pill is not offered. An administrator registers the platform (the
 * registration card); anyone else creates an XTM Hub integration of their own
 * (`/integrations/new`, no registration). With the Filigran Experience flag on
 * (#3596) the administrator's target is the XTM Hub section of that page, with
 * the flag off it is Settings > Platform, as before.
 * In Copilot mode an administrator falls back to the personal integration (the
 * registration card does not exist there); that path is unreachable in
 * practice, the command center being XTM One's.
 */
export function xtmHubConnectPath({
  isAdmin,
  xtmOne,
  filigranExperience,
}: {
  isAdmin: boolean;
  xtmOne: boolean;
  filigranExperience: boolean;
}): string | null {
  const personal = `/integrations/new?provider=${XTM_HUB_PROVIDER}`;
  if (!isAdmin) return personal;
  return xtmHubRegistrationPath({ xtmOne, filigranExperience }) ?? personal;
}

/**
 * The home dashboard's XTM Hub pill, beyond its registered state (`xtmHubPill`):
 * whether it is drawn and where its `Connect XTM Hub` click leads. A pill that
 * is present (registered, or an XTM Hub integration) is always drawn; a Connect
 * pill is drawn when `xtmHubConnectPath` has a target. `flagKnown` is false
 * while `/auth/config` has not answered: the flag then reads off, and a Connect
 * click would lead to the wrong place, so none is offered until it is known.
 */
export function xtmHubPillConnect({
  present,
  flagKnown,
  ...connect
}: {
  present: boolean;
  flagKnown: boolean;
  isAdmin: boolean;
  xtmOne: boolean;
  filigranExperience: boolean;
}): { shown: boolean; connectPath: string | null } {
  const connectPath = flagKnown ? xtmHubConnectPath(connect) : null;
  return { shown: present || connectPath !== null, connectPath };
}

/** The fields of an integration the pill reads. */
interface XtmHubIntegrationLike {
  provider: string;
  status: string;
  extra_config: Record<string, unknown> | null;
}

type XtmHubPill =
  | { present: false }
  | { present: true; healthy: boolean; url: string | undefined };

/** This platform's registration with the XTM Hub, as `GET /xtm-hub/registration/status` serves it. */
type XtmHubRegistrationStatus =
  | "unregistered"
  | "registered"
  | "lost_connectivity"
  | "needs_reregistration";

export interface XtmHubRegistrationLike {
  status: XtmHubRegistrationStatus;
  hub_url: string | null;
  /** The backend's `XTM_HUB_DEFAULT_URL`. */
  default_hub_url: string;
}

/**
 * The XTM Hub pill. The platform's registration decides first, like the
 * suite products' registrations do: registered is healthy, a lost or stale
 * registration is shown unhealthy. Unregistered, the `xtm_hub` integrations
 * the user can see decide: absent when none is an XTM Hub, otherwise the
 * first connected one (else the first one), healthy only when connected. A
 * URL that is not an absolute http(s) URL never becomes the link: the pill
 * falls back to the default hub (the registration's `default_hub_url`)
 * rather than to a value someone typed.
 */
export function xtmHubPill(
  integrations: readonly XtmHubIntegrationLike[] | null | undefined,
  registration?: XtmHubRegistrationLike | null,
): XtmHubPill {
  const defaultUrl = registration?.default_hub_url;
  if (registration && registration.status !== "unregistered") {
    return {
      present: true,
      healthy: registration.status === "registered",
      url: xtmHubUrl({ base_url: registration.hub_url }, defaultUrl),
    };
  }
  const hubs = (integrations ?? []).filter((i) => i.provider === XTM_HUB_PROVIDER);
  if (hubs.length === 0) return { present: false };
  const hub = hubs.find((i) => i.status === "connected") ?? hubs[0];
  return { present: true, healthy: hub.status === "connected", url: xtmHubUrl(hub.extra_config, defaultUrl) };
}

/** *raw* as an absolute http(s) URL without credentials and trailing slash, else `null`. */
function httpUrl(raw: unknown): string | null {
  if (typeof raw !== "string" || !raw.trim()) return null;
  try {
    const parsed = new URL(raw.trim());
    if ((parsed.protocol === "http:" || parsed.protocol === "https:") && !parsed.username && !parsed.password) {
      return parsed.href.replace(/\/+$/, "");
    }
  } catch {
    /* not an absolute URL */
  }
  return null;
}

/** The hub an integration's `extra_config` names, else *defaultUrl* (the default hub). */
export function xtmHubUrl(
  extraConfig: Record<string, unknown> | null | undefined,
  defaultUrl: string | undefined,
): string | undefined {
  return httpUrl(extraConfig?.base_url) ?? defaultUrl;
}

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);

/**
 * The Hub a registration may be made with, or `null` when the input is
 * refused. Unlike `xtmHubUrl` (a display link), never falls back: a typo must
 * be reported, not silently registered against the default Hub (the caller
 * passes the default Hub for an empty input). Same rule as the backend's
 * `registration_hub_url`: an absolute https URL without credentials, query or
 * fragment, http only for a Hub on this machine.
 */
export function xtmHubRegistrationUrl(raw: string): string | null {
  const value = raw.trim();
  if (!value) return null;
  let parsed: URL;
  try {
    parsed = new URL(value);
  } catch {
    return null;
  }
  if (parsed.username || parsed.password || parsed.search || parsed.hash) return null;
  const secure = parsed.protocol === "https:";
  const local = parsed.protocol === "http:" && LOOPBACK_HOSTS.has(parsed.hostname);
  if (!secure && !local) return null;
  return parsed.href.replace(/\/+$/, "");
}

// ---------------------------------------------------------------------------
// Connection state, actions and reachability (the Filigran Experience card)
// ---------------------------------------------------------------------------

/** What the Filigran Experience card tells about the registration. */
export type XtmHubConnectionState = "connected" | "connectivity_lost" | "not_connected";

/** The fields of `GET /xtm-hub/registration` that decide the card's state. */
interface XtmHubConnectionLike {
  status: XtmHubRegistrationStatus;
  not_connected_reason?: "platform_id_changed" | "connectivity_lost" | null;
  hub_organization_name?: string | null;
}

/**
 * The card's state: Connected while the Hub confirms the registration,
 * Connectivity lost while it stopped confirming it, Not connected otherwise
 * (never registered, forgotten, deleted after the Hub answered `not_found`, or
 * the platform id changed: then `platformIdChanged`, which the card explains).
 * The organization row is a Connected and Connectivity lost row only (the last
 * known name while lost); its value is `null`, never a placeholder, until the
 * Hub has answered.
 */
export function xtmHubConnection(registration: XtmHubConnectionLike | null | undefined): {
  state: XtmHubConnectionState;
  platformIdChanged: boolean;
  showOrganization: boolean;
  organizationName: string | null;
} {
  const status = registration?.status ?? "unregistered";
  const state: XtmHubConnectionState =
    status === "registered" ? "connected" : status === "lost_connectivity" ? "connectivity_lost" : "not_connected";
  const name = registration?.hub_organization_name?.trim();
  return {
    state,
    platformIdChanged: status === "needs_reregistration" || registration?.not_connected_reason === "platform_id_changed",
    showOrganization: state !== "not_connected",
    organizationName: state !== "not_connected" && name ? name : null,
  };
}

/**
 * Whether one side can reach the Hub, as far as it is known: `pending` until
 * it answered, `unknown` when it cannot tell (the backend in Copilot mode, a
 * browser probe the page policy blocked) - which never locks an action.
 */
export type XtmHubReachability = "pending" | "reachable" | "unreachable" | "unknown";

/** A reachability answer (`true`, `false`, `null` for "cannot tell"), `pending` while it is being asked. */
export function xtmHubReachability(answer: boolean | null | undefined, pending: boolean): XtmHubReachability {
  if (pending || answer === undefined) return "pending";
  if (answer === null) return "unknown";
  return answer ? "reachable" : "unreachable";
}

/** The Connect and Disconnect actions of the card: shown or not, and locked or not. */
interface XtmHubAction {
  /** Locked: while a reachability answer is pending (no reason), or for each side that cannot reach the Hub. */
  disabled: boolean;
  /** Who cannot reach the Hub, when it is known: the reason the card shows. */
  reasons: ("backend" | "browser")[];
}

/**
 * The actions the card offers. A trial platform is the XTM Hub trial's own: it
 * is neither connected nor disconnected from here, so no Connect or Disconnect
 * (the link to the Hub stays, it is navigation). Otherwise Disconnect while
 * Connected, Connect to XTM Hub when Connectivity lost or Not connected; both
 * stay visible but locked while a side cannot reach the Hub (with the reasons)
 * or has not answered yet (without one: no flash of "unreachable").
 */
export function xtmHubActions({
  state,
  trial,
  backend,
  browser,
}: {
  state: XtmHubConnectionState;
  trial: boolean;
  backend: XtmHubReachability;
  browser: XtmHubReachability;
}): { connect: XtmHubAction | null; disconnect: XtmHubAction | null; open: true } {
  const reasons: XtmHubAction["reasons"] = [];
  if (backend === "unreachable") reasons.push("backend");
  if (browser === "unreachable") reasons.push("browser");
  const action: XtmHubAction = {
    disabled: reasons.length > 0 || backend === "pending" || browser === "pending",
    reasons,
  };
  if (trial) return { connect: null, disconnect: null, open: true };
  return {
    connect: state === "connected" ? null : action,
    disconnect: state === "connected" ? action : null,
    open: true,
  };
}

/** The origin of a Hub address, `null` for one that is not a web address: safe to call on what the backend stored. */
export function xtmHubDisplayOrigin(hubUrl: string | null | undefined): string | null {
  const url = httpUrl(hubUrl);
  return url ? new URL(url).origin : null;
}

/** The address a browser probes to tell the Hub is reachable: its origin plus `/health`, `null` for an address that is not a web one. */
export function xtmHubProbeUrl(hubUrl: string | null | undefined): string | null {
  const origin = xtmHubDisplayOrigin(hubUrl);
  return origin ? `${origin}/health` : null;
}

// ---------------------------------------------------------------------------
// Registration tab
// ---------------------------------------------------------------------------

/** What the Hub's register page is opened with. */
interface XtmHubRegistrationParams {
  hubUrl: string;
  platformId: string;
  platformUrl: string;
  platformTitle: string;
  platformContract: "EE" | "CE";
  platformVersion: string;
  state: string;
}

/**
 * The Hub page that registers (or unregisters) this platform. The
 * `/redirect/...` route sends a signed-out user through the Hub's login and
 * back with every parameter. `state` is echoed back in the Hub's message.
 */
export function xtmHubRegistrationPageUrl(
  action: "register" | "unregister",
  params: XtmHubRegistrationParams,
): string {
  const query = new URLSearchParams(
    action === "register"
      ? {
          platform_id: params.platformId,
          platform_url: params.platformUrl,
          platform_title: params.platformTitle,
          platform_contract: params.platformContract,
          platform_version: params.platformVersion,
          state: params.state,
        }
      : { platform_id: params.platformId, state: params.state },
  );
  return `${registrationHub(params.hubUrl)}/redirect/${action}-xtmone?${query.toString()}`;
}

/** The origin a Hub's messages must come from. */
export function xtmHubOrigin(hubUrl: string): string {
  return new URL(registrationHub(hubUrl)).origin;
}

/** A Hub the caller validated (`xtmHubRegistrationUrl`); anything else is a bug, never a page to open. */
function registrationHub(hubUrl: string): string {
  const url = httpUrl(hubUrl);
  if (!url) throw new Error("Not an XTM Hub URL");
  return url;
}

/** The fields of a `message` event the handshake reads. */
interface XtmHubMessageEvent {
  data: unknown;
  origin: string;
  source: unknown;
}

type XtmHubRegistrationMessage =
  | { action: "register"; token: string }
  | { action: "unregister" }
  | { action: "cancel" };

const PLATFORM_TOKEN_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Whether `value` reads as an XTM Hub platform token (a UUID). */
export function isXtmHubPlatformToken(value: string): boolean {
  return PLATFORM_TOKEN_RE.test(value.trim());
}

/**
 * A message from the Hub's registration tab, or `null` for anything else.
 *
 * Only the tab this page opened (`source`), only from the Hub's exact
 * origin, only with the `state` this page generated (a stale document in the
 * reused tab cannot answer for a new request; a Hub that echoes no state
 * leaves the paste fallback), only the three actions the Hub sends, and a
 * register only with a platform token.
 */
export function readXtmHubRegistrationMessage(
  event: XtmHubMessageEvent,
  expected: { hubOrigin: string; popup: unknown; state: string },
): XtmHubRegistrationMessage | null {
  if (!expected.popup || event.source !== expected.popup) return null;
  if (event.origin !== expected.hubOrigin) return null;
  const data = event.data;
  if (!data || typeof data !== "object") return null;
  const { action, token, state } = data as Record<string, unknown>;
  if (typeof state !== "string" || !expected.state || state !== expected.state) return null;
  if (action === "register") {
    return typeof token === "string" && isXtmHubPlatformToken(token)
      ? { action, token: token.trim() }
      : null;
  }
  if (action === "unregister" || action === "cancel") return { action };
  return null;
}

// ---------------------------------------------------------------------------
// Registration handshake
// ---------------------------------------------------------------------------

/** The name that makes a second click reuse the Hub tab instead of opening another. */
const HANDSHAKE_TAB_NAME = "xtm-hub-registration";
/** How often the opened tab is checked for the user having closed it. */
const HANDSHAKE_POLL_MS = 500;
/** Long enough for a sign-in and an SSO round trip on the Hub, short enough not to wait for ever. */
const HANDSHAKE_TIMEOUT_MS = 10 * 60 * 1000;

/** The Hub tab, as far as the handshake touches it. */
interface XtmHubTab {
  readonly closed: boolean;
  close(): void;
}

/** The part of `window` the handshake uses: tests pass a fake. */
interface XtmHubHandshakeWindow {
  open(url: string, name: string): XtmHubTab | null;
  addEventListener(type: "message", listener: (event: XtmHubMessageEvent) => void): void;
  removeEventListener(type: "message", listener: (event: XtmHubMessageEvent) => void): void;
}

/** The timer functions the handshake uses; the global ones by default. */
interface XtmHubTimers {
  setInterval(handler: () => void, ms: number): unknown;
  clearInterval(id: unknown): void;
  setTimeout(handler: () => void, ms: number): unknown;
  clearTimeout(id: unknown): void;
}

const GLOBAL_TIMERS: XtmHubTimers = {
  setInterval: (handler, ms) => globalThis.setInterval(handler, ms),
  clearInterval: (id) => globalThis.clearInterval(id as ReturnType<typeof setInterval>),
  setTimeout: (handler, ms) => globalThis.setTimeout(handler, ms),
  clearTimeout: (id) => globalThis.clearTimeout(id as ReturnType<typeof setTimeout>),
};

/**
 * How a handshake ended. `register` carries the platform token; `cancel` is
 * the Hub's own cancel; `closed` is the tab being seen closed on two polls in
 * a row; `blocked` is the browser refusing to open it (a `null` or an
 * already closed window); `aborted` is the caller's `abort()`.
 *
 * `closed` is read from `Tab.closed`, which a page in the tab can falsify: one
 * that sets `Cross-Origin-Opener-Policy: same-origin` (some SSO identity
 * providers do) severs the link, so the opener sees `closed === true` while
 * the tab is still open, and a token posted afterwards never arrives. Treat
 * `closed` as "no answer coming", never as proof the user closed the tab,
 * and keep the paste fallback available.
 */
type XtmHubHandshakeOutcome =
  | { outcome: "register"; token: string }
  | { outcome: "unregister" }
  | { outcome: "cancel" }
  | { outcome: "closed" }
  | { outcome: "timeout" }
  | { outcome: "blocked" }
  | { outcome: "aborted" };

interface XtmHubHandshakeOptions {
  action: "register" | "unregister";
  /** What the Hub page is opened with: everything but the `state`, generated here. */
  params: Omit<XtmHubRegistrationParams, "state">;
  window: XtmHubHandshakeWindow;
  /** The `state` source; a random UUID by default. */
  newState?: () => string;
  timers?: XtmHubTimers;
  timeoutMs?: number;
  pollMs?: number;
}

/**
 * Opens the Hub's register (or unregister) page in a named tab and waits for
 * its answer. Call it synchronously from the click that starts the flow, or
 * the browser blocks the tab. The tab is opened WITHOUT `noopener`: the Hub
 * page posts its answer to this window, and only a message from that very
 * tab, from the Hub's origin, with this handshake's own random `state`
 * counts (`readXtmHubRegistrationMessage`); its extra fields are never
 * returned (the organization shown comes from the server, not the browser).
 *
 * `outcome` settles ONCE: the first of the Hub's `register` / `unregister` /
 * `cancel` message, the user closing the tab, the timeout, `abort()` and a
 * blocked open. Whichever comes first closes the tab (unless already closed,
 * or `aborted` without `closeTab`, which leaves it for the restart) and removes
 * the listener and the timers, so a later message or tick does nothing. A tab seen closed settles on the next poll, not at once, so an
 * answer the Hub posted just before closing itself still wins. The message
 * is not matched to `action`: a `register` answer to an unregister is the
 * caller's to refuse.
 *
 * One handshake at a time: every handshake opens the same named tab, so an
 * older one's timeout would close a newer one's tab. The caller `abort()`s a
 * running handshake before it starts another: `abort()` leaves the tab open,
 * so the next open finds it by name and navigates it, rather than racing a
 * window that is closing. A caller that gives up for good (the user cancels,
 * the page is left) passes `abort({ closeTab: true })`: with its listener gone,
 * a confirmation left open on the Hub page would register a platform that
 * never gets its token. It throws,
 * synchronously and before opening anything, on a Hub URL that
 * `xtmHubRegistrationUrl` refuses (https, or http on this machine only): the
 * caller catches it in the click handler.
 */
export function startXtmHubHandshake(options: XtmHubHandshakeOptions): {
  outcome: Promise<XtmHubHandshakeOutcome>;
  abort: (options?: { closeTab?: boolean }) => void;
} {
  const { action, window: win, timers = GLOBAL_TIMERS } = options;
  // The registration rule, stricter than the `registrationHub` guard that
  // `xtmHubOrigin` and `xtmHubRegistrationPageUrl` apply again below, on purpose,
  // for a caller that skipped validation.
  const hubUrl = xtmHubRegistrationUrl(options.params.hubUrl);
  if (!hubUrl) throw new Error("Not an XTM Hub URL");
  const state = (options.newState ?? randomId)();
  const hubOrigin = xtmHubOrigin(hubUrl);
  const url = xtmHubRegistrationPageUrl(action, { ...options.params, hubUrl, state });
  const tab = win.open(url, HANDSHAKE_TAB_NAME);

  // A blocker can also hand back a window that is already closed: that is a block too.
  if (!tab || tab.closed) return { outcome: Promise.resolve({ outcome: "blocked" }), abort: () => {} };

  let settled = false;
  let closedSeen = false;
  let resolveOutcome: (outcome: XtmHubHandshakeOutcome) => void = () => {};
  const outcome = new Promise<XtmHubHandshakeOutcome>((resolve) => {
    resolveOutcome = resolve;
  });

  // `poll`, `timeout` (declared below) and `onMessage` (hoisted) are safe to use
  // here: nothing can call `settle` before all three exist (the listener is the
  // last thing added, and `abort` is only returned after).
  const settle = (
    result: XtmHubHandshakeOutcome,
    // Not closed on `closed` (already) nor, by default, on `aborted`: a restart reuses the named tab.
    closeTab = result.outcome !== "closed" && result.outcome !== "aborted",
  ) => {
    if (settled) return;
    settled = true;
    win.removeEventListener("message", onMessage);
    timers.clearInterval(poll);
    timers.clearTimeout(timeout);
    if (closeTab) tab.close();
    resolveOutcome(result);
  };

  function onMessage(event: XtmHubMessageEvent) {
    const message = readXtmHubRegistrationMessage(event, { hubOrigin, popup: tab, state });
    if (!message) return;
    settle(message.action === "register" ? { outcome: "register", token: message.token } : { outcome: message.action });
  }

  const poll = timers.setInterval(() => {
    if (!tab.closed) return;
    if (closedSeen) settle({ outcome: "closed" });
    closedSeen = true;
  }, options.pollMs ?? HANDSHAKE_POLL_MS);
  const timeout = timers.setTimeout(() => settle({ outcome: "timeout" }), options.timeoutMs ?? HANDSHAKE_TIMEOUT_MS);
  win.addEventListener("message", onMessage);

  return { outcome, abort: (abortOptions) => settle({ outcome: "aborted" }, abortOptions?.closeTab === true) };
}
