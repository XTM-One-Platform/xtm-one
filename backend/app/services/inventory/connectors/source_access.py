# SPDX-License-Identifier: Apache-2.0

"""What every inventory source reader shares, whatever its vendor (#6761).

A reader is one module of this package that speaks one vendor's API and answers the same functions:
``credential``, ``read_assets`` and, when the source has groups, ``read_groups``.
Here is what those functions are built from: the permission a refusal names, the egress client, one
request, the filters, and the group rows. No vendor is named here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from app.core.failures import failure
from app.services.inventory.connectors.microsoft import (
    REASON_NO_TOKEN,
    REASON_NOT_CONNECTED,
    EndpointRead,
    _integration,
    _mac,
    _text,
    has_credential,
)

#: Members read per group at most; a group past it keeps its stored memberships.
MAX_MEMBERS_PER_GROUP = 20000


@dataclass(frozen=True)
class SourceAccess:
    """How a reader reaches its source: the integration it uses and the permission each read needs."""

    #: The source key, which is the provider of its integration too.
    source: str
    #: The product as its messages name it.
    label: str
    #: The permission its asset read needs, named in the error when the API refuses.
    scope: str = ""
    #: The same for its group read, when the source has one of its own.
    group_scope: str = ""

    def refused(self, status: int) -> str:
        return (
            f"{self.label} refused the read (HTTP {status}): the connected integration needs "
            f"{self.scope}, then run the source again"
        )

    def groups_refused(self, status: int) -> str:
        return f"{self.label} refused the group read (HTTP {status}): it needs {self.group_scope}."

    def not_connected(self) -> str:
        return f"no {self.label} integration is connected"

    def no_token(self) -> str:
        return f"no credential for the {self.label} integration: configure it again"

    async def credential(self, db: Any, user_id: str) -> tuple[str | None, str]:
        """:func:`credential_of` this source."""
        return await credential_of(self, db, user_id)


async def credential_of(access: SourceAccess, db: Any, user_id: str) -> tuple[str | None, str]:
    """The compound token of the source's integration (as its agent tools read it), or the reason."""
    from app.services import integration_tools as it

    integ = await _integration(db, user_id, access.source)
    if integ is None:
        return None, access.not_connected()
    token = await it._get_token(db, str(integ.id), access.source, user_id=user_id)
    if not token:
        return None, access.no_token()
    return token, ""


async def connection_status_of(access: SourceAccess, db: Any, user_id: str) -> tuple[bool, str, str]:
    """Whether the source has an integration this administrator may read with (no API call)."""
    integ = await _integration(db, user_id, access.source)
    if integ is None:
        return False, access.not_connected(), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, access.no_token(), REASON_NO_TOKEN
    return True, "", ""


# ── Requests ──────────────────────────────────────────────────────────


class ReadClient:
    """The egress client of a read, or the one a test passes (left open)."""

    def __init__(self, client: Any) -> None:
        self._given = client
        self._own: Any = None

    async def __aenter__(self) -> Any:
        if self._given is not None:
            return self._given
        from app.core.egress import egress_client

        self._own = egress_client(timeout=60)
        return await self._own.__aenter__()

    async def __aexit__(self, *exc: Any) -> None:
        if self._own is not None:
            await self._own.__aexit__(*exc)


@dataclass
class SourceHttp:
    """One client and the source's headers, a refusal worded with the permission to grant."""

    client: Any
    access: SourceAccess
    headers: dict[str, str] = field(default_factory=dict)

    async def call(self, method: str, url: str, **kwargs: Any) -> tuple[Any, str]:
        from app.integrations.http import safe_request

        resp, err = await safe_request(
            self.client,
            method,
            url,
            self.access.label,
            f"read {self.access.source} inventory",
            headers=self.headers,
            expected_statuses={401, 403},
            **kwargs,
        )
        if resp is not None and resp.status_code in (401, 403):
            return None, self.access.refused(resp.status_code)
        if err or resp is None:
            return None, err or f"{self.access.source}: no answer"
        return resp, ""


async def group_answer(client: Any, method: str, url: str, access: SourceAccess, **kwargs: Any) -> tuple[Any, str]:
    """The JSON a group read answered, or the error with the permission to grant."""
    resp = await client.request(method, url, **kwargs)
    if resp.status_code in (401, 403):
        return None, access.groups_refused(resp.status_code)
    if resp.status_code >= 400:
        return None, failure(f"{access.source}: HTTP {resp.status_code}", resp.status_code)
    return resp.json(), ""


# ── Filters and addresses (no I/O) ────────────────────────────────────


def filter_values(filters: dict[str, Any], key: str) -> list[str]:
    raw = filters.get(key)
    if raw in (None, ""):
        return []
    items = raw if isinstance(raw, list) else [raw]
    return [str(v).strip() for v in items if str(v).strip()]


def seen_since(filters: dict[str, Any]) -> str:
    """The oldest ``last_seen`` that ``last_seen_days`` keeps, empty when it is not set."""
    try:
        days = int(filters.get("last_seen_days") or 0)
    except (TypeError, ValueError):
        days = 0
    if days <= 0:
        return ""
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def ip_addresses(*values: Any) -> list[str]:
    out: list[str] = []
    for value in values:
        items = value if isinstance(value, list) else [value]
        out.extend(_text(v, 64) for v in items if _text(v, 64))
    return list(dict.fromkeys(out))[:10]


def mac_addresses(*values: Any) -> list[str]:
    out: list[str] = []
    for value in values:
        items = value if isinstance(value, list) else [value]
        for item in items:
            out.extend(_mac(str(item or "").strip().replace("-", ":")))
    return list(dict.fromkeys(m.lower() for m in out))[:10]


# ── Groups ────────────────────────────────────────────────────────────


@dataclass
class GroupRead:
    """What a group source answered: group rows, members per group, counts and the error that stopped it."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    #: group external_id -> the external_id of its member assets in the same source, or the directory device id of a
    #: member the source could not name (#7442).
    members: dict[str, list[str]] = field(default_factory=dict)
    total: int | None = None
    truncated: bool = False
    error: str | None = None
    #: Groups whose member list was cut or failed: answered without members.
    members_unread: set[str] = field(default_factory=set)


def group_row(
    source: str, external_id: Any, name: Any, description: Any = "", tags: list[str] | None = None
) -> dict[str, Any]:
    """An ``asset_groups`` row of *source* (an :class:`AssetGroupEntry` value), or {} without id or name."""
    gid, label = _text(external_id, 200), _text(name, 200)
    if not gid or not label:
        return {}
    return {
        "name": label,
        "description": _text(description, 1000),
        "source": source,
        "external_id": gid,
        "tags": [t for t in (tags or []) if t][:50],
    }


def matches_search(name: str, filters: dict[str, Any]) -> bool:
    """Whether *name* passes the ``search`` filter: a name that contains it, in any case."""
    text = str(filters.get("search") or "").strip().casefold()
    return not text or text in name.casefold()


# ── What a reader answers ─────────────────────────────────────────────


class AssetReader(Protocol):
    """A module of this package that reads the assets of one source."""

    ACCESS: SourceAccess
    #: The fixed values of its filters.
    FILTER_VALUES: dict[str, tuple[str, ...]]

    async def read_assets(self, token: str, filters: dict[str, Any], *, limit: int) -> EndpointRead: ...


class GroupReader(Protocol):
    """A module of this package that reads the groups of one source and their members."""

    LABEL: str

    async def credential(self, db: Any, user_id: str) -> tuple[str | None, str]: ...

    async def read_groups(self, token: str, filters: dict[str, Any], *, limit: int) -> GroupRead: ...
