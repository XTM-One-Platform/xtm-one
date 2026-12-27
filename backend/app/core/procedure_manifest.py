# SPDX-License-Identifier: Apache-2.0

"""The procedure manifest a connected platform registers: the procedures it serves, with their inputs.

A registration may carry it (``PlatformRegistration.procedure_manifest_fingerprint``, then the document
itself once): the list of the procedures the platform serves, each with its type and its input as a JSON
Schema, and a fingerprint of the whole. This module reads the document, whichever product sent it, and
knows no procedure of any: what the tools of a product do with it stays in that product's provider.

A document is kept reduced (:func:`reduce_schema`): the shape of an input, never the value constraints
the platform refuses loudly itself. Pure: no database, no network.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

logger = logging.getLogger(__name__)

#: The layout of the document this module reads.
FORMAT_VERSION = 1
# A document is a few hundred KB; past this it is not a manifest worth reading.
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
_MAX_PROCEDURES = 5_000
_MAX_SCHEMA_DEPTH = 64
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
#: The procedure types XTM One calls; an entry of any other type (a tRPC ``subscription``) is skipped.
CALLED_TYPES = ("query", "mutation")

#: The keywords of an input schema the input check gives a meaning to or ignores on purpose
#: (``enum`` and ``propertyNames`` constrain a value, not the keys).
UNDERSTOOD_KEYWORDS = frozenset(
    {
        "type",
        "properties",
        "required",
        "items",
        "anyOf",
        "oneOf",
        "allOf",
        "additionalProperties",
        "propertyNames",
        "const",
        "enum",
        "$ref",
        "$defs",
    }
)
#: What :func:`reduce_schema` removes: constraints on a value, which the platform refuses loudly, and annotations.
#: Everything else stays, so a keyword that opens a schema up later is never lost to an allow-list.
VALUE_KEYWORDS = frozenset(
    {
        "pattern",
        "format",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "multipleOf",
        "default",
        "description",
        "title",
        "examples",
        "uniqueItems",
        "$schema",
        "$comment",
    }
)
# Keywords whose value maps a name to a schema: the names are data, not keywords.
_SCHEMA_MAPS = ("properties", "$defs")
_SCHEMA_LISTS = ("anyOf", "oneOf", "allOf")
_SCHEMA_SINGLES = ("items", "additionalProperties", "propertyNames")


def reduce_schema(schema: Any, unread: set[str] | None = None, _depth: int = 0) -> Any:
    """*schema* without its value constraints, recursively; the names under ``properties`` and ``$defs`` stay.

    A keyword that is neither removed nor read by the input check is added to *unread* when given.
    """
    if not isinstance(schema, dict):
        return schema
    if _depth > _MAX_SCHEMA_DEPTH:
        raise ValueError("input schema nested too deeply")
    reduced: dict[str, Any] = {}
    for keyword, value in schema.items():
        if keyword in VALUE_KEYWORDS:
            continue
        if unread is not None and keyword not in UNDERSTOOD_KEYWORDS:
            unread.add(keyword)
        if keyword in _SCHEMA_MAPS and isinstance(value, dict):
            reduced[keyword] = {name: reduce_schema(child, unread, _depth + 1) for name, child in value.items()}
        elif keyword in _SCHEMA_LISTS and isinstance(value, list):
            reduced[keyword] = [reduce_schema(branch, unread, _depth + 1) for branch in value]
        elif keyword in _SCHEMA_SINGLES:
            reduced[keyword] = reduce_schema(value, unread, _depth + 1)
        else:
            reduced[keyword] = value
    return reduced


@dataclass(frozen=True)
class Manifest:
    """The procedures one platform serves."""

    #: The platform's own fingerprint of the document (sha256 hex); ``None`` when it sent none that reads as one.
    fingerprint: str | None
    #: ``path -> {"type": "query" | "mutation", "input": <reduced JSON Schema> | None}``
    procedures: Mapping[str, Mapping[str, Any]]

    def serves(self, procedure: str) -> bool:
        return procedure in self.procedures


def parse_manifest(document: object) -> Manifest | None:
    """The :class:`Manifest` a document holds, ``None`` when it is not a readable one.

    Format 1: ``formatVersion``, then ``procedures``, a list of ``{path, type, input}``. One entry that
    does not read rejects the document: a procedure dropped from it would hide tools the instance serves.
    An entry of a type XTM One never calls (a ``subscription``, or a type a later release adds) reads and
    is skipped, its path logged once: it serves no tool, so it must not cost the instance its manifest.
    A document with no query or mutation left is no manifest.
    Each input is reduced (:func:`reduce_schema`); the keywords the input check does not read are logged once.
    """
    if not isinstance(document, dict):
        return None
    version = document.get("formatVersion")
    if isinstance(version, bool) or version != FORMAT_VERSION:
        return None
    entries = document.get("procedures")
    if not isinstance(entries, list) or not entries or len(entries) > _MAX_PROCEDURES:
        return None
    procedures: dict[str, Mapping[str, Any]] = {}
    skipped: dict[str, str] = {}
    unread: set[str] = set()
    try:
        for entry in entries:
            if not isinstance(entry, dict):
                return None
            path, kind, schema = entry.get("path"), entry.get("type"), entry.get("input")
            if not isinstance(path, str) or not path or path in procedures or path in skipped:
                return None
            if not isinstance(kind, str) or not kind:
                return None
            if schema is not None and not isinstance(schema, dict):
                return None
            if kind not in CALLED_TYPES:
                skipped[path] = kind
                continue
            procedures[path] = MappingProxyType({"type": kind, "input": reduce_schema(schema, unread)})
    except ValueError:
        return None
    if skipped:
        _log_skipped(skipped)
    if not procedures:
        return None
    if unread:
        logger.info("Procedure manifest: keywords the input check does not read: %s", ", ".join(sorted(unread)))
    fingerprint = document.get("fingerprint")
    return Manifest(
        valid_fingerprint(fingerprint),
        MappingProxyType(procedures),
    )


def _log_skipped(skipped: Mapping[str, str]) -> None:
    logger.info(
        "Procedure manifest: procedures of a type XTM One does not call, skipped: %s",
        ", ".join(f"{path} ({kind})" for path, kind in sorted(skipped.items())),
    )


def valid_fingerprint(value: object) -> str | None:
    """*value* when it reads as a fingerprint (sha256, lower-case hex), else ``None``."""
    return value if isinstance(value, str) and _FINGERPRINT.fullmatch(value) else None


def parse_registered_manifest(document: object, fingerprint: str) -> Manifest | None:
    """The :class:`Manifest` a registration carried, ``None`` when it is not one to keep.

    *fingerprint* is the one the registration reported. A document larger than :data:`MAX_MANIFEST_BYTES`,
    one carrying a fingerprint of its own that is not *fingerprint*, and one :func:`parse_manifest` cannot
    read are refused; the manifest returned carries *fingerprint*.
    """
    if not isinstance(document, dict):
        return None
    own = document.get("fingerprint")
    if own is not None and own != fingerprint:
        return None
    try:
        if len(json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > MAX_MANIFEST_BYTES:
            return None
    except (TypeError, ValueError):
        return None
    manifest = parse_manifest(document)
    return None if manifest is None else Manifest(fingerprint, manifest.procedures)


def stored_manifest(fingerprint: str, procedures: object) -> Manifest | None:
    """The :class:`Manifest` a registration stored: *procedures* as :func:`parse_registered_manifest` kept them.

    ``None`` when what was stored does not read as ``path -> {type, input}``. An entry of a type XTM One
    never calls is skipped as :func:`parse_manifest` skips it; nothing left to call is no manifest.
    """
    if not isinstance(procedures, dict) or not procedures:
        return None
    kept: dict[str, Mapping[str, Any]] = {}
    skipped: dict[str, str] = {}
    for path, entry in procedures.items():
        if not isinstance(entry, dict):
            return None
        kind = entry.get("type")
        if not isinstance(kind, str) or not kind:
            return None
        if kind not in CALLED_TYPES:
            skipped[str(path)] = kind
            continue
        kept[path] = MappingProxyType({"type": kind, "input": entry.get("input")})
    if skipped:
        _log_skipped(skipped)
    if not kept:
        return None
    return Manifest(fingerprint, MappingProxyType(kept))
