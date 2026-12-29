# SPDX-License-Identifier: Apache-2.0

"""How the import reads an inventory source, whatever the source (#6761).

:class:`SourceReader` is the one interface ``platform_import`` calls: whether the source is connected, what a
section holds in it, and the values its filters offer. Each connector module of this package exposes its own as
``READER``, found by ``connectors.registry`` from the source catalog. A source read with one credential takes
:class:`CredentialReader`; one whose module has the usual four functions is a :class:`ModuleReader`.

No source is named here.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib import import_module
from typing import Any, Protocol, cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import release_db_connection_before_loop
from app.core.failures import failure
from app.core.utils import format_exception_message
from app.services.inventory.source_catalog import inventory_source
from app.services.organization.profile import (
    ASSET_CRITICALITIES,
    ASSET_SUBCATEGORIES,
    ASSET_TAXONOMY,
    LEGACY_ASSET_TYPES,
    AssetEntry,
    AssetGroupEntry,
)

logger = logging.getLogger(__name__)

#: The limit an import passes its source readers: none (#3923). Every reader pages its source (200 to
#: 1,000 rows a request) until the last page, so any estate size is read; the bound only keeps the
#: readers' ``limit`` contract.
READ_ALL = 1 << 62


@dataclass
class SourceStatus:
    """Whether a platform can feed a section for this administrator, and why not."""

    source: str
    available: bool
    reason: str = ""
    #: The reason as a code the dialog words in the user's language (empty: word ``reason`` as given).
    reason_code: str = ""


@dataclass
class ReadResult:
    """What a source answered: the mapped rows, its own count, the error that stopped it."""

    rows: list[Any] = field(default_factory=list)
    #: The source's own count of matching entities (``totalElements``, ``globalCount``); ``None`` unknown.
    total: int | None = None
    error: str | None = None
    #: True when a reader stopped before the source's last page (kept for the readers' contract).
    truncated: bool = False
    #: Rows that took the batch type because the source gave them none.
    batch_typed: int = 0
    #: Software per row ``external_id`` an endpoint source read (#1251), stored on the device record at save.
    software: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: Software entries read (all devices).
    software_rows: int = 0
    #: Devices whose software read failed: their stored software is kept (never read as "none").
    software_unread: set[str] = field(default_factory=set)
    #: Why the software read failed (devices still sync): said in the run status, never a silent zero.
    software_error: str = ""
    # #5219: no findings field: an inventory read never carries a finding. Each findings source has its own
    # reader and schedule (ctem_scanner_findings, ctem_code_findings_sync and the CTEM signal readers).
    #: Name and identity key per repository id (#1331, slice 4): the asset a dependency match lands on.
    repositories: dict[str, dict[str, str]] = field(default_factory=dict)
    #: Ids of this source whose stored rows belong to another layer (#1591: supporting assets an older
    #: build imported as primary assets): removed by the import whoever wrote them, never kept as gone.
    superseded: set[str] = field(default_factory=set)
    #: #4186: rows that only update the stored record of the same ``(source, external_id)`` and never create
    #: one (a code repository the filters leave out because it is archived, read with its lifecycle). Their
    #: ids count as read: such a record is updated, never reported gone.
    update_only: list[Any] = field(default_factory=list)
    #: #5083: the repositories a code source's filters leave out (lower-cased ``owner/name`` to its kind).
    left_out: dict[str, str] = field(default_factory=dict)
    #: An asset group source (#1556): member asset ids per group ``external_id``, each group read whole.
    members: dict[str, list[str]] = field(default_factory=dict)
    #: The source whose asset records those member ids name.
    members_source: str = ""


@dataclass
class FilterOptions:
    """The values a source offers for each filter of a section, and the filters it cannot offer."""

    #: filter key -> [{value, label, description, parent}] (``parent``: the category of a subcategory).
    options: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    #: filter key -> why it is not offered, a code the dialog words: ``not_connected``, ``unreadable`` (the
    #: platform's text stays in the log), ``no_system_taxonomy`` (a platform too old to type its systems).
    unavailable: dict[str, str] = field(default_factory=dict)


class SourceReader(ABC):
    """What the import asks a source. *source* is its catalog key: one reader may serve several."""

    @abstractmethod
    async def status(self, db: AsyncSession, user_id: str, source: str) -> SourceStatus:
        """Whether *source* is connected for this administrator, and why not (no read of the platform)."""

    @abstractmethod
    async def read(
        self, db: AsyncSession, user_id: str, source: str, section: str, filters: dict[str, Any], batch_type: str
    ) -> ReadResult:
        """What *section* holds in *source*; a source that refuses answers its reason in ``error``."""

    @abstractmethod
    async def options(self, db: AsyncSession, user_id: str, source: str, section: str) -> FilterOptions:
        """The values each filter of *section* offers in *source*."""


class RowsRead(Protocol):
    """What a connector answers for its assets, before its rows are checked."""

    rows: list[dict[str, Any]]
    software: dict[str, list[dict[str, Any]]]
    total: int | None
    truncated: bool
    error: str | None
    software_unread: set[str]


class DevicesRead(RowsRead, Protocol):
    """A :class:`RowsRead` that says why the software of its unread rows failed."""

    software_error: str


class CredentialReader(SourceReader):
    """A source read with one credential: its rows checked one by one, its filter values fixed.

    Its asset groups, when it feeds that section, are read by ``connectors.groups``.
    """

    def __init__(self, noun: str) -> None:
        #: What one row is called in the log when it is refused.
        self.noun = noun

    @abstractmethod
    async def connection(self, db: AsyncSession, user_id: str, source: str) -> tuple[bool, str, str]:
        """``(available, reason, reason code)``."""

    @abstractmethod
    async def credential(self, db: AsyncSession, user_id: str, source: str) -> tuple[str | None, str]:
        """``(token, why there is none)``."""

    @abstractmethod
    async def assets(self, token: str, source: str, filters: dict[str, Any]) -> DevicesRead:
        """Every asset the filters keep."""

    @abstractmethod
    def filter_values(self, source: str) -> Mapping[str, tuple[str, ...]]:
        """filter key -> its fixed values."""

    async def status(self, db: AsyncSession, user_id: str, source: str) -> SourceStatus:
        available, reason, code = await self.connection(db, user_id, source)
        return SourceStatus(source=source, available=available, reason=reason, reason_code=code)

    async def read(
        self, db: AsyncSession, user_id: str, source: str, section: str, filters: dict[str, Any], batch_type: str
    ) -> ReadResult:
        if section == "asset_groups":
            return await read_groups(db, user_id, source, filters)
        token, reason = await self.credential(db, user_id, source)
        if not token:
            return ReadResult(error=failure(f"{source}: {reason}", reason))
        # The read is the source's own calls, minutes on a large estate: no connection waits for it (#7308).
        await release_db_connection_before_loop(db)
        found = await self.assets(token, source, filters)
        result = checked_rows(found, source=source, noun=self.noun)
        result.software_error = found.software_error if result.software_unread else ""
        return result

    async def options(self, db: AsyncSession, user_id: str, source: str, section: str) -> FilterOptions:
        if section == "asset_groups":
            return FilterOptions()  # a free text filter (search) only
        return FilterOptions(
            options={key: [option(v) for v in values] for key, values in self.filter_values(source).items()}
        )


class _ConnectorModule(Protocol):
    """The four names a module of one source has when :class:`ModuleReader` reads it."""

    FILTER_VALUES: Mapping[str, tuple[str, ...]]

    async def connection_status(self, db: Any, user_id: str) -> tuple[bool, str, str]: ...

    async def credential(self, db: Any, user_id: str) -> tuple[str | None, str]: ...

    async def read_assets(self, token: str, filters: dict[str, Any], *, limit: int) -> DevicesRead: ...


class ModuleReader(CredentialReader):
    """The reader of a connector module that serves one source, over the module's own functions."""

    def __init__(self, module: str, *, noun: str) -> None:
        super().__init__(noun)
        self._name = module

    @property
    def _module(self) -> _ConnectorModule:
        return cast("_ConnectorModule", import_module(self._name))

    async def connection(self, db: AsyncSession, user_id: str, source: str) -> tuple[bool, str, str]:
        return await self._module.connection_status(db, user_id)

    async def credential(self, db: AsyncSession, user_id: str, source: str) -> tuple[str | None, str]:
        return await self._module.credential(db, user_id)

    async def assets(self, token: str, source: str, filters: dict[str, Any]) -> DevicesRead:
        return await self._module.read_assets(token, filters, limit=READ_ALL)

    def filter_values(self, source: str) -> Mapping[str, tuple[str, ...]]:
        return self._module.FILTER_VALUES


