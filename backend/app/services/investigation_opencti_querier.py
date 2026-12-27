# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The `opencti` investigation source: what the platform already knows, read as the caller.

The adapter of that kind (``investigation_packs.KNOWLEDGE_KINDS``), named by its
product's id: ``make_querier`` is what ``investigation_queriers`` calls. The
registered OpenCTI's company-managed integration holds no secret, a per-user
token is minted for each step, so a run reads exactly what its user may read there.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from app.core.utils import format_exception_message, safe_uuid
from app.services.investigation_opencti import PRODUCT, known_label
from app.services.investigation_orchestrator import Evidence, SourceOutcome, SourceQuerier
from app.services.investigation_packs import SourceDefinition, ascii_host, classify_subject, host_spellings
from app.services.investigation_queriers import _passage, _third_party_detail

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OpenCTIAccess:
    """Where to ask the caller's OpenCTI, and where a person opens what it holds."""

    base_url: str
    public_url: str
    headers: dict[str, str]


OpenCTIAccessLoader = Callable[[Any], Awaitable["OpenCTIAccess | None"]]
OpenCTIRunner = Callable[["OpenCTIAccess", str, dict], Awaitable[tuple[dict, "str | None"]]]


async def load_opencti_access(user_id) -> OpenCTIAccess | None:
    """The caller's OpenCTI access, or None (no caller, none registered, none visible).

    Re-checked at QUERY time through the query the pack was built with
    (`only_registered`: the registered, ``platform_managed``
    integration only), and on its own short session so a failed read fails
    this step only. `_get_token` mints the caller's own JWT for it: that row
    stores no token, so nothing anyone else holds is ever lent.
    """
    from app.api.v1.helpers import get_user_group_ids, user_visible_query
    from app.core.database import async_session
    from app.models.integration import Integration
    from app.services.integration_tools import _get_token, get_integration_public_url
    from app.services.investigation_pack_resolver import only_registered

    uid = safe_uuid(str(user_id)) if user_id else None
    if uid is None:
        return None
    async with async_session() as session:
        group_ids = await get_user_group_ids(session, uid)
        query = only_registered(user_visible_query(Integration, uid, group_ids), PRODUCT)
        integ = (await session.execute(query)).scalars().first()
        if integ is None:
            return None
        try:
            token = await _get_token(session, str(integ.id), PRODUCT, user_id=str(uid), integ=integ)
        except Exception as exc:
            logger.warning("OpenCTI token for the investigation failed: %s", format_exception_message(exc))
            return None
        public = get_integration_public_url(integ)
    if not token or "||" not in token:
        return None
    base_url, _, api_token = token.partition("||")
    base_url = base_url.rstrip("/")
    if not base_url or not api_token:
        return None
    return OpenCTIAccess(
        base_url=base_url,
        public_url=(public or base_url).rstrip("/"),
        headers={"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"},
    )


async def run_opencti_query(access: OpenCTIAccess, query: str, variables: dict) -> tuple[dict, str | None]:
    """One GraphQL call through the provider's client (token re-mints included)."""
    from app.integrations.providers.opencti._common import _client, _graphql

    return await _graphql(_client(access.headers), access.base_url, access.headers, query, variables)


#: Observables by value, with the containers that hold them and the campaigns /
#: intrusion sets they are tied to: the three things "is it known?" means.
OPENCTI_OBSERVABLES_QUERY = """
query InvestigationObservables($values: [Any!]!, $first: Int!) {
  stixCyberObservables(first: $first, filters: {mode: and, filters: [{key: "value", values: $values}], filterGroups: []}) {
    edges { node {
      id entity_type observable_value x_opencti_score
      objectLabel { value }
      containers(first: 5) { edges { node {
        id entity_type
        ... on Report { name published objects(first: 3, types: ["Intrusion-Set"]) { edges { node { ... on IntrusionSet { id name } } } } }
        ... on Grouping { name }
        ... on CaseIncident { name }
      } } }
    } }
  }
}
"""

#: The campaigns and intrusion sets an observable is tied to.
OPENCTI_THREATS_QUERY = """
query InvestigationThreats($ids: [String!]!) {
  stixCoreRelationships(first: 100, fromId: $ids, toTypes: ["Campaign", "Intrusion-Set", "Threat-Actor-Group"]) {
    edges { node {
      relationship_type
      from { ... on StixCyberObservable { id } }
      to { ... on Campaign { id name entity_type } ... on IntrusionSet { id name entity_type } ... on ThreatActorGroup { id name entity_type } }
    } }
  }
}
"""

