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

In Copilot or dev mode the entry and the route are gone whatever the flag says.

With the flag on, administrators get the entry, which opens a page with two
sections, **Enterprise Edition** and **XTM Hub**. Both are empty for now: no
data is read yet.

## What stays live

Everything else. Settings, `Settings > Platform` included, and the Enterprise
Edition and XTM Hub handling they already carry, are unchanged whatever the
flag says.

## Reading the flag in the UI

- **Nav entry.** `NavFlags.filigranExperience` (`nav-model.ts`), set from
  `useFeatureFlag` in `Sidebar.tsx` and `use-nav-group.ts`, hides the leaf
  through its `visible` predicate. The sidebar, the hub pages and the ⌘K
  palette all read that one model, and the entry is `adminOnly` through the
  section. It reads the plain flag, so it appears when `/auth/config` answers.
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
[Mode split](mode-split.md); delete the
`ENABLED_FEATURES` paragraph in `docs/docs/deployment/configuration.md`, the
`.env.sample` line and this page.

`backend/tests/test_filigran_experience_feature_flag.py` pins the registry and
the docs; `frontend/src/pages/FiligranExperience.test.tsx` and
`frontend/src/components/layout/nav-model.test.ts` pin the route and the nav.
