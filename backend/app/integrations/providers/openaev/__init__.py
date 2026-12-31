# SPDX-License-Identifier: Apache-2.0

"""OpenAEV integration provider package.

Comprehensive management of an OpenAEV (Adversarial Exposure Validation /
Breach & Attack Simulation) platform via its REST API.

The provider is split by domain:

* ``_common``          - shared HTTP headers, search-body builder, filters,
                         UI-link helper, enums, and entity formatters.
* ``core``             - the original tool set (assets, teams, scenarios,
                         payloads, injects, atomic testing, findings,
                         reference data, exercises) - relocated unchanged.
* ``simulations``      - simulation (exercise) lifecycle + execution and
                         scenario lifecycle (launch/recurrence/import/export).
* ``injects``          - injects (CRUD + execution).
* ``expectations``     - expectation results: the scored verdict on the
                         security controls (simulation results, ATT&CK
                         breakdown, per-target rows, drift, manual validation).
* ``threat_arsenal``   - Threat Arsenal actions (the v3 payload surface).
* ``dashboards``       - ad-hoc analytics queries + custom dashboards/widgets.
* ``notifications``    - notifiers, notification triggers, per-user inbox.
* ``preview``          - feature-flagged surfaces (attack path, chaining) that
                         answer 404 when their flag is off.
* ``testing``          - atomic testing + payload management.
* ``assets``           - endpoints, asset groups, security platforms (writes).
* ``asset_coverage``   - what already targets one asset: its groups, the
                         scenarios (recurrence), simulations and atomic
                         testings, the latest result (read-only).
* ``teams``            - teams + players (writes).
* ``access``           - organizations, users/groups/roles (tenant + platform
                         EE) and the authenticated user profile.
* ``content``          - documents, channels, articles, challenges.
* ``phishing``         - phishing landing pages + email templates (Components).
* ``lessons_reports``  - lessons learned + reports.
* ``taxonomy``         - tags, kill chain phases, attack patterns, variables.
* ``findings``         - findings + vulnerabilities (writes).
* ``platform``         - connectors (read) + platform settings.
* ``health_reads``     - read-only module health reads of the Platform Health
                         module checker (#101 S15b-2c).

Token format passed by the dispatcher: ``base_url||api_token`` (the
``extra_config`` base_url is prepended by ``_get_token`` in
``integration_tools.py``).
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.module_versions import RegisteredVersionFn
from app.integrations.finding_states import FindingStates, register_finding_states
from app.integrations.http import RefreshFn, parse_compound_token
from app.integrations.short_id import install_short_id_guard
from app.integrations.signal_resync import SignalResync, register_signal_resync
from app.integrations.signal_sources import SENT_PAGE, register_signal_sources
from app.integrations.validation_platforms import ValidationPlatform, register_validation_platform
from app.tools.base import CallableToolExecutor, ToolDefinition

from ._common import (
    PersistFileFn,
    PlatformCapabilities,
    _aev_link,
    _fmt_asset,
    _fmt_finding,
    _fmt_payload,
    _fmt_player,
    _fmt_scenario,
    _fmt_team,
    _headers,
)
from .access import register as register_access
from .asset_coverage import register as register_asset_coverage
from .assets import register as register_assets
from .autonomous import register as register_autonomous
from .content import register as register_content
from .core import register_core
from .dashboards import register as register_dashboards
from .expectations import register as register_expectations
from .findings import register as register_findings
from .health_reads import register as register_health_reads
from .injects import register as register_injects
from .lessons_reports import register as register_lessons_reports
from .notifications import register as register_notifications
from .phishing import register as register_phishing
from .platform import register as register_platform
from .preview import register as register_preview
from .read_scope import ReadScope
from .simulations import register as register_simulations
from .taxonomy import register as register_taxonomy
from .teams import register as register_teams
from .testing import register as register_testing
from .threat_arsenal import register as register_threat_arsenal

logger = logging.getLogger(__name__)

# Its findings arrive by delivery: the state of each is read back in OpenAEV.
register_finding_states("openaev", FindingStates(module=f"{__name__}.finding_states", lists_open=True))
# Its trigger paths are XTM One's own (``ctem_signal_sources``): it declares the read of its tls-pqc measures
# and the reading of its own deliveries.
register_signal_sources(
    "openaev",
    order=0,
    # #7484: the signal of a new asset is keyed on the id OpenAEV gives the asset, which its inventory record carries.
    device_keyed_events=("asset_created",),
    deliveries=f"{__name__}.deliveries",
    crypto_read=f"{__name__}.crypto",
    finding_page=SENT_PAGE,
)
# A CTEM purge can replay its open findings (its simulation results are transitions no listing gives).
register_signal_resync(
    "openaev_findings", SignalResync("Open findings OpenAEV reported on your assets", f"{__name__}.signal_resync")
)

__all__ = [
    "_aev_link",
    "_fmt_asset",
    "_fmt_finding",
    "_fmt_payload",
    "_fmt_player",
    "_fmt_scenario",
    "_fmt_team",
    "build_tools",
]

# #6849: the default of a CTEM validation when it is connected, with its own launch path.
register_validation_platform(ValidationPlatform("openaev", "OpenAEV", native=True))


def build_tools(
    token: str,
    executor: CallableToolExecutor,
    *,
    persist_file_fn: PersistFileFn | None = None,
    refresh_fn: RefreshFn | None = None,
    tenant_id: str = "",
    registered_version_fn: RegisteredVersionFn | None = None,
    **_kwargs: Any,
) -> list[ToolDefinition]:
    """Build OpenAEV integration tools.

    ``token`` is ``base_url||api_token`` (compound format).

    ``persist_file_fn`` (injected by ``integration_tools``) persists
    tool-generated bytes as a real downloadable attachment. Used by the
    reporting and document download actions; when absent the downloaded file
    stays in memory for the run, next to the document URL.

    ``refresh_fn`` (injected by ``integration_tools``) re-mints the auth token
    on a 401/403. For a platform-managed integration it re-issues the
    short-lived cross-platform JWT, which is what keeps a long autonomous run
    from 401-storming once the initial 10 min token expires (WS2). It is bound
    onto the shared headers so every REST call routed through ``_api`` recovers
    transparently; a static-API-key integration passes no callback and keeps
    the original single-shot behaviour.

    ``tenant_id`` (injected by ``integration_tools``) is the integration's
    optional Tenant field: the OpenAEV tenant every tool request goes to. Empty,
    the tenant is chosen from the caller's memberships (``_select_tenant``).
    """
    base_url, api_token = parse_compound_token(token, 2)
    # ``parse_compound_token`` does not normalise - strip whitespace and the
    # trailing slash exactly once so all downstream uses (REST endpoints,
    # ``[Open in OpenAEV](...)`` markdown links) compose cleanly. Strip the
    # token too so a ``base_url|| token`` value can't produce a malformed
    # ``Authorization: Bearer  <token>`` header that fails authentication.
    base_url = base_url.strip().rstrip("/")
    api_token = api_token.strip()
    headers = _headers(api_token, refresh_fn=refresh_fn)

    if not base_url:
        logger.debug(
            "OpenAEV base_url is empty - returning no tools. Edit the integration and ensure the base URL is set."
        )
        return []

    # One lazily-loaded settings snapshot per tool-set: resolves the default
    # tenant id (for the routes that exist only in tenant-scoped form) and the
    # enabled preview features (which gate whole modules behind a 404).
    capabilities = PlatformCapabilities(base_url, headers, configured_tenant_id=tenant_id)
    # Every module's requests scope themselves to the default tenant through
    # this one resolver (read by ``_scope_path``), so a new module cannot forget.
    headers.tenant_scope = capabilities
    # The caller's read rights (GET /api/me, once per tool set): OpenAEV answers an
    # empty page to a grant-limited identity, so the count reads say so (#1444).
    headers.read_scope = ReadScope(base_url, headers)

    tools: list[ToolDefinition] = []
    tools += register_core(base_url, headers, executor)
    tools += register_simulations(base_url, headers, executor, persist_file_fn=persist_file_fn)
    tools += register_injects(base_url, headers, executor)
    tools += register_expectations(base_url, headers, executor)
    tools += register_testing(base_url, headers, executor)
    tools += register_assets(base_url, headers, executor)
    tools += register_asset_coverage(base_url, headers, executor)
    tools += register_teams(base_url, headers, executor)
    tools += register_access(base_url, headers, executor)
    tools += register_content(base_url, headers, executor, persist_file_fn=persist_file_fn)
    tools += register_phishing(base_url, headers, executor)
    tools += register_lessons_reports(base_url, headers, executor, persist_file_fn=persist_file_fn)
    tools += register_taxonomy(base_url, headers, executor)
    tools += register_findings(base_url, headers, executor, capabilities=capabilities)
    tools += register_threat_arsenal(base_url, headers, executor, capabilities=capabilities)
    tools += register_dashboards(base_url, headers, executor)
    tools += register_notifications(base_url, headers, executor)
    tools += register_preview(base_url, headers, executor, capabilities=capabilities)
    tools += register_platform(
        base_url,
        headers,
        executor,
        capabilities=capabilities,
        registered_version_fn=registered_version_fn,
    )
    tools += register_autonomous(base_url, headers, executor)
    tools += register_health_reads(base_url, headers, executor)
    # An 8-hex id prefix is answered by OpenAEV as a missing object ("Inject not
    # found"): refuse it by name before any request (app.integrations.short_id).
    install_short_id_guard(executor, [tool.name for tool in tools], platform="OpenAEV")
    return tools