#: A name (a campaign, an actor): the threats OpenCTI holds under it.
OPENCTI_THREAT_BY_NAME_QUERY = """
query InvestigationThreatByName($search: String!) {
  stixDomainObjects(first: 5, search: $search, types: ["Intrusion-Set", "Campaign", "Threat-Actor-Group"]) {
    edges { node {
      id entity_type
      ... on IntrusionSet { name description }
      ... on Campaign { name description }
      ... on ThreatActorGroup { name description }
      reports(first: 3) { edges { node { id name published } } }
    } }
  }
}
"""

_OBSERVABLE_SUBJECTS = frozenset({"domain", "url", "ip"})


def _opencti_link(access: OpenCTIAccess, entity_id: str) -> str:
    return f"{access.public_url}/dashboard/id/{entity_id}"


def opencti_observable_quote(node: dict, reports: Sequence[dict], threats: Sequence[dict]) -> str:
    """The citable record of one observable OpenCTI holds, every value copied from it."""
    value = str(node.get("observable_value") or "")
    sentence = f"OpenCTI already holds the {node.get('entity_type') or 'observable'} {value}"
    facts = []
    if isinstance(node.get("x_opencti_score"), int):
        facts.append(f"score {node['x_opencti_score']}")
    labels = [
        str(lab.get("value")) for lab in node.get("objectLabel") or [] if isinstance(lab, dict) and lab.get("value")
    ]
    if labels:
        facts.append("labels " + ", ".join(labels))
    if facts:
        sentence += " (" + "; ".join(facts) + ")"
    if reports:
        named = []
        for report in reports:
            item = f'"{report["name"]}"'
            if report.get("published"):
                item += f" (published {str(report['published'])[:10]})"
            named.append(item)
        sentence += ", in " + ", ".join(named)
    if threats:
        sentence += ", tied to " + ", ".join(f'the {t["type"]} "{t["name"]}"' for t in threats)
    return _passage(sentence + ".")


