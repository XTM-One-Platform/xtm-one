"""Microsoft Purview as the data-context provider (#3879): the reads it sends, what it maps, read-only."""

import asyncio
from typing import Any

from app.integrations.providers.purview import data_context as pdc


class _Resp:
    def __init__(self, body: dict[str, Any]) -> None:
        self._body = body

    def json(self) -> dict[str, Any]:
        return self._body


class _FakeClient:
    """Answers the two label catalogs and two Data Map pages; records every call."""

    def __init__(self, *, account: bool = True, label_error: str | None = None) -> None:
        self.has_account = account
        self.calls: list[tuple[str, str]] = []
        self._label_error = label_error

    async def graph_paged(self, path, action, *, top, params=None, **_kw):
        self.calls.append(("GET", path))
        if self._label_error:
            return [], self._label_error, ""
        if path.endswith("sensitivityLabels"):
            return (
                [
                    {"id": "s-hc", "name": "Highly Confidential", "priority": 4},
                    {"id": "s-gen", "name": "General", "priority": 1},
                    {"id": "", "name": "no id"},
                ],
                None,
                "",
            )
        return (
            [
                {"id": "r-25", "displayName": "Keep 25 years", "retentionDuration": {"days": 9125}},
                {"id": "r-un", "displayName": "Forever", "retentionDuration": {}},
            ],
            None,
            "",
        )

    async def map_request(self, method, path, action, *, json=None, **_kw):
        self.calls.append((method.upper(), path))
        if not json.get("continuationToken"):
            return _Resp(
                {
                    "value": [
                        {
                            "id": "g1",
                            "name": "payroll",
                            "qualifiedName": "mssql://hr-db01.corp.example/payroll",
                            "entityType": "azure_sql_db",
                            "label": ["Highly Confidential"],
                            "businessAttributes": {"Governance": {"retentionLabel": "Keep 25 years"}},
                        },
                        {"id": "g2", "name": "unlabelled", "qualifiedName": "mssql://x.corp.example/y"},
                    ],
                    "continuationToken": "next",
                }
            ), None
        return _Resp(
            {"value": [{"id": "g3", "name": "c", "classification": [{"typeName": "MICROSOFT.PERSONAL.NAME"}]}]}
        ), None


def test_label_adapters():
    assert (
        pdc.retention_label({"id": "r", "displayName": "Keep", "retentionDuration": {"days": 730}}).retention_years
        == 2.0
    )
    assert pdc.retention_label({"id": "r", "displayName": "Keep", "retentionDuration": {}}).retention_years is None
    assert pdc.sensitivity_label({"id": "s", "name": "Secret", "priority": 9}).priority == 9
    assert pdc.sensitivity_label({"id": "", "name": "x"}) is None


def test_read_maps_labels_and_labelled_stores_only():
    client = _FakeClient()
    read = asyncio.run(pdc.PurviewDataContext(client).read())
    assert read.error is None and read.provider == "purview"
    assert set(read.labels) == {"s-hc", "s-gen", "r-25", "r-un"}
    assert read.labels["r-25"].retention_years == 25.0
    assert [s.id for s in read.stores] == ["g1", "g3"]
    assert read.stores[0].label_ids == ("Highly Confidential", "Keep 25 years")


def test_read_sends_reads_only():
    client = _FakeClient()
    asyncio.run(pdc.PurviewDataContext(client).read())
    assert {m for m, _ in client.calls} <= {"GET", "POST"}
    assert [p for m, p in client.calls if m == "POST"] == ["/datamap/api/search/query"] * 2


def test_without_account_labels_only_and_no_data_map_call():
    client = _FakeClient(account=False)
    read = asyncio.run(pdc.PurviewDataContext(client).read())
    assert read.stores == [] and read.labels
    assert all(m == "GET" for m, _ in client.calls)


def test_error_is_returned_not_raised():
    read = asyncio.run(pdc.PurviewDataContext(_FakeClient(label_error="403 Forbidden")).read())
    assert read.error == "403 Forbidden" and read.stores == []