def checked_rows(found: RowsRead, *, source: str, noun: str) -> ReadResult:
    """The rows of *found* as asset entries, with the software of those kept; one bad row never stops the others."""
    result = ReadResult(total=found.total, truncated=found.truncated, error=found.error)
    if found.error:
        return result
    for row in found.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:
            logger.info("Organization import: %s %s %s refused: %s", source, noun, row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    result.software = {k: v for k, v in found.software.items() if k in kept}
    result.software_rows = sum(len(v) for v in result.software.values())
    result.software_unread = {k for k in found.software_unread if k in kept}
    return result


async def read_groups(db: AsyncSession, user_id: str, source: str, filters: dict[str, Any]) -> ReadResult:
    """The asset groups of *source* and their members (#1556)."""
    from app.services.inventory.connectors import groups

    read = await groups.read_groups(db, user_id, source, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetGroupEntry.model_validate(row))
        except ValueError as exc:  # one bad group never stops the others
            logger.info("Organization import: %s group %s refused: %s", source, row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    # A group whose members were not read whole is left out: its stored memberships stay.
    result.members = {k: v for k, v in read.members.items() if k in kept}
    result.members_source = source
    return result


async def token_status(db: AsyncSession, user_id: str, source: str) -> SourceStatus:
    """The status of a platform read with the administrator's own token: there is one, or there is not."""
    from app.services.ctem.core.product_credentials import user_creds

    try:
        creds = await user_creds(db, user_id, source)
    except Exception as exc:  # an unreadable credential reads as none
        logger.warning("Organization import: %s status unreadable: %s", source, format_exception_message(exc))
        creds = None
    return SourceStatus(
        source=source,
        available=creds is not None,
        reason="" if creds is not None else "not connected, or no token for this administrator",
    )


def source_filters(section: str, source: str) -> tuple[str, ...]:
    """The filters *source* supports for *section*, in the order the dialog shows them."""
    entry = inventory_source(source)
    return tuple(entry.sections.get(section, ())) if entry else ()


def chosen(filters: Mapping[str, Any], key: str) -> list[str]:
    """The values picked for the filter *key*, whether one or a list was sent."""
    raw = filters.get(key)
    if raw is None or raw == "":
        return []
    items = raw if isinstance(raw, list) else [raw]
    return [str(v).strip() for v in items if str(v).strip()]


def lower_text(value: Any) -> str:
    return str(value or "").strip().lower()


def option(value: Any, label: Any = None, description: Any = "", parent: Any = "") -> dict[str, str]:
    """One value of a filter, as the dialog lists it."""
    return {
        "value": str(value),
        "label": str(label or value),
        "description": str(description or ""),
        "parent": str(parent or ""),
    }


def taxonomy_options(upper: bool) -> dict[str, list[dict[str, str]]]:
    """Category, subcategory and criticality options from the profile's own taxonomy."""
    case = str.upper if upper else str
    return {
        "category": [option(case(c)) for c in ASSET_TAXONOMY],
        "subcategory": [option(case(s), parent=case(c)) for c, subs in ASSET_TAXONOMY.items() for s in subs],
        "criticality": [option(case(c)) for c in ASSET_CRITICALITIES],
    }


def batch_taxonomy(batch_type: str) -> tuple[str, str] | None:
    """The (category, subcategory) a batch pick names: ``category`` or ``category/subcategory``.

    A flat type of #11543 (``database``, ``other``...) is still read through
    :data:`LEGACY_ASSET_TYPES`; anything else is ``None``.
    """
    category, _, subcategory = batch_type.strip().lower().partition("/")
    if category in ASSET_TAXONOMY and (not subcategory or ASSET_SUBCATEGORIES.get(subcategory) == category):
        return category, subcategory
    if category in LEGACY_ASSET_TYPES and not subcategory:
        return LEGACY_ASSET_TYPES[category]
    return None
