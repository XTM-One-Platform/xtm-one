# Integrations: adding a provider, catalog, lifecycle and Test Connection

The step-by-step recipe for a new provider, the provider catalog and its categories, lifecycle hooks and the two Test Connection contracts; the rules live in `backend/app/integrations/AGENTS.md`.

## Provider Catalog

The backend exposes `GET /api/v1/integrations/catalog` which lists available provider types and the fields each one needs. This powers the frontend integration creation form. The catalog is defined in `backend/app/api/v1/integration_catalog.py`.

## How to Add a New Integration

### Step 1: Create the provider file

The contract is a module-level `build_tools(token, executor, **kwargs)` that registers the tool callables on the executor and returns their `ToolDefinition`s; `token` is the decrypted credential and `kwargs` carries what the funnel hands every builder (`refresh_fn`, and per provider `persist_file_fn`, `integration_id`...). A `BaseIntegration` subclass (`integrations/base.py`) is optional. Every call goes through `safe_request`, which answers `(response, None)` or `(None, error)`, the error already worded for the model (shape of `providers/greynoise.py`):

```python
# backend/app/integrations/providers/acme.py
"""Acme integration - asset lookups. Auth: API key in the ``X-Api-Key`` header."""

from __future__ import annotations

from typing import Any

from app.core.egress import egress_client
from app.integrations.http import TRANSIENT_RETRY_STATUSES, safe_request
from app.tools.base import CallableToolExecutor, ToolDefinition

_PROVIDER = "Acme"
_SOURCE = "integration:acme"
ACME_API = "https://api.acme.example/v1"


def build_acme_headers(api_key: str) -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    return {"X-Api-Key": api_key, "Accept": "application/json"}


def build_tools(
    token: str, executor: CallableToolExecutor, **_kwargs: Any
) -> list[ToolDefinition]:
    api_key = (token or "").strip()
    if not api_key:
        return []
    headers = build_acme_headers(api_key)

    async def get_acme_asset(asset_id: str) -> str:
        """Read one asset."""
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{ACME_API}/assets/{asset_id}",
                _PROVIDER,
                f"get asset {asset_id}",
                headers=headers,
                retry_statuses=TRANSIENT_RETRY_STATUSES,  # a read: idempotent
            )
        if err:
            return err
        data = resp.json() or {}
        return f"Asset {data.get('name', asset_id)}: {data.get('status', 'unknown')}"

    executor.register("get_acme_asset", get_acme_asset)
    return [
        ToolDefinition(
            name="get_acme_asset",
            description="Read one Acme asset by id: name and status.",
            input_schema={
                "type": "object",
                "properties": {"asset_id": {"type": "string"}},
                "required": ["asset_id"],
            },
            source=_SOURCE,
        ),
    ]
```

Register the builder in `PROVIDER_TOOLS` (`services/integration_tools.py`). The catalog introspects every builder with a dummy credential (`build_dummy_token()` in `integration_catalog.py`, pinned by `tests/test_dummy_token_shapes.py`): a builder that parses a compound token (`base_url||api_key`, assembled by its branch of `_get_token`) is listed there with the shape it validates.

### Step 2: Add to provider catalog

In `backend/app/api/v1/integration_catalog.py`, add to `PROVIDER_CATALOG`:

```python
PROVIDER_CATALOG = {
    ...,
    "acme": {
        "name": "Acme",
        "description": "Acme asset inventory - asset lookups",
        "logo": "/logos/acme.svg",
        "category": "integration",
        "integration_category": "exposure_management",
        "integration_types": ["asset_management"],
        "auth_type": "api_key",
        "supported_auth_types": ["api_key"],
        "fields": ["api_key"],
        "setup_guide": {"title": "Acme API Key Setup", "steps": [...], "permissions": [...]},
    },
}
```

No env vars: users paste the credential in the UI. An OAuth provider sets `auth_type: "oauth"`, `fields: ["client_id", "client_secret"]` and its `authorize_url` / `token_url` / `scopes` (the `jira` entry).

A provider with several `supported_auth_types` set up apart gives each mode its own guide in `auth_setup_guides` (`{"oauth": guide, "api_key": guide}`, the `planhat` entry): the setup guide button shows the mode chosen in the form or stored on the integration (`setupGuideFor()`, `frontend/src/lib/catalog-variants.ts`), and `setup_guide` (covering every mode) where no mode is chosen yet or a mode has none. Placeholders are filled as in `setup_guide`.

