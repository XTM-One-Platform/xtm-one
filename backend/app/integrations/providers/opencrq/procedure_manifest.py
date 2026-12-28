"""The procedure list a connected OpenCRQ serves about itself, and the tools it cannot serve.

XTM One commits no OpenCRQ input schema: the committed pin of OpenCRQ's procedures
(``tests/data/opencrq_trpc_procedures.json``) holds paths and types only, and each OpenCRQ instance
hands over what it accepts at runtime. That is its ``procedureManifest`` query: the procedure
list with each procedure's input as a JSON Schema, and a fingerprint of the whole, read by
``app/core/procedure_manifest.py``.

``tool_procedures.json`` maps each tool to the procedures its handler sends. A tool whose
procedures the connected instance does not all serve (:data:`OPTIONAL_PROCEDURES` aside) is withheld
from the model and refused by name (:func:`availability`, :func:`hidden_refusal`) instead of failing
on every call with a bare "no procedure".

The manifest is read once per tool build, at the first call of one of its tools
(:class:`ManifestProbe`), and fails open: an instance that cannot answer is one whose tools are all
offered and whose inputs are not checked.

Pure apart from :func:`read_manifest` and :class:`ManifestProbe`: no database, no provider state.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from app.core.egress import egress_client
from app.core.procedure_manifest import MAX_MANIFEST_BYTES, Manifest, parse_manifest
from app.core.utils import format_exception_message
from app.integrations.http import safe_request

logger = logging.getLogger(__name__)

TOOL_PROCEDURES_PATH = Path(__file__).parent / "tool_procedures.json"
TOOL_INPUT_KEYS_PATH = Path(__file__).parent / "tool_input_keys.json"

#: The query an OpenCRQ instance answers with its manifest; sent by :class:`ManifestProbe`, never through ``_trpc``.
PROCEDURE = "procedureManifest"
#: How a refusal names the connected OpenCRQ: no instance string (a platform sends it) reaches the model.
INSTANCE_LABEL = "this OpenCRQ instance"

_TIMEOUT = 5.0
# An instance without the query, or one that refuses the token, answers these: nothing to warn about.
_EXPECTED_STATUSES = {401, 403, 404, 405}


@functools.cache
def load_tool_procedures(path: Path = TOOL_PROCEDURES_PATH) -> Mapping[str, tuple[str, ...]]:
    """The procedures each tool sends, as ``scripts/dump_opencrq_tool_procedures.py`` wrote them."""
    document = json.loads(path.read_text(encoding="utf-8"))
    return MappingProxyType({tool: tuple(procedures) for tool, procedures in document.items()})


@functools.cache
def load_tool_input_keys(path: Path = TOOL_INPUT_KEYS_PATH) -> Mapping[str, tuple[Mapping[str, Any], ...]]:
    """The input keys each tool sends, as ``scripts/dump_opencrq_tool_procedures.py`` wrote them.

    A tool maps to one entry per call it can send: ``procedures``, ``fields`` (key paths),
    ``conditional`` (the ones sent only sometimes) and ``closed`` (every top-level key is spelled out).
    """
    document = json.loads(path.read_text(encoding="utf-8"))
    return MappingProxyType(
        {tool: tuple(MappingProxyType(entry) for entry in entries) for tool, entries in document.items()}
    )


@dataclass(frozen=True)
class HiddenTool:
    """A tool the connected instance cannot serve."""

    #: The procedures the tool sends that the instance does not list, sorted.
    missing: tuple[str, ...]


#: The procedures a tool sends and answers without: an instance that does not serve one keeps the tool,
#: whose handler says what it could not read.
OPTIONAL_PROCEDURES: Mapping[str, frozenset[str]] = MappingProxyType(
    {"get_opencrq_crq_what_if": frozenset({"crqIndicators.getFigureFamilyDates"})}
)


def availability(manifest: Manifest, tool_procedures: Mapping[str, Iterable[str]]) -> dict[str, HiddenTool]:
    """The tools *manifest* cannot serve, by name. Empty: every tool is served.

    A procedure of :data:`OPTIONAL_PROCEDURES` never hides its tool.
    """
    hidden: dict[str, HiddenTool] = {}
    for tool, procedures in tool_procedures.items():
        optional = OPTIONAL_PROCEDURES.get(tool, frozenset())
        missing = sorted({p for p in procedures if p not in optional and not manifest.serves(p)})
        if missing:
            hidden[tool] = HiddenTool(tuple(missing))
    return hidden


#: The OpenCRQ commit that first serves a procedure, for the procedures a recent tool needs: a refusal
#: then names the release to upgrade to instead of a bare "upgrade".
MINIMUM_RELEASE: Mapping[str, str] = MappingProxyType(
    {"supportingAssets.dedupeAssets": "c86f0ae0 (OpenCRQ-Platform/opencrq#768)"}
)


def hidden_refusal(tool: str, label: str, missing: Iterable[str]) -> str:
    """What a call by name to a withheld tool answers."""
    missing = list(missing)
    releases = sorted({MINIMUM_RELEASE[p] for p in missing if p in MINIMUM_RELEASE})
    upgrade = f"needs OpenCRQ >= {', '.join(releases)}" if releases else "ask the OpenCRQ administrator to upgrade"
    return (
        f"Error: {tool} is not available: {label} does not serve the OpenCRQ procedure(s) "
        f"{', '.join(missing)} that it needs. Use another tool, or {upgrade}."
    )


async def read_manifest(
    base_url: str,
    headers: Mapping[str, str] | None = None,
    refresh: Callable[[], Awaitable[None]] | None = None,
) -> Manifest | None:
    """The manifest the instance at *base_url* serves, ``None`` when it cannot be read.

    One authenticated ``GET``, on the egress route in force. *refresh* runs first: the token of a
    platform-managed integration lives ten minutes, and the build that holds it may be older.
    Fail open: a manifest that cannot be read leaves the tools offered and their inputs unchecked.
    """
    manifest, _ = await read_manifest_or_error(base_url, headers, refresh)
    return manifest


async def read_manifest_or_error(
    base_url: str,
    headers: Mapping[str, str] | None = None,
    refresh: Callable[[], Awaitable[None]] | None = None,
) -> tuple[Manifest | None, str]:
    """``(manifest, error)``: *error* is set only when the instance did not answer (unreachable, a server
    error); an instance that answered without a readable manifest is ``(None, "")`` (an older release)."""
    try:
        if refresh is not None:
            await refresh()
        async with egress_client(timeout=_TIMEOUT) as client:
            response, error = await safe_request(
                client,
                "get",
                f"{base_url.rstrip('/')}/trpc/{PROCEDURE}",
                "OpenCRQ",
                "read the procedure manifest",
                headers=dict(headers or {}),
                expected_statuses=_EXPECTED_STATUSES,
                max_total_seconds=_TIMEOUT,
            )
        if error or response is None:
            return None, str(error or "no answer")[:500]
        if len(response.content) > MAX_MANIFEST_BYTES:
            logger.info("OpenCRQ procedure manifest is larger than %d bytes; ignored", MAX_MANIFEST_BYTES)
            return None, ""
        if response.status_code in (401, 403):
            return None, f"OpenCRQ refused the token (HTTP {response.status_code})"
        if response.status_code in _EXPECTED_STATUSES:
            return None, ""
        try:
            payload = response.json()
        except ValueError:
            payload = None  # it answered, with no manifest: an older release, not an outage
        result = payload.get("result") if isinstance(payload, dict) else None
        manifest = parse_manifest(result.get("data") if isinstance(result, dict) else None)
        if manifest is None:
            logger.info("OpenCRQ answered the procedure manifest query with a document that does not read; ignored")
        return manifest, ""
    except Exception as exc:
        logger.info(
            "OpenCRQ procedure manifest read failed (%s); its tools are all offered", format_exception_message(exc)
        )
        return None, format_exception_message(exc)[:500]


class ProbeLater:
    """The ``opencrq_manifest`` a build is given when no registration holds one: read it at the first call."""

    def __repr__(self) -> str:
        return "PROBE"


PROBE = ProbeLater()


@dataclass(frozen=True)
class Assessment:
    """What a manifest means for the tools: the tools it cannot serve."""

    manifest: Manifest | None
    hidden: Mapping[str, HiddenTool]

    def refusal(self, tool: str) -> str | None:
        """What a call to *tool* answers, ``None`` when the instance serves it."""
        gap = self.hidden.get(tool)
        return None if gap is None else hidden_refusal(tool, INSTANCE_LABEL, gap.missing)


class ManifestProbe:
    """The connected instance's manifest for one tool build, read once and never carried to the next.

    :meth:`known` holds a manifest in hand (``None``: there is none, the build fails open). A probe made
    with a base URL reads it at the first :meth:`assessment` (a concurrent first caller waits for it).
    """

    def __init__(
        self,
        base_url: str | None = None,
        headers: Mapping[str, str] | None = None,
        refresh: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._base_url = base_url
        self._headers = headers
        self._refresh = refresh
        self._lock = asyncio.Lock()
        self._loaded = base_url is None
        self.manifest: Manifest | None = None
        self._assessment: Assessment | None = None

    @classmethod
    def known(cls, manifest: Manifest | None) -> ManifestProbe:
        probe = cls()
        probe.manifest = manifest
        return probe

    @property
    def loaded(self) -> bool:
        """Whether the manifest is in hand (given, or already read)."""
        return self._loaded

    async def load(self) -> Manifest | None:
        """The manifest, ``None`` when there is none or it could not be read."""
        async with self._lock:
            if not self._loaded:
                self._loaded = True
                self.manifest = await read_manifest(self._base_url or "", self._headers, self._refresh)
        return self.manifest

    def assess(self) -> Assessment:
        """The assessment of the manifest in hand: :meth:`known`, or after :meth:`load`."""
        if self._assessment is None:
            hidden = availability(self.manifest, load_tool_procedures()) if self.manifest is not None else {}
            self._assessment = Assessment(self.manifest, hidden)
        return self._assessment

    async def assessment(self) -> Assessment:
        await self.load()
        return self.assess()
