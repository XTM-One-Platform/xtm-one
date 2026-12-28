# SPDX-License-Identifier: Apache-2.0

"""The certificates and managed keys of the Wiz Security Graph, read once a day as components (#3976)."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from app.services.ctem_crypto_inventory import (
    CERTIFICATE,
    KEY,
    QV_NO,
    CryptoComponent,
    _first,
    _int,
    _text,
    component,
    obj,
    quantum_vulnerability,
    unique,
)

if TYPE_CHECKING:
    from app.services.ctem_crypto_sync import CryptoRead

logger = logging.getLogger(__name__)

_WIZ_PAGE = 500

#: Wiz graph entity types that state cryptography: certificates (TLS, ACM, Key Vault) and managed keys (KMS).
WIZ_CERTIFICATE_TYPES = frozenset({"CERTIFICATE"})
WIZ_KEY_TYPES = frozenset({"ENCRYPTION_KEY"})
WIZ_CRYPTO_TYPES: tuple[str, ...] = (*sorted(WIZ_CERTIFICATE_TYPES), *sorted(WIZ_KEY_TYPES))


def _key_spec_size(spec: str) -> int:
    """``2048`` for ``RSA_2048``, ``256`` for ``ECC_NIST_P256`` (0 when the spec states none)."""
    found = re.search(r"(\d{3,5})\s*$", spec)
    return int(found.group(1)) if found else 0


def from_wiz(entity: Any) -> list[CryptoComponent]:
    """The component one Wiz graph entity of a crypto type states (pure).

    ``CERTIFICATE`` and ``ENCRYPTION_KEY`` are not inventory rows (they are outside
    ``organization_context_wiz.ENTITY_TAXONOMY``, so no row carries their ``cloud_resource_id``). The
    asset ref is the entity's own key, as ``organization_context_wiz.resource_key`` writes it: the
    cloud's id (``providerUniqueId`` or ``externalId``, case kept) else ``wiz:<graph id>``, never its
    name. The join to an inventory asset is made when the components are stored: the resource the
    entity is attached to when Wiz states one, else, for a certificate, its domain names
    (``certificate``) matched against the asset names. An entity with neither an id nor a graph id
    gives nothing. A certificate reads its key and signature algorithms; a managed key reads its key
    spec (``RSA_2048``, ``ECC_NIST_P256``, ``SYMMETRIC_DEFAULT``), a symmetric spec being ``no``.
    """
    from app.services.inventory.connectors.wiz import resource_key

    entity = obj(entity)
    entity_type = str(entity.get("type") or "").upper()
    props = obj(entity.get("properties"))
    name = _text(entity.get("name"), 300) or _first(props, "name")
    if entity_type not in WIZ_CRYPTO_TYPES:
        return []
    if not (_first(props, "providerUniqueId", "externalId") or _text(entity.get("id"))):
        return []
    ref = resource_key(entity)
    region = _first(props, "region")
    if entity_type in WIZ_CERTIFICATE_TYPES:
        key_algorithm = _first(props, "keyAlgorithm", "publicKeyAlgorithm", "keyType")
        signature = _first(props, "signatureAlgorithm")
        label = key_algorithm or signature
        if not label:
            return []
        subject = _first(props, "subject", "commonName", "domainName", "subjectAlternativeNames") or name
        return unique(
            [
                component(
                    "wiz",
                    ref,
                    CERTIFICATE,
                    label,
                    key_size=_int(_first(props, "keySize", "keyLength")),
                    certificate=subject,
                    location=region,
                    quantum_vulnerable=quantum_vulnerability(f"{key_algorithm} {signature}"),
                    keep_case=True,
                )
            ]
        )
    if entity_type in WIZ_KEY_TYPES:
        spec = _first(props, "keySpec", "keyType", "algorithm", "customerMasterKeySpec")
        if not spec:
            return []
        verdict = QV_NO if spec.upper().startswith(("SYMMETRIC", "HMAC", "AES")) else quantum_vulnerability(spec)
        size = _int(_first(props, "keySize")) or _key_spec_size(spec)
        return unique(
            [
                component(
                    "wiz", ref, KEY, spec, key_size=size, location=region, quantum_vulnerable=verdict, keep_case=True
                )
            ]
        )
    return []


WIZ_CRYPTO_QUERY = (
    "query XtmWizCrypto($query: GraphEntityQueryInput, $projectId: String!, $first: Int, $after: String) {\n"
    "  graphSearch(query: $query, projectId: $projectId, first: $first, after: $after) {\n"
    "    pageInfo { hasNextPage endCursor }\n"
    "    nodes { entities { id name type properties } }\n"
    "  }\n"
    "}"
)


def wiz_components(nodes: list[Any]) -> list[Any]:
    """The components of one ``graphSearch`` page of crypto entities (pure)."""
    out: list[Any] = []
    for node in nodes:
        entities = node.get("entities") if isinstance(node, dict) else None
        for entity in entities if isinstance(entities, list) else []:
            out.extend(from_wiz(entity))
    return unique(out)


async def read_wiz(token: str, *, client: Any = None) -> CryptoRead:
    """The certificates and managed keys of the Wiz Security Graph (``endpoint||client_id||secret``); never raises."""
    from app.services.ctem_crypto_sync import MAX_ENTITIES, CryptoRead
    from app.services.inventory.connectors.wiz import _Graph

    result = CryptoRead()
    read = 0
    try:
        async with _Graph(token, client) as graph:
            if not graph.configured():
                result.error = "Wiz: no credential"
                return result
            after: str | None = None
            while True:
                variables: dict[str, Any] = {
                    "query": {"type": list(WIZ_CRYPTO_TYPES), "select": True},
                    "projectId": "*",
                    "first": _WIZ_PAGE,
                }
                if after:
                    variables["after"] = after
                data, err = await graph.query(WIZ_CRYPTO_QUERY, variables)
                if err:
                    result.error = err
                    return result
                conn = data.get("graphSearch") or {}
                nodes = list(conn.get("nodes") or [])
                read += len(nodes)
                result.components.extend(wiz_components(nodes))
                page = conn.get("pageInfo") or {}
                after = page.get("endCursor") if page.get("hasNextPage") else None
                if not after:
                    break
                if read >= MAX_ENTITIES:
                    result.error = f"Wiz: crypto read cut at {MAX_ENTITIES} entities"
                    return result
        result.components = unique(result.components)
    except Exception as exc:  # reported, never guessed
        logger.warning("Wiz crypto read failed: %s", type(exc).__name__)
        result.error = f"Wiz: {type(exc).__name__}"
    return result
