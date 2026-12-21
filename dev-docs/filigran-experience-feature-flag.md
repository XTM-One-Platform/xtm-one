# Filigran Experience — Feature Flag

Filigran Experience (the Enterprise Edition and XTM Hub hub, as in the OpenCTI
redesign) ships behind the `FILIGRAN_EXPERIENCE` feature flag. It is the first
chunk of the X1 work (#3594): every later chunk ships behind it. One thing the
flag is **not**:

- **It is not an authorization boundary.** It is UI only: no backend route
  reads it. The platform stops *advertising* the page, nothing more. The page
  itself is administrators' (`AdminRoute`).

## XTM One mode only

The page is XTM One's: it is never listed, and its URL never opens, in Copilot
(or dev) mode, whatever `ENABLED_FEATURES` says. This gate is **not part of the
flag**: it stays when the flag is removed. See [Mode split](mode-split.md) (the
Filigran Experience row of the inventory). `Sidebar.tsx` and `use-nav-group.ts`
hand `nav-model.ts` `filigranExperience: flag && xtmOne` (the nav model never
reads the mode itself), and the route sits behind `XtmOneRoute`.

## Where it lives

Its own page, `/filigran-experience`, in the **Administration** group of the
sidebar, next to Observability, Objects, Audit logs and Settings. It is not a
Settings tab.

## Enabling it

Off by default. Enable per deployment:

```
ENABLED_FEATURES=FILIGRAN_EXPERIENCE
```

`*` enables it too. The flag is read once at startup, so a change needs a
restart, and the resolved id list reaches the frontend through
`GET /auth/config`, which lists `FILIGRAN_EXPERIENCE` only when it is on.
**Local development needs it in your `.env`** to see the page.

## What the flag hides

| Surface | With the flag off |
| ------- | ----------------- |
| `Administration > Filigran Experience` sidebar entry | Not listed |
| ⌘K palette destination | Not listed (the palette reads the same nav model) |
| `/filigran-experience` | Redirects to `/` once `/auth/config` has answered |
| `/redirect/connect-xtm-hub` (the Hub's Connect link, #3605) | Redirects to `/` once `/auth/config` has answered, no dialog |

In Copilot or dev mode the entry and the route are gone whatever the flag says.

With the flag on, administrators get the entry, which opens a page with two
sections, **Enterprise Edition** (#3595) and **XTM Hub** (#3596, #3599).

The Enterprise Edition section holds `EnterpriseEditionCard`, a design-system
`Hero` in the design of the OpenCTI and OpenAEV Filigran Experience page. It
shows the real license state from data XTM One already serves (`edition`,
`agentic_source` and `xtm_license` of `GET /platform/config`, `has_db_license`
and `has_env_license` of `GET /settings/platform`): the edition, a status tag
(Community Edition, Activated, Expiring soon, Grace period, Not active), and
for a license its source, organization, scope (global or this instance), start date,
expiration and type, each value a badge (the dates in the language of the app, with the
time, green while the license is in force,
amber when it needs renewing, red once it is not active), and the platforms connected
to XTM One (`Connected platforms`: OpenCTI, OpenAEV and OpenCRQ registrations by name,
XTM Hub never among them, green when the heartbeat is recent, amber when it is stale;
the row is absent while none is registered, and it reads
`GET /platform/registrations`). An expiring license,
a license in its grace period and a stored license that is not active each carry
their next step. With no license it explains what Enterprise Edition unlocks and
offers `Install License` and the free trial (`EnterpriseCtaButtons`). An
administrator installs, updates and removes the license from the card, through
the flow of `Settings > Platform` (`pages/settings/license-flow.tsx`, one
`PUT /settings/platform { enterprise_license }`); an invalid license shows the
backend's message inline and never reports success. A license set by the
`ENTERPRISE_LICENSE` environment variable is shown as such, with no action.
Community Edition is shown only when the backend's `edition` says so, never from
the absence of an uploaded license: a platform with no license of its own that
is connected to an Enterprise Edition platform is Enterprise Edition on the
included allowance (`lib/enterprise-edition.ts` derives the state, from those
answers alone). What XTM One does not serve (the reason a stored
license was refused) is not shown. Copilot mode has no editions: the page is
XTM One's and the card renders nothing without an edition.

The XTM Hub section holds `XtmHubExperienceCard`,
the platform's XTM Hub connection as OpenCTI's Filigran Experience card draws
it. It is **not** the card of `Settings > Platform`: that one,
`XtmHubRegistrationCard`, stays as it was (Registered / Unregister / Check now,
token-paste fallback, Forget locally, a Hub URL field), so with the flag on the
two cards show the same registration, designed differently, until the flag is
removed. The legacy card runs the legacy Hub popup flow
(`useXtmHubLegacyFlow`, used by that card alone); the new card's Connect and
Disconnect run the Hub tab handshake (`useXtmHubConnect`, `useXtmHubDisconnect`,
below). The card is **XTM One only**, like the page,
and the flag also decides where the links to it lead.

`XtmHubExperienceCard`, what it shows and does:

- **States**: Connected (connection date, last successful check, who connected, workspace),
  Connectivity lost (last successful check, last known workspace) and Not connected (the
  pitch, the status, the four feature tiles; a platform id change is Not
  connected with its explanation). `connected_by_name` is empty for the
  deployer's automatic registration and reads "Not applicable". The workspace
  row (the Hub organization) keeps its place with an empty value until the Hub
  has named it, never a placeholder, and is not drawn when Not connected.
- **Check on load**: the card asks the Hub once per visit (`POST
  /xtm-hub/registration/check`, no Check now button), registered or not (the
  backend forgets its cached reachability with it), waits for the answer, and
  keeps the last known data with an error toast when the check fails. It is a
  query (`useXtmHubCheckOnLoad`), not a mutation fired from an effect: under
  `React.StrictMode` a remounted mutation observer never receives its result.
  The check is also what can send the connectivity-loss email (below the card:
  `services/xtm_hub_connectivity_email.py`, the same rule as the hourly
  heartbeat, once thanks to the armed flag), in the background so the page never
  waits for SMTP. The card's row is the last SUCCESSFUL check, `last_check_at`.
- **Actions**: Disconnect while Connected; Connect to XTM Hub when Connectivity
  lost or Not connected; the Open XTM Hub link always. A valid trial licence
  gets neither Connect nor Disconnect (the platform is the XTM Hub trial's own;
  a trial that lost its registration can only open the Hub, and Connect after
  the Hub forgot a custom Hub targets the default one: set a custom Hub on
  `Settings > Platform`). The platform-token paste is on `Settings > Platform`
  only. **Connect** (Not connected and Connectivity lost) runs
  `startXtmHubHandshake` through `useXtmHubConnect`: the Hub's register page
  opens in the named tab `xtm-hub-registration` (a tab, no popup features) from
  the click, the card shows "Waiting for the XTM Hub window..." with a Cancel
  button, and the answer is read only from that tab. A `register` answer sends
  the token to `POST /xtm-hub/registration` with the target Hub (the stored one,
  else the default one, through the registration rule: https, or http on this
  machine; an address it refuses locks Connect and Disconnect, and the way out
  is `Forget locally` on `Settings > Platform`, offered for any registered
  platform that is not on a trial licence) and the card
  turns Connected with no reload. A blocked tab, a tab seen closed or silent
  (which can also be an SSO page severing the opener), a Hub that did not answer
  within ten minutes and an answer that is not a register one are each told in a
  toast, and no token is sent for the last; a cancel on the Hub, the Cancel
  button and leaving the page are silent, and the last two also close the Hub
  tab (a confirmation left open there would register a platform that never gets
  its token); a restart leaves it open and reuses it. One handshake runs at a time, and the
  buttons are locked while one waits or the token is being registered.
  **Disconnect** (Connected) asks for a confirmation (a controlled
  `ConfirmDialog`), and its confirm click itself calls `useXtmHubDisconnect`,
  which runs `startXtmHubHandshake` with the `unregister` action through the
  same `useXtmHubTab` plumbing as Connect: the Hub's unregister page opens in
  the named tab (never after an `await`, or the browser blocks it), the card
  shows the same waiting notice with Cancel and moves the focus to that Cancel
  (the Disconnect button it came from is gone). There is no local-only
  disconnect and no popup on this card: the local data goes only once the Hub
  confirmed, with `DELETE /xtm-hub/registration` (admin, idempotent) after the
  Hub's `unregister` message, read only from that tab, from the Hub's origin,
  with this handshake's `state`. The Hub posts `unregister` even for a
  platform it did not know, and the DELETE of nothing is a `200`
  `unregistered`, so XTM One cleans its own data either way. The mutation sets
  the registration cache and refreshes the status, so the card turns Not
  connected with no reload; its success and error toasts are the mutation's own
  (they still show when the page was left mid-request). Every other end leaves
  the connection untouched and Disconnect clickable for a retry: a cancel on the
  Hub or a tab seen closed tell "cancelled, still connected" in a neutral toast
  (as OpenCTI's Filigran Experience does), a blocked tab, a timeout, a
  `register` answer instead of an unregistration and a failing DELETE are
  error toasts, and the card's own Cancel or leaving the page is silent.
  Disconnect is locked while the DELETE is pending. A platform in Connectivity
  lost has no Disconnect: the way out is `Forget locally` on `Settings >
  Platform`. The `unregister` message is trusted from the browser, as Connect's
  `register` is: the Hub API has no proof of it.
- **Unreachable Hub**: Connect and Disconnect stay visible but are disabled,
  with the reason shown, while the backend (`hub_reachable` of `GET
  /xtm-hub/registration/status`) or the browser (`useXtmHubBrowserReachable`,
  a `HEAD` to `<hub origin>/health`) cannot reach the Hub, and while either
  answer is still pending (disabled, no reason yet). An answer that cannot tell
  (Copilot mode, a probe the page's policy blocked) never locks.
- **Content-Security-Policy**: the browser probe is a `connect-src` request, so
  with `CONTENT_SECURITY_POLICY_MODE=enforce` the SPA document names the Hub
  origin, `XTM_HUB_DEFAULT_URL` and nothing read from the database
  (`services/xtm_hub_connect_origins.py`), through `add_response_sources` from
  the SPA catch-all in `main.py`. Only this document, only with this flag on
  and in XTM One mode; `csp.py` is unchanged. Remove that flag condition when
  the flag goes. The platform is registered with that Hub (the Hub URL typed on
  the Settings > Platform card is going away); until it does, a registration
  made with another address is probed from the browser under an enforced
  policy, blocked, and reads as unknown (no lock).

| Reference to the card | Flag on | Flag off |
| --------------------- | ------- | -------- |
| `Settings > Platform` card (`XtmHubRegistrationCard`) | Shown (XTM One), next to the page's other card | Shown (XTM One) |
| Product switcher, XTM Hub row (administrator, platform not registered) | `/filigran-experience#xtm-hub` | `/settings/platform#xtm-hub` |
| ⌘K `XTM Hub` entry (administrator) | `filigranExperience.xtmHub` (`FiligranExperience.commands.ts`) | `settings.xtmHub` (`Settings.commands.ts`) |
| Home `Connect XTM Hub` pill, administrator | `/filigran-experience#xtm-hub` | `/settings/platform#xtm-hub` |
| Home `Connect XTM Hub` pill, anyone else | `/integrations/new?provider=xtm_hub` (a personal integration, not the registration) | same |
| User docs | `Administration > Filigran Experience` | `Settings > Parameters` |

In Copilot or dev mode no reference exists: `xtmHubRegistrationPath()` answers
`null`, the card, the switcher row and the ⌘K entries are absent.

## Connect from the Hub (deep link)

The Hub's Connect product modal sends an administrator into XTM One with
`/redirect/connect-xtm-hub` (#3605). It is **inbound only**: nothing in XTM One
links to it (the switcher, the nav, the ⌘K palette and the home pill keep their
targets; `Sidebar.test.tsx` and `product-switcher.test.ts` pin that). The
Hub's `from` parameter is never read: the dialog always shows the configured Hub
(the stored `hub_url`, else `default_hub_url`).

| Visitor | Result |
| ------- | ------ |
| Flag off, or Copilot mode | The route does not exist: the user goes to `/`, no dialog, whatever the role (`FeatureFlagGate`, `XtmOneRoute`, as `/filigran-experience`) |
| Signed out | The sign-in comes back to the link, then the row of the signed-in visitor applies |
| Administrator | Lands on `/filigran-experience?connect=xtm-hub#xtm-hub`; the XTM Hub card opens the **Authorize connection** dialog |
| Administrator, trial platform | Lands on `/filigran-experience#xtm-hub` with no parameter and no dialog (a trial platform gets no Connect) |
| Anyone else | The home page under a **Contact your administrator** dialog; closing it replaces the URL with `/` |
| Anyone else, trial platform | The home page, no dialog (nobody can connect a trial platform) |

How it is built:

- **The route** (`App.tsx`) is an exact path in the layout group, wrapped in
  `FeatureFlagGate` and `XtmOneRoute` and **not** `AdminRoute` (a non-administrator
  needs a page they can reach). `pages/ConnectXtmHubRedirect.tsx` decides with
  `xtmHubDeepLinkTarget({ isAdmin, trial })` (`lib/xtm-hub.ts`, pure) once the
  profile has loaded. The `<Navigate>` lives in that component, not in `App.tsx`:
  `nav-reachability.test.ts` allows a `<Navigate to=` in `App.tsx` for `/` and
  `/login` only. The role is `isAdmin`, as `AdminRoute` and the registration
  endpoints read it.
- **The return path after the sign-in** reuses `ProtectedRoute`'s `rememberReturnPath()`
  (`lib/session-return.ts`, the key `SESSION_RETURN_PATH_KEY` the sign-in page
  consumes, password and SSO). `remembersReturnPath(pathname)` (`lib/session.ts`)
  names the exact paths that keep themselves, today `XTM_HUB_CONNECT_PATH` alone:
  never a `/redirect/` prefix, so a later route under it does not inherit it.
  `/decide/:token` does the same through `ProtectedRoute returnHere`.
- **The landing** is `useXtmHubConnectLanding` (`pages/settings/`): the Filigran
  Experience page reads `?connect=xtm-hub` once and gives `XtmHubExperienceCard`
  `{ requested, consume }`, so the card stays router-free. Once the registration
  is loaded and the check has settled (answered or failed), the card calls
  `consume()` (the parameter is removed with `navigate(..., { replace: true })`,
  the `#xtm-hub` hash kept, so a refresh does not reopen the dialog) and, when
  Connect is offered (not Connected, not a trial platform), opens a
  `ConfirmDialog`. Any other value of `connect` asks for nothing and is left in
  the URL.
- **Confirm** calls `useXtmHubConnect().connect()` synchronously from the click,
  so the browser lets the Hub tab open (a user gesture), and the register
  handshake above runs. It is locked, with the reachability reason shown in the
  dialog, while the backend or the browser cannot reach the Hub, and for a stored
  address the registration rule refuses (the dialog then says so and points to
  `Forget locally` on `Settings > Platform`). The dialog opens in those cases too: a
  silent miss would hide why Connect does not work. With no profile (a failed `/me`)
  the role is unknown: `ConnectXtmHubRedirect` goes home with no dialog.

Tests: `pages/ConnectXtmHubRedirect.test.tsx` (every row above, the route's
guards read from `App.tsx`), `pages/ConnectXtmHubRedirect.return-path.test.tsx`
(`ProtectedRoute` and the real sign-in page, SSO callback), `FiligranExperience.test.tsx`
(the parameter, once, the hash, pending and failed checks), `XtmHubExperienceCard.test.tsx`
(the dialog and its Confirm), `lib/xtm-hub.test.ts` and `lib/session.test.ts`.

## What stays live

Everything else. Settings, `Settings > Platform` included, are unchanged
whatever the flag says. Its **Enterprise License** card (`LicenseManagementCard`
in `ParametersSection.tsx`) stays there with the flag on or off, in XTM One and
in Copilot mode, with its own copy: the Filigran Experience card is a second
place for the same license, not a move, and Copilot mode keeps the Settings card
alone. The two share the install, update and remove flow, so a license changed in
one place shows in the other. A registered
or trial platform's registration, the heartbeat and the home pill's healthy and
unhealthy states do not read the flag.

## Reading the flag in the UI

- **Nav entry.** `NavFlags.filigranExperience` (`nav-model.ts`), set from
  `useFeatureFlag` in `Sidebar.tsx` and `use-nav-group.ts`, hides the leaf
  through its `visible` predicate. The sidebar, the hub pages and the ⌘K
  palette all read that one model, and the entry is `adminOnly` through the
  section. It reads the plain flag, so it appears when `/auth/config` answers.
- **Enterprise Edition card (#3595).** `EnterpriseEditionCard` reads the
  edition, the license and the stored-license facts through the platform hooks
  and never the flag or the mode (the route is the gate: `FeatureFlagGate`,
  `XtmOneRoute`, `AdminRoute`; with no edition it renders nothing).
  `lib/enterprise-edition.ts` is the one place that turns those answers into the
  state, and `pages/settings/license-flow.tsx` (`useLicenseFlow`) the one place
  that installs, updates and removes the license, for this card and the one on
  `Settings > Platform`.
- **XTM Hub card and its links (#3596).** `xtmHubRegistrationPath({ xtmOne,
  filigranExperience })` in `lib/xtm-hub.ts` is the one place that says where
  the card is (`null` in Copilot mode); `xtmHubConnectPath()` builds the home
  pill's target on top of it. The page's own card reads the registration
  through `xtmHubConnection()` / `xtmHubActions()` (same module), pure
  functions that never read the flag.
  Call sites pass the flag and the mode and never branch on the flag themselves;
  the page's card and the pill (`xtmHubPillConnect()`) read
  `useFeatureFlagResolved`, so the Connect pill waits for `/auth/config`
  instead of showing with the wrong target while the flag reads off (the
  switcher row and the ⌘K entries read the plain flag, like the nav row;
  `ParametersSection.tsx` does not read the flag: its card is shown in XTM One
  mode). The `#xtm-hub` hash lands on the card on both pages
  (`useScrollToHash`, through `landOnCard`). The call sites are `Sidebar.tsx`
  (switcher), `CtemCommandCenter.tsx` (pill) and `ParametersSection.tsx` (the
  card, XTM One mode). The
  ⌘K entries are static manifests, gated by the `filigranExperience` (flag and
  XTM One mode) and `xtmHubRegistration` (XTM One mode) context keys of
  `CommandsProvider`, so they cannot call the helper (a manifest never names
  `xtmOne`: `mode-split-guard.test.ts`); `lib/commands/xtm-hub-commands.test.ts`
  pins them to it.
- **Route.** `/filigran-experience` in `App.tsx` is an **exact** path wrapped
  in `FeatureFlagGate` (`useFeatureFlagResolved`) and `AdminRoute`: the gate
  waits for `/auth/config` before redirecting, so a hard refresh on an instance
  where the flag is on is not bounced to the dashboard, and it shows an error
  state rather than a redirect when the config cannot be fetched. A deeper path
  such as `/filigran-experience/a` falls to the not-found route, never to the
  page. See [Flow Builder — Feature Flag](flow-builder-feature-flag.md#reading-the-flag-in-the-ui)
  for the three states.

## Removing the flag

Feature flags here are temporary. **Owner: platform-core. Remove once
Filigran Experience is announced.** Drop `FILIGRAN_EXPERIENCE` from
`KNOWN_FEATURE_FLAGS` / `FeatureFlag` (`backend/app/core/feature_flags.py`) and
from `KNOWN_FEATURE_FLAGS` in `frontend/src/lib/utils.ts`; remove the
`FeatureFlagGate` around the route in `App.tsx` (keep its `XtmOneRoute`: the
page stays XTM One only); in `Sidebar.tsx` and `use-nav-group.ts` set
`NavFlags.filigranExperience` from the mode alone (`isXtm` / `xtmOne`, as
`intents`) and drop the flag read, and reword the Filigran Experience row of
[Mode split](mode-split.md); drop the `FILIGRAN_EXPERIENCE` condition of
`xtm_hub_connect_origins()` (`services/xtm_hub_connect_origins.py`, keep its
mode condition); delete the
`ENABLED_FEATURES` paragraph in `docs/docs/deployment/configuration.md`, the
`.env.sample` line and this page. The Enterprise Edition card is on the page only; the Settings > Platform
license card is not touched by the flag, and removing it from there is a separate
decision. The XTM Hub card is on both pages (#3596, a different card on each, #3599). Dropping
it from `Settings > Platform` once the flag is gone is a separate decision; if
taken, make `ParametersSection.tsx` never render it, drop the `filigranExperience`
argument of `xtmHubRegistrationPath()` and `xtmHubConnectPath()` (keep their
mode gate and the trial rule), the `filigranExperience` context key of the ⌘K
manifests (delete the `settings.xtmHub` entry and make
`filigranExperience.xtmHub` follow the `xtmHubRegistration` key) and the
flag-off cases of the tests that pin them.

`backend/tests/test_filigran_experience_feature_flag.py` pins the registry and
the docs; `frontend/src/pages/FiligranExperience.test.tsx` and
`frontend/src/components/layout/nav-model.test.ts` pin the route and the nav;
`frontend/src/lib/enterprise-edition.test.ts`,
`pages/settings/EnterpriseEditionCard.test.tsx` and
`pages/settings/license-flow.test.tsx` pin the Enterprise Edition card and the
license flow, `pages/settings/ParametersLicenseCard.test.tsx` and the license
cases of `ParametersSection.xtm-hub.test.tsx` the Settings card that stays;
`frontend/src/lib/xtm-hub.test.ts`, `Sidebar.test.tsx`, `product-switcher.test.ts`,
`pages/settings/XtmHubExperienceCard.test.tsx`,
`pages/settings/XtmHubExperienceCard.strict-mode.test.tsx` (the check, Connect
and Disconnect under `React.StrictMode`, with the real query client),
`pages/settings/useXtmHubConnect.test.tsx` and
`pages/settings/useXtmHubDisconnect.test.tsx` (the handshake of each action),
`backend/tests/test_xtm_hub_registration_postgres.py` (`DELETE /registration`,
also with nothing stored),
`backend/tests/test_xtm_hub_connect_origins.py` (the origin and the flag gate),
`lib/commands/xtm-hub-commands.test.ts` and
`pages/settings/ParametersSection.xtm-hub.test.tsx` pin the card and its links.