def make_querier(
    *,
    user_id=None,
    access_loader: OpenCTIAccessLoader | None = None,
    runner: OpenCTIRunner | None = None,
) -> SourceQuerier:
    """What the caller's OpenCTI already knows about a subject.

    For an indicator (a domain, a URL's host, an IP) or a list of them (a
    pivot's co-hosted sites): one finding per value OpenCTI holds, cited with
    the containers holding it and the campaigns or intrusion sets it is tied
    to, linked to the entity in OpenCTI; the values it does not hold are
    listed too, because "new to the platform" is the finding an analyst acts
    on. For a name: the threats OpenCTI holds under it. Never a verdict.

    ``access_loader`` and ``runner`` are injected so the mapping is testable
    without a database or an OpenCTI.
    """
    load_access = access_loader or load_opencti_access
    run = runner or run_opencti_query

    async def _query(source: SourceDefinition, subject_value: str, _asked: str) -> SourceOutcome:
        access = await load_access(user_id)
        if access is None:
            return SourceOutcome(
                error_type="not_found",
                detail="no OpenCTI registered with this platform is available to you",
                detail_code="source.opencti_unavailable",
                detail_params={},
            )
        values = [v.strip().lower() for v in source.values_to_look_up(subject_value) if v.strip()]
        if not source.lookup_values and classify_subject(values[0] if values else "") not in _OBSERVABLE_SUBJECTS:
            return await _query_by_name(access, subject_value.strip())

        # A name may be held under either of its spellings (an Armenian-script
        # site as typed or as its A-labels): every one is asked, and a site is
        # known when any of them is.
        asked = list(dict.fromkeys(form for value in values for form in host_spellings(value)))
        data, err = await run(access, OPENCTI_OBSERVABLES_QUERY, {"values": asked, "first": max(len(asked) * 2, 10)})
        if err:
            return SourceOutcome(error_type="invalid_response", detail=_third_party_detail(err))
        nodes = [
            edge["node"]
            for edge in ((data.get("stixCyberObservables") or {}).get("edges") or [])
            if isinstance(edge, dict) and isinstance(edge.get("node"), dict)
        ]
        threats_by_observable: dict[str, list[dict]] = {}
        if nodes:
            rel_data, rel_err = await run(access, OPENCTI_THREATS_QUERY, {"ids": [n["id"] for n in nodes]})
            if not rel_err:
                for edge in (rel_data.get("stixCoreRelationships") or {}).get("edges") or []:
                    node = (edge or {}).get("node") or {}
                    origin = ((node.get("from") or {}).get("id")) or ""
                    target = node.get("to") or {}
                    if origin and target.get("name"):
                        kind = "campaign" if target.get("entity_type") == "Campaign" else "intrusion set"
                        if target.get("entity_type") == "Threat-Actor-Group":
                            kind = "threat actor"
                        entry = {"id": target.get("id"), "name": target["name"], "type": kind}
                        if entry not in threats_by_observable.setdefault(origin, []):
                            threats_by_observable[origin].append(entry)

        evidence: list[Evidence] = []
        known: list[str] = []
        known_sites: set[str] = set()
        seen_reports: dict[str, dict] = {}
        for node in nodes:
            value = str(node.get("observable_value") or "").lower()
            if not value or ascii_host(value).lower() in known_sites:
                continue
            known.append(value)
            known_sites.add(ascii_host(value).lower())
            reports = []
            threats = list(threats_by_observable.get(node["id"], []))
            for c_edge in (node.get("containers") or {}).get("edges") or []:
                container = (c_edge or {}).get("node") or {}
                if not container.get("name"):
                    continue
                reports.append(container)
                seen_reports.setdefault(container["id"], container)
                for o_edge in (container.get("objects") or {}).get("edges") or []:
                    target = (o_edge or {}).get("node") or {}
                    entry = {"id": target.get("id"), "name": target.get("name"), "type": "intrusion set"}
                    if entry["name"] and entry not in threats:
                        threats.append(entry)
            evidence.append(
                Evidence(
                    kind="url",
                    label=known_label(value),
                    href=_opencti_link(access, node["id"]),
                    quote=opencti_observable_quote(node, reports, threats),
                )
            )
        for report in seen_reports.values():
            evidence.append(
                Evidence(
                    kind="url",
                    label=f"OpenCTI {report.get('entity_type', 'container')}: {report['name']}",
                    href=_opencti_link(access, report["id"]),
                )
            )
        unknown = [v for v in values if ascii_host(v).lower() not in known_sites]
        if unknown:
            shown = ", ".join(unknown[:12]) + (f" and {len(unknown) - 12} more" if len(unknown) > 12 else "")
            evidence.append(
                Evidence(
                    kind="tool_result",
                    label=f"Not in OpenCTI yet: {shown}",
                    quote=_passage(f"OpenCTI holds nothing for {', '.join(unknown)}."),
                )
            )
        if not known:
            return SourceOutcome(
                evidence=tuple(evidence),
                detail_code="source.opencti_none_known",
                detail_params={"checked": len(values)},
                detail=f"none of the {len(values)} value(s) is in OpenCTI yet",
            )
        return SourceOutcome(
            findings_count=len(known),
            evidence=tuple(evidence),
            detail_code="source.opencti_known",
            detail_params={"known": len(known), "checked": len(values)},
            detail=f"{len(known)} of {len(values)} value(s) already in OpenCTI",
        )

    async def _query_by_name(access: OpenCTIAccess, name: str) -> SourceOutcome:
        data, err = await run(access, OPENCTI_THREAT_BY_NAME_QUERY, {"search": name})
        if err:
            return SourceOutcome(error_type="invalid_response", detail=_third_party_detail(err))
        evidence: list[Evidence] = []
        for edge in (data.get("stixDomainObjects") or {}).get("edges") or []:
            node = (edge or {}).get("node") or {}
            if not node.get("name"):
                continue
            reports = [(r or {}).get("node") or {} for r in (node.get("reports") or {}).get("edges") or []]
            sentence = f'OpenCTI holds the {node.get("entity_type", "entity")} "{node["name"]}"'
            named = [f'"{r["name"]}"' for r in reports if r.get("name")]
            if named:
                sentence += ", described in " + ", ".join(named)
            evidence.append(
                Evidence(
                    kind="url",
                    label=f"{node['name']} - {node.get('entity_type')} in OpenCTI",
                    href=_opencti_link(access, node["id"]),
                    quote=_passage(sentence + "."),
                )
            )
        if not evidence:
            return SourceOutcome(
                detail_code="source.opencti_none_known",
                detail_params={"checked": 1},
                detail="nothing by that name is in OpenCTI yet",
            )
        return SourceOutcome(
            findings_count=len(evidence),
            evidence=tuple(evidence),
            detail_code="source.opencti_known",
            detail_params={"known": len(evidence), "checked": 1},
            detail=f"{len(evidence)} matching threat(s) in OpenCTI",
        )

    return _query