The credential fields of each mode of such a provider are served by the catalog endpoint as `fields_by_auth_type` (`credential_fields_by_auth_type()`, `backend/app/api/v1/integration_catalog.py`): `oauth`, `client_credentials` and `oauth_password` ask for the client ID and secret (nothing for a client the platform registers itself, `oauth_registration`), `api_key` and `bot_token` for the key, `none` and `platform_managed` for nothing. The creation form shows the fields of the mode chosen (`credentialFieldsFor()`); `fields` stays those of the default mode.

**Every catalog entry MUST set `integration_category` to one of the marketplace
taxonomy values** (they drive the faceted sidebar and category sections on
`/integrations/new` — an unknown value gets its own facet under a trailing
"Other" sidebar group, labeled with the title-cased category id and no icon):

| Domain | Valid `integration_category` values |
|--------|-------------------------------------|
| Cybersecurity | `threat_intelligence`, `siem_analytics`, `detection_response`, `exposure_management`, `adversarial_validation`, `identity_access`, `grc` |
| AI & Research | `ai_models`, `search_news` |
| Business & Productivity | `communication`, `social_media`, `business_operations`, `hr` |
| Engineering & Operations | `development`, `automation`, `observability` |

Adding a brand-new category requires updating `INTEGRATION_CATEGORY_LABELS`,
`INTEGRATION_CATEGORY_ICONS`, and `INTEGRATION_CATEGORY_GROUPS` in
`frontend/src/lib/constants.ts` in the same PR.

An integration built on an open-source project (its engine, rule format or rule set, as Nova is on NOVA) credits it with `setup_guide.open_source`: `name` (the project's own, not the integration's), `url`, optional `author` and `license`, copied from the project's repository and licence file. `SetupGuideOpenSource` accepts only an absolute `https://` URL with an ASCII host and no userinfo (`safe_link_url()` in `api/v1/schemas/integration.py`), and the setup guide dialog appends "Built on {project}, an open-source project by {author}." to its subtitle. Imported bundles cannot set the credit, and their console `url` is kept only when `safe_link_url()` accepts it as http(s).

### Lifecycle hooks (`lifecycle.py`)

