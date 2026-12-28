# SPDX-License-Identifier: Apache-2.0

"""OpenAEV events moving CTEM cases (CTEM-15, #918): event-driven, no poll, no model call.

A provisioned OpenAEV trigger delivers to the per-assignment webhook route
(``services/openaev_trigger_provisioning.py`` names the event of a delivery).
Two things happen there, whatever assignment the delivery reaches:

- the signal table (``services/ctem_signal_listeners.py``) records a path 8
  signal for ``scenario_score_degraded`` (a mitigation that was proven no
  longer holds);
- :func:`note_event` (this module) finds the cases a result is about, a
  case whose validation reference or OpenAEV member names the delivered
  resource, writes one ``source_event`` entry in each case's history and
  raises ``ctem_case.validation_finished`` once per case and occurrence. The
  loop fleets listen to it (routed by trigger path, as the other case
  events), read the result in OpenAEV and write it on the case with
  ``record_ctem_case_validation``, which resolves or reopens the case.

Path 4 (an attack path reaching a critical asset, OpenAEV's
``CRITICAL_ASSET_REACHED`` since CTEM-13) records a ``proven_exploitable``
signal through the signal table and, as a case event key, moves the cases
that wait on the simulation.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services.ctem_validation_window import caseless_data, finish_data, read_window

logger = logging.getLogger(__name__)

PROVIDER = "openaev"
#: The platform event a case raises when an OpenAEV result it waits on arrives.
CASE_VALIDATION_FINISHED = "ctem_case.validation_finished"
#: The delivered events that can carry a case's validation or re-test result. ``atomic_test_finished``
#: (#4628): a one-off validation of one inject runs as an atomic test, the case's validation ref
#: naming the inject id.
CASE_EVENT_KEYS: frozenset[str] = frozenset(
    {
        "simulation_finished",
        "atomic_test_finished",
        "finding_updated",
        "finding_deleted",
        "critical_asset_reached",
    }
)
#: The states in which a case still waits on a result (a resolved case reopens through a failed re-test).
WAITING_STATES: tuple[str, ...] = (*OPEN_STATES, "mitigated_watching", "resolved")
#: Most cases one delivery is matched against.
SCAN_LIMIT = 500
#: The history kind of the entry (``ctem_case_events.kind`` is 20 characters).
HISTORY_KIND = "source_event"


def delivered(payload: Mapping[str, Any]) -> dict[str, str]:
    """The OpenAEV facts of a normalized delivery (``_openaev_event``), as text."""
    meta = payload.get("_openaev_event") if isinstance(payload, Mapping) else None
    if not isinstance(meta, Mapping):
        return {}
    return {k: str(v).strip() for k, v in meta.items() if isinstance(v, str | int) and str(v).strip()}


#: The OpenAEV Scenario field that declares a reachability assertion (OpenAEV REST API, "Reachability assertions").
ASSERTION_FIELD = "scenario_reachability_assertion"


async def stamp_reachability_assertion(
    event: str, payload: dict[str, Any], *, integration_id: str, verified: bool
) -> bool | None:
    """CTEM-26: say on a score degradation whether its scenario is a reachability assertion.

    OpenAEV reports a failed assertion (a target that should not answer answers) as
    the existing ``SCORE_DEGRADATION`` of the scenario, and the delivery does not say
    the scenario is an assertion. The scenario is read once with the integration
    owner's credential and ``reachability_assertion`` is written on the normalized
    event, so the signal table records an outside-lens exposure (path 5) instead of a
    mitigation regression (path 8). Verified deliveries only; never raises. The flag
    read, ``None`` when it was not read (the delivery then stays path 8).
    """
    from app.core.config import settings

    meta = payload.get("_openaev_event") if isinstance(payload, dict) else None
    if not verified or settings.is_copilot_like or event != "scenario_score_degraded" or not isinstance(meta, dict):
        return None
    scenario_id = str(meta.get("resource_id") or "").strip()
    if str(meta.get("resource_type") or "").upper() != "SCENARIO" or not scenario_id:
        return None
    try:
        flag = await _read_assertion_flag(integration_id, scenario_id)
    except Exception:
        logger.warning("OpenAEV scenario %s not read for its reachability assertion flag", scenario_id, exc_info=True)
        return None
    if flag is not None:
        meta["reachability_assertion"] = flag
    return flag


async def stamp_finding_facts(event: str, payload: dict[str, Any], *, integration_id: str, verified: bool) -> bool:
    """#3208: write a delivered finding's type, value and assets on the normalized event.

    OpenAEV's notification names the finding by id and a free-text message only, so the
    finding is read once (:func:`_read_object`, #4292: as a person OpenAEV knows) and its facts are carried
    as the resync carries them (``ctem_signal_listeners.finding_meta``): the scope gate then
    resolves the signal on its host, IP and assets. Verified ``finding_created`` deliveries
    only; a delivery that already carries them is left as is. Never raises; ``True`` when written.

    #4211: OpenAEV's message is a generic event line (``[finding] Cve created``), so once the
    finding is read the label is always composed from it as the resync composes it
    (``finding_label``: the value on its assets, a credential by its type alone); OpenAEV's
    line is kept as ``openaev_message`` for the evidence. A finding that cannot be read keeps a
    label that names its id, so two unread findings never share one label.
    """
    from urllib.parse import quote

    from app.core.config import settings
    from app.integrations.providers.openaev._common import parse_finding
    from app.integrations.providers.openaev.deliveries import finding_label, finding_meta
    from app.services.ctem_exposure_read import PORT_FINDING_TYPES
    from app.services.ctem_signal_listeners import FINDING_PROTOCOL

    meta = payload.get("_openaev_event") if isinstance(payload, dict) else None
    if not verified or settings.is_copilot_like or event != "finding_created" or not isinstance(meta, dict):
        return False
    finding_id = str(meta.get("resource_id") or "").strip()
    if str(meta.get("resource_type") or "").upper() != "FINDING" or not finding_id or meta.get("finding_type"):
        return False
    try:
        body = await _read_object(integration_id, f"/api/findings/{quote(finding_id, safe='')}")
    except Exception:
        logger.warning("OpenAEV finding %s not read for its host and assets", finding_id, exc_info=True)
        body = None
    finding = parse_finding(body) if isinstance(body, dict) else None
    protocol = ""
    if finding is not None and finding.type in PORT_FINDING_TYPES:
        finding, protocol = await with_port_scan(integration_id, finding)
    elif finding is not None:
        finding = await with_inject_source(integration_id, finding)
    facts = finding_meta(finding) if finding is not None else {}
    if facts and protocol:
        facts[FINDING_PROTOCOL] = protocol
    if finding is None or not facts:
        meta["message"] = unread_finding_label(meta.get("message"), finding_id)
        return False
    meta.update(facts)
    original = str(meta.get("message") or "").strip()
    if original:
        meta["openaev_message"] = original
    meta["message"] = finding_label(finding.type, finding.value, finding.asset_labels, finding.name)
    return True


async def with_inject_source(integration_id: str, finding: Any) -> Any:
    """#4557: *finding* with the injector type of its inject (``GET /api/injects/{id}``, ``inject_type``).

    The passive class of a Censys or Shodan finding OpenAEV stamped no observation for comes from
    its source contract. Unchanged when it names no inject or the inject is not read; never raises.
    """
    from urllib.parse import quote

    from app.integrations.providers.openaev._common import finding_with_source, inject_source

    inject_id = getattr(finding, "inject_id", None)
    if not inject_id or getattr(finding, "source", None):
        return finding
    try:
        body = await _read_object(integration_id, f"/api/injects/{quote(str(inject_id), safe='')}")
    except Exception:
        logger.warning("OpenAEV inject %s not read for the source of its finding", inject_id, exc_info=True)
        return finding
    return finding_with_source(finding, inject_source(body))


async def with_port_scan(integration_id: str, finding: Any) -> tuple[Any, str]:
    """#6698: a port *finding* with the source of its inject, and the one protocol its scan read.

    The protocol is empty when the inject was not read, is no port scan or reads both: OpenAEV names none on the
    finding, and a port of a UDP scan is never written as TCP. Never raises.
    """
    from urllib.parse import quote

    from app.integrations.providers.openaev._common import finding_with_source, inject_source
    from app.services.ctem_exposure_rescan import is_exposure_scan, scan_protocols

    inject_id = getattr(finding, "inject_id", None)
    if not inject_id:
        return finding, ""
    try:
        body = await _read_object(integration_id, f"/api/injects/{quote(str(inject_id), safe='')}")
    except Exception:
        logger.warning("OpenAEV inject %s not read for the protocol of its port", inject_id, exc_info=True)
        return finding, ""
    if not getattr(finding, "source", None):
        finding = finding_with_source(finding, inject_source(body))
    if not isinstance(body, dict) or not is_exposure_scan(body):
        return finding, ""
    protocols = scan_protocols(body)
    return finding, next(iter(protocols)) if len(protocols) == 1 else ""


def unread_finding_label(message: Any, finding_id: str) -> str:
    """#4211: the label of a finding that was not read (pure): OpenAEV's line with the finding id.

    ``Finding <id>`` when the delivery carried no line; the id is not added twice.
    """
    text = str(message or "").strip()
    if not text:
        return f"Finding {finding_id}"
    return text if finding_id in text else f"{text} ({finding_id})"


#: #3509: the OpenAEV endpoint fields an ``asset_created`` delivery carries as its identity keys.
ASSET_FACT_FIELDS: tuple[str, ...] = (
    "asset_name",
    "asset_hostname",
    "asset_mac_addresses",
    "asset_external_reference",
)
#: #3509: the most MAC addresses one delivery carries (an endpoint reports one per interface).
ASSET_MACS_KEPT = 20
#: #4307: the OpenAEV fields that say what kind of asset was created and whether it is exposed:
#: the persistence type (``endpoint`` / ``asset`` / ``security_platform``), the category
#: (``HOST``, ``SOURCE_CODE``...), the internet-facing flag, its addresses and URL, the source
#: that last saw it, its creation date, and whether an agent enrolled it.
ASSET_KIND_TEXT_FIELDS: tuple[str, ...] = (
    "asset_type",
    "asset_category",
    "asset_subcategory",
    "asset_seen_ip",
    "asset_url",
    "asset_last_seen_source",
    "asset_created_at",
    "endpoint_platform",
)
#: #4307: the most addresses one delivery carries.
ASSET_IPS_KEPT = 20


def asset_facts(body: Any) -> dict[str, Any]:
    """#3509: the identity keys of an OpenAEV asset read (pure): name, hostname, MACs, external reference.

    #4307: and what kind of asset it is (:data:`ASSET_KIND_TEXT_FIELDS`, ``asset_internet_facing``,
    ``asset_ips``, ``asset_agent_enrolled``), so the listener tells an exposure from a new record.
    """
    if not isinstance(body, dict):
        return {}
    out: dict[str, Any] = {}
    for name in ("asset_name", "asset_hostname", "asset_external_reference"):
        value = str(body.get(name) or "").strip()
        if value:
            out[name] = value[:300]
    macs = body.get("asset_mac_addresses")
    if isinstance(macs, list):
        kept = [str(m).strip()[:64] for m in macs if str(m or "").strip()]
        if kept:
            out["asset_mac_addresses"] = list(dict.fromkeys(kept))[:ASSET_MACS_KEPT]
    if not out:
        return out
    for name in ASSET_KIND_TEXT_FIELDS:
        field = body.get(name)
        if isinstance(field, str) and field.strip():
            out[name] = field.strip()[:300]
    if isinstance(body.get("asset_internet_facing"), bool):
        out["asset_internet_facing"] = body["asset_internet_facing"]
    ips = body.get("asset_ips")
    if isinstance(ips, list):
        kept = [str(i).strip()[:64] for i in ips if str(i or "").strip()]
        if kept:
            out["asset_ips"] = list(dict.fromkeys(kept))[:ASSET_IPS_KEPT]
    agents = body.get("asset_agents")
    if isinstance(agents, list):
        out["asset_agent_enrolled"] = bool(agents)
    return out


async def read_asset_facts(integration_id: str, asset_id: str) -> dict[str, Any] | None:
    """#4307: one OpenAEV asset read for :func:`asset_facts` (``/api/endpoints/{id}``, else ``/api/assets/{id}``).

    ``{}`` when OpenAEV answers the asset does not exist (or carries no identity key), ``None``
    when it was not read. Raises what the read raises.
    """
    from urllib.parse import quote

    facts: dict[str, Any] = {}
    unread = False
    for path in (f"/api/endpoints/{quote(asset_id, safe='')}", f"/api/assets/{quote(asset_id, safe='')}"):
        body = await _read_object(integration_id, path)
        if body is None:
            unread = True
            continue
        facts = asset_facts(body) if body is not GONE else {}
        if facts:
            return facts
    return None if unread else facts


async def stamp_asset_facts(event: str, payload: dict[str, Any], *, integration_id: str, verified: bool) -> bool:
    """#3509: write a created asset's name, hostname, MACs and external reference on the normalized event.

    OpenAEV's notification names the asset by id only, and the inventory learns OpenAEV assets at
    the next asset sync: without these keys a new endpoint never matches the inventory row another
    source (Intune, Defender) holds for the same machine. The endpoint is read once with the
    integration owner's credential (``/api/endpoints/{id}``, else ``/api/assets/{id}``). Verified
    ``asset_created`` deliveries only; a delivery that already carries them is left as is. Never
    raises; ``True`` when written.
    """
    from app.core.config import settings

    meta = payload.get("_openaev_event") if isinstance(payload, dict) else None
    if not verified or settings.is_copilot_like or event != "asset_created" or not isinstance(meta, dict):
        return False
    asset_id = str(meta.get("resource_id") or "").strip()
    if str(meta.get("resource_type") or "").upper() != "ASSET" or not asset_id:
        return False
    if any(meta.get(name) for name in ASSET_FACT_FIELDS):
        return False
    try:
        facts = await read_asset_facts(integration_id, asset_id)
    except Exception:
        logger.warning("OpenAEV asset %s not read for its identity keys", asset_id, exc_info=True)
        return False
    if not facts:
        return False
    meta.update(facts)
    return True


#: #5318: the most inject targets one score degradation reads (assets, then asset groups).
SCENARIO_TARGET_ASSETS_READ = 20
SCENARIO_TARGET_GROUPS_READ = 10
#: #5318: the normalized-event keys a scenario's targets are written under (read by
#: ``ctem_signal_listeners.scenario_target_evidence``).
SCENARIO_TARGETS_READ = "scenario_targets_read"
SCENARIO_TARGET_ASSET_IDS = "scenario_target_asset_ids"
SCENARIO_TARGET_GROUP_IDS = "scenario_target_group_ids"
SCENARIO_TARGET_GROUP_NAMES = "scenario_target_group_names"
SCENARIO_TARGET_ASSETS = "scenario_target_assets"


def scenario_inject_rows(body: Any) -> list[dict[str, Any]]:
    """#5318: the injects of a ``GET /api/scenarios/{id}/injects`` answer, a list or a page (pure)."""
    rows = body.get("content") if isinstance(body, dict) else body
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def scenario_target_ids(rows: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """#5318: the asset ids and asset group ids the enabled injects of a scenario target (pure), each once."""
    from app.integrations.providers.openaev._common import _relation_ids

    assets: list[str] = []
    groups: list[str] = []
    for row in rows:
        if row.get("inject_enabled") is False:
            continue
        assets += _relation_ids(row.get("inject_assets"), "asset_id")
        groups += _relation_ids(row.get("inject_asset_groups"), "asset_group_id")
    return list(dict.fromkeys(assets)), list(dict.fromkeys(groups))


async def stamp_scenario_targets(event: str, payload: dict[str, Any], *, integration_id: str, verified: bool) -> bool:
    """#5318: write the assets and asset groups a degraded scenario targets on the normalized event.

    A score degradation names the scenario only, and a mitigation regression (path 8) is about the
    assets the scenario's injects target: without them the scope gate can never resolve the signal.
    The injects are read once (``/api/scenarios/{id}/injects``) with the identity OpenAEV accepts
    (:func:`_read_object`), then each targeted asset (:func:`read_asset_facts`) and asset group
    (``/api/asset_groups/{id}``), capped. ``scenario_targets_read`` says whether the injects were read,
    so the gate states why a regression whose targets resolve nowhere is not a case. A reachability
    assertion (path 5, :func:`stamp_reachability_assertion` runs first) is left as is. Verified
    deliveries only; never raises; ``True`` when targets were written.
    """
    from urllib.parse import quote

    from app.core.config import settings

    meta = payload.get("_openaev_event") if isinstance(payload, dict) else None
    if not verified or settings.is_copilot_like or event != "scenario_score_degraded" or not isinstance(meta, dict):
        return False
    scenario_id = str(meta.get("resource_id") or "").strip()
    if str(meta.get("resource_type") or "").upper() != "SCENARIO" or not scenario_id:
        return False
    if meta.get("reachability_assertion") is True or SCENARIO_TARGETS_READ in meta:
        return False
    try:
        body = await _read_object(integration_id, f"/api/scenarios/{quote(scenario_id, safe='')}/injects")
    except Exception:
        logger.warning("OpenAEV scenario %s not read for its inject targets", scenario_id, exc_info=True)
        body = None
    if body is None or body is GONE:
        meta[SCENARIO_TARGETS_READ] = False
        return False
    asset_ids, group_ids = scenario_target_ids(scenario_inject_rows(body))
    meta[SCENARIO_TARGETS_READ] = True
    asset_ids, group_ids = asset_ids[:SCENARIO_TARGET_ASSETS_READ], group_ids[:SCENARIO_TARGET_GROUPS_READ]
    if not asset_ids and not group_ids:
        return False
    assets: list[dict[str, Any]] = []
    for asset_id in asset_ids:
        try:
            facts = await read_asset_facts(integration_id, asset_id)
        except Exception:
            logger.warning("OpenAEV asset %s not read for its scenario target keys", asset_id, exc_info=True)
            facts = None
        if facts:
            assets.append(facts)
    names: list[str] = []
    for group_id in group_ids:
        try:
            group = await _read_object(integration_id, f"/api/asset_groups/{quote(group_id, safe='')}")
        except Exception:
            logger.warning("OpenAEV asset group %s not read for its name", group_id, exc_info=True)
            group = None
        name = str(group.get("asset_group_name") or "").strip() if isinstance(group, dict) else ""
        if name:
            names.append(name[:300])
    meta[SCENARIO_TARGET_ASSET_IDS] = asset_ids
    meta[SCENARIO_TARGET_GROUP_IDS] = group_ids
    if names:
        meta[SCENARIO_TARGET_GROUP_NAMES] = names
    if assets:
        meta[SCENARIO_TARGET_ASSETS] = assets
    return True


async def _read_assertion_flag(integration_id: str, scenario_id: str) -> bool | None:
    from urllib.parse import quote

    body = await _read_object(integration_id, f"/api/scenarios/{quote(scenario_id, safe='')}")
    value = body.get(ASSERTION_FIELD) if isinstance(body, dict) else None
    return value if isinstance(value, bool) else None


#: What :func:`_read_object` answers when OpenAEV says the object does not exist (a 404):
#: told apart from ``None`` (unread: unreachable, 5xx, no credential), which fails open.
GONE: Any = object()

#: #4292: the identity OpenAEV last accepted for an integration's receiver reads, by integration id
#: (process-local): tried first, so a read pays the refused identities once per process.
_ACCEPTED_READER: dict[str, str | None] = {}


async def reader_ids(db: AsyncSession, integration: Any) -> list[str | None]:
    """#4292: the identities a receiver read of *integration* tries, in order.

    A stored credential (API key, OAuth) is the owner's, as before: ``[owner]``. A
    ``platform_managed`` row mints a JWT per person, and its owner is often the seed account
    (a company-managed row), which OpenAEV does not know (401 on every read). So the people
    OpenAEV can know come first, the same order as the PIR read (``organization_pirs``):
    the run-as users of the integration's OpenAEV signal sources, then the active
    administrators, the owner last; the seed account and inactive users are left out. The
    identity OpenAEV last accepted is tried first.
    """
    owner = str(integration.user_id) if integration.user_id else None
    if getattr(integration, "auth_type", None) != "platform_managed":
        return [owner]
    from app.models.ctem_signal_source import CtemSignalSource
    from app.models.user import User
    from app.services.organization.pirs import ordered_identities

    async def user(user_id: Any) -> Any:
        return await db.get(User, user_id) if user_id else None

    sources = (
        (
            await db.execute(
                select(CtemSignalSource.run_as_user_id)
                .where(
                    CtemSignalSource.provider == PROVIDER,
                    CtemSignalSource.integration_id == integration.id,
                    CtemSignalSource.run_as_user_id.is_not(None),
                )
                .order_by(CtemSignalSource.enabled.desc(), CtemSignalSource.created_at)
            )
        )
        .scalars()
        .all()
    )
    admins = (
        (
            await db.execute(
                select(User).where(User.role == "admin", User.is_active.is_(True)).order_by(User.created_at).limit(20)
            )
        )
        .scalars()
        .all()
    )
    people = ordered_identities(
        None, [await user(u) for u in dict.fromkeys(sources)], list(admins), await user(integration.user_id)
    )
    ids: list[str | None] = [str(p.id) for p in people]
    accepted = _ACCEPTED_READER.get(str(integration.id))
    if accepted in ids:
        ids.remove(accepted)
        ids.insert(0, accepted)
    return ids


async def reader_connection(integration_id: str, user_id: str | None) -> tuple[str, Any] | None:
    """The base URL and request headers of an OpenAEV integration with *user_id*'s credential.

    ``None`` when the integration is not an OpenAEV one or no credential resolves for them.
    """
    import uuid

    from app.core.database import async_session
    from app.integrations.providers.openaev._common import _headers
    from app.models.integration import Integration
    from app.services.integration_tools import _get_token

    async with async_session() as db:
        integration = await db.get(Integration, uuid.UUID(integration_id))
        if integration is None or integration.provider != PROVIDER:
            return None
        token = await _get_token(db, integration_id, PROVIDER, user_id=user_id, integ=integration)
    if not token or "||" not in str(token):
        return None
    base_url, _, api_token = str(token).partition("||")
    return base_url.strip().rstrip("/"), _headers(api_token.strip())


async def _readers(integration_id: str) -> tuple[str, list[str | None]] | None:
    """The integration's name and :func:`reader_ids`; ``None`` when it is no OpenAEV integration."""
    import uuid

    from app.core.database import async_session
    from app.models.integration import Integration

    async with async_session() as db:
        integration = await db.get(Integration, uuid.UUID(integration_id))
        if integration is None or integration.provider != PROVIDER:
            return None
        return str(integration.name or integration_id), await reader_ids(db, integration)


def refused(err: str | None) -> bool:
    """#4292: whether *err* is OpenAEV refusing the identity (401 or 403), worded by ``format_http_error``."""
    return bool(err) and (" authentication failed" in str(err) or " access denied" in str(err))


#: #4292: the most identities one receiver read tries before it gives up.
MAX_READERS = 5


async def _read_object(integration_id: str, path: str, *, method: str = "get", body: Any = None) -> Any:
    """One OpenAEV object read with the first identity OpenAEV accepts (:func:`reader_ids`).

    ``GONE`` when OpenAEV answers not found, ``None`` when unread for any other reason; an
    identity OpenAEV refuses (401, 403) hands the read to the next one. A read no identity
    could make is logged with the integration and why (#4292: it was silent). *method* and
    *body* make a search read (a ``post`` with its JSON body, #4558) go the same way.
    """
    from app.integrations.http import is_not_found_error
    from app.integrations.providers.openaev._common import _api

    found = await _readers(integration_id)
    if found is None:
        return None
    name, ids = found
    tried = refusals = 0
    for user_id in ids[:MAX_READERS]:
        connection = await reader_connection(integration_id, user_id)
        if connection is None:
            continue
        tried += 1
        base_url, headers = connection
        resp, err = await _api(base_url, headers, method, path, f"{method.upper()} {path}", json=body)
        if refused(err):
            refusals += 1
            continue
        _ACCEPTED_READER[integration_id] = user_id
        if err and is_not_found_error(err):
            return GONE
        if err or resp is None:
            return None
        return resp.json()
    _ACCEPTED_READER.pop(integration_id, None)
    logger.warning(
        "OpenAEV integration %s (%s): %s not read, %s",
        name,
        integration_id,
        path,
        f"OpenAEV refused all {refusals} identities tried"
        if tried
        else f"no credential resolved for any of {len(ids[:MAX_READERS])} identities",
    )
    return None


#: The events OpenAEV delivers again on every later update of the same object: its live
#: triggers watch ``UPDATE`` filtered on a state, with no "changed to" event, so a finished
#: simulation edited later is notified again (c87c8335). The OpenAEV field that tells one
#: run of the object from the next (a relaunched simulation ends again, later); a dotted
#: field is read nested. An atomic test (#4628) is an inject: its status keeps the end of
#: its run, and a relaunch gives it a new inject id anyway.
ONCE_PER_OCCURRENCE: dict[str, tuple[str, str]] = {
    "simulation_finished": ("/api/exercises/{id}", "exercise_end_date"),
    "atomic_test_finished": ("/api/atomic-testings/{id}", "inject_status.tracking_end_date"),
}
#: How long a delivered occurrence is remembered (a later update past it starts one more run).
REPEAT_TTL_SECONDS = 30 * 24 * 3600


async def claim_occurrence(
    event: str, payload: Mapping[str, Any], *, integration_id: str, assignment_id: str, verified: bool
) -> tuple[bool, str | None]:
    """Claim this occurrence of a once-per-occurrence event for *assignment_id*.

    Answers ``(repeat, claim)``: ``repeat`` is true when the assignment already received
    the occurrence; ``claim`` is the key this delivery claimed, or ``None``. The caller
    keeps the claim only once the delivery started or queued a run, and hands it to
    :func:`release_occurrence` on every other path (dropped, filtered, busy, failed), so
    a later delivery of the same occurrence still runs.

    ``simulation_finished`` is delivered once per simulation and end date: a later update
    of the same finished simulation is a repeat; a relaunched simulation ends again with
    a new end date and is delivered. Verified deliveries only (a forged one never claims
    an occurrence); fails open: an unread end date or an unreachable Redis delivers as
    before. A simulation OpenAEV no longer has (deleted, or its CTEM case deleted) is
    dropped as a repeat with no claim, so no run starts against a missing object
    (#2499); a ``DELETE`` delivery is dropped before any read. The claim is one atomic
    ``SET NX``, so two concurrent deliveries of one occurrence never both run. Never raises.
    """
    read = ONCE_PER_OCCURRENCE.get(event)
    meta = payload.get("_openaev_event") if isinstance(payload, Mapping) else None
    if read is None or not verified or not isinstance(meta, Mapping):
        return False, None
    resource_id = str(meta.get("resource_id") or "").strip()
    if not resource_id:
        return False, None
    if str(meta.get("operation") or "").upper() == "DELETE":
        logger.info("OpenAEV %s %s is a deletion, delivery dropped", event, resource_id)
        return True, None
    from urllib.parse import quote

    path, field = read
    try:
        body = await _read_object(integration_id, path.format(id=quote(resource_id, safe="")))
    except Exception:
        logger.warning("OpenAEV %s %s not read for its occurrence", event, resource_id, exc_info=True)
        return False, None
    if body is GONE:
        logger.info("OpenAEV %s %s: object gone, delivery dropped", event, resource_id)
        return True, None
    occurrence = _field(body, field)
    if not isinstance(occurrence, str) or not occurrence.strip():
        return False, None
    marker = "\n".join((assignment_id, event, resource_id, occurrence.strip()))
    key = f"openaev:occurrence:{hashlib.sha256(marker.encode()).hexdigest()[:32]}"
    try:
        from app.core.redis import redis_client

        redis = await redis_client()
        claimed = await redis.set(key, "1", nx=True, ex=REPEAT_TTL_SECONDS)
    except Exception:
        logger.warning("OpenAEV %s occurrence not claimed (delivered)", event, exc_info=True)
        return False, None
    return (False, key) if claimed else (True, None)


def _field(body: Any, field: str) -> Any:
    """The value of a dotted *field* of an OpenAEV read, ``None`` when a level is missing."""
    value = body
    for part in field.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


async def release_occurrence(claim: str | None) -> None:
    """Give back an occurrence *claim* whose delivery started no run. Never raises."""
    if not claim:
        return
    try:
        from app.core.redis import redis_client

        redis = await redis_client()
        await redis.delete(claim)
    except Exception:
        logger.warning("OpenAEV occurrence claim %s not released", claim, exc_info=True)


def references(case: CtemCase, issues: list[CtemCaseIssue], resource_id: str, scenario_id: str | None = None) -> bool:
    """Whether *case* waits on the OpenAEV object *resource_id* (a validation reference or a member).

    *scenario_id* (#4301): the scenario of a finished simulation; a ``scenario:<id>`` reference
    matches every simulation of that scenario (a recurring scan gets a new simulation id each run).
    """
    if not resource_id:
        return False
    scenario = f"scenario:{scenario_id}" if scenario_id else None
    for entry in case.validations or []:
        if not isinstance(entry, Mapping) or str(entry.get("provider") or "").lower() != PROVIDER:
            continue
        ref = str(entry.get("ref") or "")
        if resource_id in ref or (scenario is not None and ref == scenario):
            return True
    return any(i.source == PROVIDER and i.external_id == resource_id for i in issues)


def event_id(case: CtemCase, event: str, facts: Mapping[str, str]) -> str:
    """One platform event per case, OpenAEV object and occurrence (its message tells two updates apart).

    #4879: a delivery that knows its occurrence (an atomic test's end date) is keyed by it instead of
    its message, so the webhook and the platform's own read of the same run raise one event.
    """
    occurrence = facts.get("occurrence") or facts.get("message", "")
    marker = "\n".join((event, facts.get("resource_id", ""), occurrence))
    digest = hashlib.sha256(f"{CASE_VALIDATION_FINISHED}\n{case.id}\n{marker}".encode()).hexdigest()[:32]
    return f"ctem-case-{digest}"


#: #4879: the OpenAEV read of an atomic test (an inject run outside a simulation).
ATOMIC_TEST_PATH = "/api/atomic-testings/{id}"
#: #4879: the inject statuses of a finished run (OpenAEV ``ExecutionStatus.isClosed``; ``SUCCESS`` is the
#: legacy name of ``EXECUTED``, the two ``MAYBE_*`` are deprecated error statuses still stored).
CLOSED_INJECT_STATUSES: frozenset[str] = frozenset(
    {"EXECUTED", "PARTIAL", "ERROR", "SUCCESS", "MAYBE_PREVENTED", "MAYBE_PARTIAL_PREVENTED"}
)
#: #4879: how long a case moved by one run of an atomic test is remembered (a later move of that run is a no-op).
MOVED_TTL_SECONDS = REPEAT_TTL_SECONDS


def atomic_test_end(body: Any) -> tuple[str | None, str | None]:
    """#4879: ``(status, end date)`` of an atomic test read, each ``None`` when absent. Pure."""
    status = _field(body, "inject_status.status_name")
    end = _field(body, "inject_status.tracking_end_date")
    return (
        str(status).strip().upper() if isinstance(status, str) and status.strip() else None,
        end.strip() if isinstance(end, str) and end.strip() else None,
    )


async def read_atomic_test(integration_id: str, inject_id: str) -> Any:
    """#4879: the atomic test *inject_id* read in OpenAEV: its body, :data:`GONE` or ``None``. Never raises."""
    from urllib.parse import quote

    try:
        return await _read_object(integration_id, ATOMIC_TEST_PATH.format(id=quote(inject_id, safe="")))
    except Exception:
        logger.warning("OpenAEV atomic test %s not read", inject_id, exc_info=True)
        return None


async def first_move(case_id: Any, resource_id: str, occurrence: str) -> bool:
    """#4879: claim the move of *case_id* by one run (*occurrence*) of *resource_id*; ``False`` when already moved.

    The webhook and the platform's own read (``ctem_atomic_test_watch``) both claim it, so the
    second of the two writes no second history entry and raises no second event. Fails open.
    """
    marker = "\n".join((str(case_id), resource_id, occurrence))
    key = f"ctem:atomic-test-moved:{hashlib.sha256(marker.encode()).hexdigest()[:32]}"
    try:
        from app.core.redis import redis_client

        redis = await redis_client()
        return bool(await redis.set(key, "1", nx=True, ex=MOVED_TTL_SECONDS))
    except Exception:
        logger.warning("OpenAEV atomic test move of case %s not claimed (moved)", case_id, exc_info=True)
        return True


async def matching_cases(db: AsyncSession, resource_id: str, scenario_id: str | None = None) -> list[CtemCase]:
    """The cases that wait on *resource_id* (or on *scenario_id*, the scenario it ran), newest first."""
    cases = (
        (
            await db.execute(
                select(CtemCase)
                # A demo copy gone live (#3528) takes its own validation results back, as in production.
                .where(CtemCase.state.in_(WAITING_STATES), CtemCase.demo.is_(False) | CtemCase.demo_live.is_(True))
                .order_by(CtemCase.updated_at.desc())
                .limit(SCAN_LIMIT)
            )
        )
        .scalars()
        .all()
    )
    if not cases:
        return []
    ids = [c.id for c in cases]
    members = (
        (
            await db.execute(
                select(CtemCaseIssue).where(
                    CtemCaseIssue.case_id.in_(ids),
                    CtemCaseIssue.source == PROVIDER,
                    CtemCaseIssue.external_id == resource_id,
                )
            )
        )
        .scalars()
        .all()
    )
    by_case: dict[Any, list[CtemCaseIssue]] = {}
    for member in members:
        by_case.setdefault(member.case_id, []).append(member)
    return [c for c in cases if references(c, by_case.get(c.id, []), resource_id, scenario_id)]


async def simulation_scenario(integration_id: str | None, simulation_id: str) -> str | None:
    """The scenario a simulation (exercise) belongs to (#4301), ``None`` when unread. Never raises."""
    if not integration_id or not simulation_id:
        return None
    from urllib.parse import quote

    try:
        body = await _read_object(integration_id, f"/api/exercises/{quote(simulation_id, safe='')}")
    except Exception:
        logger.warning("OpenAEV simulation %s not read for its scenario", simulation_id, exc_info=True)
        return None
    if not isinstance(body, dict):
        return None
    scenario = body.get("exercise_scenario")
    if isinstance(scenario, Mapping):
        scenario = scenario.get("scenario_id")
    return str(scenario).strip() or None if scenario else None


async def route(
    db: AsyncSession,
    event: str,
    payload: Mapping[str, Any],
    *,
    now: datetime | None = None,
    demo_ids: set[str] | None = None,
    integration_id: str | None = None,
) -> list[tuple[str, dict[str, Any], str]]:
    """Write the history entries of a delivery; the platform events to raise after the commit.

    ``demo_ids`` collects the ids of the live demo copies (#3528) the delivery moved: their
    frames go to administrators alone, as the copies themselves. ``integration_id`` (#4301):
    the delivering OpenAEV integration, read for the scenario of a finished simulation so the
    cases planned on that scenario (``scenario:<id>``) move on each of its runs.
    """
    from app.services.ctem_case_loop import case_data
    from app.services.ctem_cases import SYSTEM_ACTOR

    if event not in CASE_EVENT_KEYS:
        return []
    facts = delivered(payload)
    resource_id = facts.get("resource_id", "")
    if not resource_id:
        return []
    now = now or datetime.now(UTC)
    out: list[tuple[str, dict[str, Any], str]] = []
    # #3620: the window its launch declared, so the listener closes what it opened.
    window = await read_window(resource_id) if event == "simulation_finished" else None
    closed = finish_data(window, now) if window else {}
    scenario_id = await simulation_scenario(integration_id, resource_id) if event == "simulation_finished" else None
    if event == "atomic_test_finished" and not facts.get("occurrence") and integration_id:
        # #4879: the run's end date keys the event, so the webhook and the platform's read raise one.
        _status, end = atomic_test_end(await read_atomic_test(integration_id, resource_id))
        if end:
            facts["occurrence"] = end
    occurrence = facts.get("occurrence") if event == "atomic_test_finished" else None
    for case in await matching_cases(db, resource_id, scenario_id):
        if occurrence and not await first_move(case.id, resource_id, occurrence):
            continue
        if demo_ids is not None and getattr(case, "demo", False):
            demo_ids.add(str(case.id))
        db.add(
            CtemCaseEvent(
                case_id=case.id,
                actor=SYSTEM_ACTOR,
                kind=HISTORY_KIND,
                at=now,
                to_value=event[:300],
                evidence=f"{PROVIDER}:{resource_id}"[:300],
                reason=(facts.get("message") or None),
            )
        )
        openaev = {
            "event": event,
            "resource_type": facts.get("resource_type"),
            "resource_id": resource_id,
            "scenario_id": scenario_id,
            "platform_url": facts.get("platform_url"),
        }
        data = {**case_data(case), "openaev": {k: v for k, v in openaev.items() if v}, **closed}
        out.append((CASE_VALIDATION_FINISHED, data, event_id(case, event, facts)))
    if window and not out:
        # A caseless launch (#3620) declared its window: its close is raised too.
        openaev = {"event": event, "resource_type": facts.get("resource_type"), "resource_id": resource_id}
        data = {**caseless_data(window), "openaev": {k: v for k, v in openaev.items() if v}, **closed}
        out.append((CASE_VALIDATION_FINISHED, data, f"ctem-window-{resource_id}-finished"))
    return out


def case_frames(
    pending: list[tuple[str, dict[str, Any], str]], at: datetime, admins_only: set[str] | None = None
) -> list[dict[str, str]]:
    """One ``ctem_case_update`` frame per case a delivery moved (CTEM-15-UI, #956): ids and states only.

    A case in ``admins_only`` (a live demo copy, #3528) gets the administrators-only marker.
    """
    from app.services.ctem_loop_stream import ADMINS_ONLY, case_frame

    frames: list[dict[str, str]] = []
    seen: set[str] = set()
    for _name, data, _eid in pending:
        case_id = str(data.get("case_id") or "")
        if not case_id or case_id in seen:
            continue
        seen.add(case_id)
        frame = case_frame(case_id, str(data.get("state") or ""), HISTORY_KIND, at.isoformat())
        if admins_only and case_id in admins_only:
            frame[ADMINS_ONLY] = "1"
        frames.append(frame)
    return frames


async def note_finding_state(event: str, finding_id: str, integration_id: str) -> None:
    """#6858: close or reopen the finding a verified delivery says changed, on what OpenAEV reads of it now.

    Never raises. One that cannot be read keeps its state: the hourly check (``exposure_finding_states``) reads it again.
    """
    from urllib.parse import quote

    from app.integrations.providers.openaev._common import parse_finding
    from app.services.ctem_signal_listeners import end_at_source, reopen_at_source

    if not finding_id:
        return
    try:
        body = await _read_object(integration_id, f"/api/findings/{quote(finding_id, safe='')}")
    except Exception:
        logger.warning("OpenAEV finding %s not read for its state", finding_id, exc_info=True)
        return
    if body is GONE:
        if event == "finding_deleted":
            await end_at_source(PROVIDER, finding_id, state="deleted", integration_id=integration_id)
        return
    finding = parse_finding(body) if isinstance(body, dict) else None
    if finding is None or finding.id != finding_id:
        return
    if finding.closed:
        await end_at_source(PROVIDER, finding_id, integration_id=integration_id)
    elif finding.status == "OPEN":
        await reopen_at_source(PROVIDER, finding_id, integration_id=integration_id)


async def note_event(
    event: str, payload: Mapping[str, Any], *, verified: bool, integration_id: str | None = None
) -> int:
    """Move the cases an OpenAEV delivery is about; never raises. How many case events were raised.

    XTM One mode only, and only for a delivery verified against the
    integration's webhook secret (a forged delivery never moves a case).
    """
    from app.core.config import settings

    if not verified or settings.is_copilot_like or event not in CASE_EVENT_KEYS:
        return 0
    from app.core.database import async_session
    from app.services import ctem_exposure_hold
    from app.services.ctem_loop_stream import publish_case_updates
    from app.services.platform_events import publish

    if integration_id and event in ("finding_updated", "finding_deleted"):
        await note_finding_state(event, delivered(payload).get("resource_id", ""), integration_id)
    # #6698: a held signal has no case, so a finished scan is noted on it apart from the cases below.
    await ctem_exposure_hold.note_finished_scan(event, payload, integration_id=integration_id)
    try:
        now = datetime.now(UTC)
        demo_ids: set[str] = set()
        async with async_session() as db:
            pending = await route(db, event, payload, now=now, demo_ids=demo_ids, integration_id=integration_id)
            if not pending:
                return 0
            await db.commit()
        # The case page, the board and Act now re-read at once (live, no poll).
        await publish_case_updates(case_frames(pending, now, demo_ids))
        from app.services.ctem_case_routing import stamp_owners

        # Exactly one fleet hears each case event: its owner (#1390).
        await stamp_owners(data for _name, data, _eid in pending)
        raised = 0
        for name, data, eid in pending:
            if await publish(name, data, event_id=eid):
                raised += 1
        return raised
    except Exception:
        logger.warning("CTEM cases not moved by an OpenAEV %s delivery", event, exc_info=True)
        return 0
