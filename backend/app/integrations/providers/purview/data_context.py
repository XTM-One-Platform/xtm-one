"""Microsoft Purview as a data-context provider of the CTEM loop (#3879): read-only.

Implements ``app.services.ctem.scoping.data_context.DataContextProvider`` over the calls the
Purview tools already make, so the post-quantum prioritization reads the same
tenant the agents read:

* the sensitivity labels (``GET /security/dataSecurityAndGovernance/sensitivityLabels``)
  with their ``priority``;
* the retention labels (``GET /security/labels/retentionLabels``) with their
  ``retentionDuration`` in days (``unlimited`` has no duration);
* the Data Map assets (``POST /datamap/api/search/query``) with what the Data Map
  attaches to each: its classifications, its sensitivity label, and a retention
  label named in its business attributes.

Only GET and the Data Map search (a read) are sent: nothing is created, labelled
or changed in Purview. Errors are returned in ``DataContextRead.error``, never raised.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.services.ctem.scoping.data_context import DataContextRead, DataLabel, DataStore

from ._common import PurviewClient, safe_json

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.integration import Integration

PROVIDER = "purview"
_SENSITIVITY = "/security/dataSecurityAndGovernance/sensitivityLabels"
_RETENTION = "/security/labels/retentionLabels"
_SEARCH = "/datamap/api/search/query"
#: Graph pages read per label catalog at most.
_LABEL_PAGES = 5
#: The page size asked per catalog: Graph refuses ``$top`` on the retention labels
#: ("Query option 'Top' is not allowed", #3985), so that catalog follows the
#: ``@odata.nextLink`` alone.
_PAGE_SIZE = {_SENSITIVITY: 100, _RETENTION: None}
#: The business-attribute keys a Data Map asset may name its retention label under.
_RETENTION_KEYS = ("retentionLabel", "retention_label", "RetentionLabel")


def _years_of(label: dict[str, Any]) -> float | None:
    duration = label.get("retentionDuration") or {}
    days = duration.get("days") if isinstance(duration, dict) else None
    try:
        value = float(days) if days is not None else None
    except (TypeError, ValueError):
        return None
    return round(value / 365.0, 2) if value and value > 0 else None


def sensitivity_label(raw: dict[str, Any]) -> DataLabel | None:
    """A Graph sensitivity label as a :class:`DataLabel` (``None`` without an id or a name)."""
    label_id = str(raw.get("id") or "").strip()
    name = str(raw.get("name") or raw.get("displayName") or "").strip()
    if not label_id or not name:
        return None
    priority = raw.get("priority")
    return DataLabel(
        id=label_id,
        name=name,
        kind="sensitivity",
        priority=int(priority) if isinstance(priority, int | float) else None,
    )


def retention_label(raw: dict[str, Any]) -> DataLabel | None:
    """A Graph retention label as a :class:`DataLabel`, its duration in years."""
    label_id = str(raw.get("id") or "").strip()
    name = str(raw.get("displayName") or raw.get("name") or "").strip()
    if not label_id or not name:
        return None
    return DataLabel(id=label_id, name=name, kind="retention", retention_years=_years_of(raw))


def _names(value: Any) -> list[str]:
    if not value:
        return []
    items = value if isinstance(value, list) else [value]
    out: list[str] = []
    for item in items:
        if isinstance(item, dict):
            name = item.get("typeName") or item.get("name") or item.get("displayName") or item.get("id")
        else:
            name = item
        if name and str(name).strip():
            out.append(str(name).strip())
    return out


def data_store(hit: dict[str, Any]) -> DataStore | None:
    """A Data Map search hit as a :class:`DataStore`, with the label names attached to it."""
    store_id = str(hit.get("id") or hit.get("guid") or "").strip()
    qualified = str(hit.get("qualifiedName") or "").strip()
    if not store_id:
        return None
    refs: list[str] = []
    refs += _names(hit.get("classification") or hit.get("classifications"))
    refs += _names(hit.get("label") or hit.get("sensitivityLabel") or hit.get("sensitivityLabels"))
    attributes = hit.get("businessAttributes") or hit.get("attributes") or {}
    if isinstance(attributes, dict):
        for group in [attributes, *[v for v in attributes.values() if isinstance(v, dict)]]:
            for key in _RETENTION_KEYS:
                refs += _names(group.get(key))
    return DataStore(
        id=store_id,
        name=str(hit.get("name") or qualified or store_id).strip(),
        qualified_name=qualified,
        store_type=str(hit.get("entityType") or hit.get("objectType") or "").strip(),
        label_ids=tuple(dict.fromkeys(refs)),
    )


async def open_data_context(db: AsyncSession, integration: Integration, token: str) -> PurviewDataContext:
    """The provider over *integration*, read with the *token* minted for the caller."""
    from app.integrations.providers.entra_delegated_tokens import delegated_token_fn
    from app.services.integration_tools import _get_extra_config_value

    integration_id = str(integration.id)
    acquirer = delegated_token_fn(integration_id) if integration.auth_type == "oauth" else None
    account = await _get_extra_config_value(db, integration_id, "account_name")
    return PurviewDataContext(PurviewClient(token, token_acquirer=acquirer, account_name=account))


class PurviewDataContext:
    """The read-only data-context provider over one Purview connection."""

    name = PROVIDER

    def __init__(self, client: PurviewClient) -> None:
        self._client = client

    async def _labels(self, path: str, action: str) -> tuple[list[dict[str, Any]], str | None]:
        out: list[dict[str, Any]] = []
        token = ""
        for _ in range(_LABEL_PAGES):
            params = {"$skiptoken": token} if token else None
            items, err, token = await self._client.graph_paged(
                path, action, top=_PAGE_SIZE.get(path, 100), params=params
            )
            if err:
                return out, err
            out.extend(items)
            if not token:
                break
        return out, None

    async def read(self, *, limit: int = 500) -> DataContextRead:
        result = DataContextRead(provider=PROVIDER)
        sensitivity, err = await self._labels(_SENSITIVITY, "list sensitivity labels")
        if err:
            result.error = err
            return result
        # A retention catalog that cannot be read is a warning (#3985): the sensitivity
        # labels and the Data Map stores still make a suggestion, lifetimes come from
        # the defaults.
        retention, warning = await self._labels(_RETENTION, "list retention labels")
        warnings = [warning] if warning else []
        for raw in sensitivity:
            if lab := sensitivity_label(raw):
                result.labels[lab.id] = lab
        for raw in retention:
            if lab := retention_label(raw):
                result.labels[lab.id] = lab
        result.error = "; ".join(warnings) or None
        if not self._client.has_account:
            # The compliance pillar alone: labels are known, no data store to map.
            return result
        token = ""
        while len(result.stores) < limit:
            body: dict[str, Any] = {"keywords": "*", "limit": min(100, limit - len(result.stores))}
            if token:
                body["continuationToken"] = token
            resp, err = await self._client.map_request("post", _SEARCH, "search the data catalog", json=body)
            if err:
                result.error = "; ".join([*warnings, err])
                return result
            data = safe_json(resp)
            for hit in data.get("value") or []:
                if isinstance(hit, dict) and (store := data_store(hit)) and store.label_ids:
                    result.stores.append(store)
            token = str(data.get("continuationToken") or "")
            if not token or not data.get("value"):
                break
        return result