`register_lifecycle(provider, on_connect=, on_disconnect=, on_update=)`: `on_connect` runs when the integration lands connected, `on_disconnect` when it is deleted, `on_update` after every `PUT /integrations/{id}` once the edit is flushed, handed an `IntegrationUpdate` (the actor, the request, the extra config the edit replaced, the route's `AfterCommit` for what follows the commit: a cache drop, a call to the provider). `on_connect` / `on_disconnect` are best-effort and never raise; `on_update` keeps state in step with the integration, so its failure fails the edit (409, nothing committed). Nova seeds its rule source on connect; OpenRouter, Abliteration, MeraGPT and OVHcloud AI Endpoints copy a replaced key into the LLM provider they feed on update (`integration_llm_provider.credential_follower(FEED)`, from `services/<provider>_llm_provider.py`, registered by the imports in `api/v1/integrations.py`).

### Webhook deliveries (`webhook_adapters/<provider>.py`)

`api/v1/webhooks.py` branches on no provider. What a provider signs, sends, names or needs before a run is the `ADAPTER` of its module, a `WebhookAdapter` (`webhook_adapter.py`) whose every default is the shared rule; a provider without a module gets the shared rules alone. A check that cannot decide refuses the delivery. `precedence` says which provider answers first when a delivery carries the marks of several; `test_webhook_provider_rules.py` pins that order and the exact answers, refusals included.

### What departs from the standard (`connection_adapter.py`, `tool_build_adapter.py`)

The generic layers name no provider (`tests/test_no_workarounds.py`). A provider with a rule of its own declares it in one module that exports `ADAPTER`; a provider without a module gets the defaults.

| Module | Declares | Read by |
|---|---|---|
| `connection_adapters/<provider>.py` | Authorize parameters, environment host, token client options, what a sign-in reads after it, element listers, delegated connection test, directory lookup, registration on load | The OAuth routes, the element picker, Test Connection, the integrations router |
| `tool_build_adapters/<provider>.py` | The keyword arguments its `build_tools` takes besides the token, its channel bot's token, its log fields | `services/integration_tools.py` |

A plain fact stays a catalog field: `scopes_by_extra_field` (the scopes follow a choice made on the integration), `enforceable_as` and `enforceable_rank` (an element type the tools hold as a boundary). An adapter imports no provider, model or service at module level. `tests/test_connection_adapters_6761.py` pins who declares what.

### Feeding CTEM (`signals.py`, `retest.py`)

What knows a vendor stays in its package, `providers/<provider>/`; `services/ctem/` holds the neutral code and imports no provider (`test_ctem_layout.py`). The package `__init__.py` declares, and nothing shared is edited:

- `client.py`, the paths and the paging of its API, written once for the agent tools, the inventory source and the CTEM reads (`providers/rapid7/client.py`). What each caller asks and how it words a failure stay arguments.
- `signals.py`, the findings read on the CTEM schedule: `register_signal_sources(..., scheduled_read=f"{__name__}.signals")`. Its `READING` is a `SourceReading` (`services/ctem/sources/contract.py`): the shared code reads, records and schedules it. A module that records by itself has a `SCHEDULE` instead, a `ScheduledRead` (`services/ctem/sources/schedule.py`), started by a pass of `background_passes.py` with `reads.start("<provider>")`. Two other declarations name the module instead of `scheduled_read`: `pass_read`, whose `scheduled_pass(db, deadline=...)` reads inside a pass and resumes where the deadline cut it (Wiz), and `after_asset_writes`, whose `evaluate(db, organization_id)` runs after each write of inventory assets (runZero). A vulnerability scanner or an EDR declares `scanner_read` instead: `findings.py` answers the open findings per asset it lists (`FINDINGS`, a `ScannerReading` of `services/ctem/sources/scanner_findings.py`, with the exchange of its credential and its own finding spec when it has them), and the daily sync of `scanner_findings_sync.py` reads, records and schedules it. A source that lists the devices failing a control declares `control_members`: its `CONTROL` is a `ControlReading` of `services/ctem/sources/control_source_members.py`. A platform that runs simulations uses the rule of `services/ctem/sources/simulations.py`.
- `deliveries.py`, what its webhook deliveries do beside the listener table of `signal_listeners.py`: `register_signal_sources(..., deliveries=f"{__name__}.deliveries")`. Its `DELIVERIES` is a `SourceDeliveries` (`services/ctem/signals/deliveries.py`): the signal fields of a payload, the events that close a finding or reopen it before the delivery is recorded, the object the loop guard checks when XTM One writes to the product, and what completes a payload before it is matched. Aikido is the model.
- `crypto.py`, the certificates, keys, protocols and algorithms the vendor states, as `CryptoComponent` rows (`services/ctem/surface/crypto_inventory.py`) or a `TlsPosture` (`services/ctem/surface/surface_crypto.py`). A vendor read once a day for them declares `register_signal_sources(..., crypto_read=f"{__name__}.crypto")`: `read_crypto(token)` answers a `CryptoRead` and never raises, `services/ctem/surface/crypto_sync.py` schedules and stores it. Wiz is the model.
- `surface.py`, the outside view the attack-surface pass reads: `register_signal_sources(..., surface_read=f"{__name__}.surface")`. Its `READER`, built with the credential, is a `SurfaceReader` (`services/ctem/surface/attack_surface.py`). Shodan is the model.
- `code_host.py`, the repositories of a code host and their findings: `register_signal_sources(..., code_host=f"{__name__}.code_host")`. Its `HOST` is a `CodeHost` (`services/inventory/connectors/code.py`): the endpoints, the rows and the specs of its findings (`code_findings.py`). The repository sync and the findings read (`code_findings_sync.py`) are shared.
- what a finding of the vendor opens there: `register_signal_sources(..., finding_page=...)`, one of `SENT_PAGE` (the reader puts the address the vendor sends in the evidence, under a key of `exposure_finding_page.ADDRESS_KEYS`), `DEVICE_PAGE` (the finding has no page of its own: the `portal_route` of the inventory source opens its device) or `NO_PAGE`. The address itself comes from `services/inventory/record_links.py`, the one resolver of the platform: never build one in a reader from an id of an unknown kind.
- `retest.py`, the re-test of a finding from its case: `register_validation_platform(ValidationPlatform(..., module=f"{__name__}.retest"))`. Its `RETEST` is a `RetestAdapter` (`services/ctem/core/validation_contract.py`).

Both go through the client of the agent tools and reuse their queries; a separate query says why. `providers/horizon3/` is the model.

A read of our own products (OpenCTI, OpenAEV, OpenCRQ) follows the same rule: the query, the path, the paging and the mapping of a row are a function of `providers/<product>/` (`cve_reads.py`, `scenario_reads.py`, `risk_scenarios.py`...), given the credential. Whose credential it is, its deadline, its cache and what the answer decides stay in the CTEM module that calls it. Callers that differ (page size, retry, error text) pass the difference as an argument.

### Autonomous runs of a product (`run_policy.py`)

A product whose runs one agent drives alone declares what each of its tools may do around such a run in a `RunPolicy` (`providers/openaev/run_policy.py`): the tools that change the product, the ones that take the id of a run, and the library tool with the actions each part is refused. Register it in `run_policies()`. The gates of `services/builtin_tools/filtering.py` read every registered policy by tool name and name no product; the agents hold their part in their seed (`run_role`, `writes_tradecraft`). `tests/test_run_gates_every_tool.py` pins what each gate removes from the real registry.

### Shipping a dashboard (integration pack)

A provider may ship one ready-made dashboard for the Dashboard Studio: `backend/app/data/integration_dashboards/<provider>.json`, a version 2 dashboard definition (`dashboard_definition`) whose `integration` data sources name **read tools of the provider** (`ToolDefinition.read_only`, or a read verb) and **no `integration_id`**; besides them only `static` and `derived` sources, which read nothing of one installation. `services/dashboard_integration_packs.py` reads and checks every file once (`check_shipped`: the definition validated with a placeholder integration; a file that fails is left out and logged), the catalog serves its title, description, size and tools as `shipped_dashboard`, and the integration's Overview offers it (`IntegrationDashboardCard`, behind `DASHBOARD_STUDIO`). `POST /api/v1/custom-dashboards/from-integration/{integration_id}` creates it for the caller: every `integration` source bound to that integration (`bind`), written by `save_dashboard` (each source checked against the writer: a read tool of an integration they may use with their own credential, 422 otherwise), tagged `integration` and `integration:<provider>`, then opened in the studio. Each viewer reads with their own access, like any dashboard. Write the tools so their JSON answers fit the shapes as they are (`series`, `items`, `columns` + `rows`, a number at a `path`): the dashboard needs no pipeline. `tests/test_dashboard_integration_packs.py` pins that every shipped file loads and reads only tools its provider builds and that only read. Abliteration, MeraGPT and OVHcloud AI Endpoints ship one.

### Step 3: Use in an assignment

An agent's `integration_bindings` (likewise a flow node's) name the integrations it uses. At run time `build_integration_tools()` (`services/integration_tools.py`) loads the bound rows, resolves each credential with `_get_token()` (decrypted, an OAuth token refreshed inline when it is about to expire, the acting person's own credential in `per_user` mode) and calls the provider's `PROVIDER_TOOLS` builder, so its tools join the agentic loop of chats and assignment runs.

## Connectivity Testing (`Test Connection`)

`POST /integrations/{id}/test` answers "does this integration actually work?".
There are two contracts, and picking the wrong one produces a green banner that
verified nothing.

**Default — an authenticated HTTP call.** Add the provider to the `checks`
table in `app/api/v1/integration_testing.py` as a `(url, headers)` pair (or a
dedicated branch when the credential is not a bearer token). The status code is
the verdict. Right for every integration whose health *is* "can we reach their
API with this credential" — nearly all of them.

**Probe — internal state.** Some integrations have no endpoint to call and no
credential to validate: their health lives in our own database or runtime
(synced rules, an installed engine, a local dataset). Those register a probe
with `app/integrations/connectivity.py` instead of growing an `elif` in the
central helper:

```python
# backend/app/integrations/providers/nova.py
from app.integrations.connectivity import ProbeContext, ProbeResult, register_connectivity

async def check_connectivity(ctx: ProbeContext) -> ProbeResult:
    ...  # ctx.db and ctx.integration are populated by the test endpoint
    return ProbeResult.degraded("12 active rules, keyword tier only — …")

register_connectivity("nova", check_connectivity)
```

A registered probe **owns the entire verdict**: it runs before credential
resolution, before the `checks` table, and before the `"appears configured"`
fallback. That is what makes credential-less providers testable — without it
the endpoint stops at `"No credentials stored for this integration"` and the
probe is never reached.

Three outcomes, no more: `ProbeResult.ok` / `.degraded` (wire status `info` —
the frontend's blue "works, with caveats" banner) / `.failed`. A probe must be
read-only and cheap (it runs on a button press), must never echo a credential
into its message, and cannot hang or raise — the dispatcher enforces a timeout
and captures exceptions so the endpoint's never-raises contract holds.

An `ok` or `info` verdict self-heals a stale `not_connected` status for
credential-less integrations.

The test endpoint only requires that the caller can *see* the integration, so
a probe must not quote text kept for the people who fix it - a stored sync
error - unless `ctx.caller_can_manage` is true (set by the endpoint from
`helpers.can_manage`; `False` when the caller is unknown). Anyone else gets a
fixed sentence: Nova serves its last sync error through
`nova_rule_sync.served_sync_error()`, the helper its admin-only rule source
routes use too.
