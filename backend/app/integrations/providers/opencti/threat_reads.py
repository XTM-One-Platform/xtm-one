# SPDX-License-Identifier: Apache-2.0

"""The Software OpenCTI relates to a threat, by ``targets`` and ``uses`` or through the CVEs it targets (#2523)."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.integrations.providers.opencti import _common, cve_reads

logger = logging.getLogger(__name__)

#: Most targeted vulnerabilities followed to their software.
MAX_VULNERABILITIES = 50

#: Most software names answered for one threat.
MAX_SOFTWARE = 200

_OCTI_THREAT_TARGETS = """
query CtemGateThreatSoftware($from: [String], $first: Int) {
  stixCoreRelationships(
    fromId: $from
    relationship_type: ["targets", "uses"]
    toTypes: ["Software", "Vulnerability"]
    first: $first
  ) {
    edges { node { to { ... on Software { name cpe } ... on Vulnerability { vulnerability_id: id } } } }
  }
}
"""
# The Vulnerability fragment reads its id under an alias and never ``name``: sibling inline
# fragments that share a response key with different nullability (``name`` is ``String!`` on
# one type and ``String`` on the other) fail OpenCTI's validation (GRAPHQL_VALIDATION_FAILED, #2523).


def _targets(relations: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """The Software nodes (as ``{"from": node}`` for :func:`software_names`) and the Vulnerability ids (pure)."""
    software: list[dict[str, Any]] = []
    vulns: list[str] = []
    for rel in relations:
        node = (rel or {}).get("to") or {}
        if node.get("vulnerability_id"):
            vid = str(node["vulnerability_id"])
            if vid not in vulns:
                vulns.append(vid)
        elif node.get("name") or node.get("cpe"):
            software.append({"from": node})
    return software, vulns


async def read_threat_software(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], threat_id: str
) -> list[str] | None:
    """The software OpenCTI relates to *threat_id* (``targets`` / ``uses``, then the targeted CVEs' ``has``).

    ``None`` when OpenCTI fails on the first read; a failure on the vulnerability
    follow-up keeps the software already read.
    """
    data, err = await _common._graphql(
        client, base_url, headers, _OCTI_THREAT_TARGETS, {"from": [threat_id], "first": cve_reads.MAX_RELATIONS}
    )
    if err:
        logger.info("CTEM scope gate: OpenCTI threat lookup unavailable: %s", err)
        return None
    relations = [
        (e or {}).get("node") or {} for e in ((data or {}).get("stixCoreRelationships") or {}).get("edges") or []
    ]
    software, vulns = _targets(relations)
    found = cve_reads.software_names(software)
    if vulns:
        data, err = await _common._graphql(
            client,
            base_url,
            headers,
            cve_reads._OCTI_CVE_SOFTWARE,
            {"to": vulns[:MAX_VULNERABILITIES], "first": cve_reads.MAX_RELATIONS},
        )
        if err:
            logger.info("CTEM scope gate: OpenCTI targeted vulnerability software unavailable: %s", err)
        else:
            more = [
                (e or {}).get("node") or {}
                for e in ((data or {}).get("stixCoreRelationships") or {}).get("edges") or []
            ]
            found += [name for name in cve_reads.software_names(more) if name not in found]
    return found[:MAX_SOFTWARE]
