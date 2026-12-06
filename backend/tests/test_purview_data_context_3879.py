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

    def __init__(
        self, *, account: bool = True, label_error: str | None = None, retention_error: str | None = None
    ) -> None:
        self.has_account = account
        self.calls: list[tuple[str, str]] = []
        self.tops: dict[str, Any] = {}
        self._label_error = label_error
        self._retention_error = retention_error

    async def graph_paged(self, path, action, *, top, params=None, **_kw):
        self.calls.append(("GET", path))
        self.tops[path] = top
        if self._label_error:
            return [], self._label_error, ""
        if self._retention_error and path.endswith("retentionLabels"):
            return [], self._retention_error, ""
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


def test_retention_labels_are_read_without_top_3985():
    client = _FakeClient()
    asyncio.run(pdc.PurviewDataContext(client).read())
    assert client.tops["/security/labels/retentionLabels"] is None
    assert client.tops["/security/dataSecurityAndGovernance/sensitivityLabels"] == 100


_TOP_REFUSED = "Microsoft Purview rejected the request: Query option 'Top' is not allowed."


def test_failing_retention_catalog_keeps_sensitivity_labels_and_stores_3985():
    read = asyncio.run(pdc.PurviewDataContext(_FakeClient(retention_error=_TOP_REFUSED)).read())
    assert read.error == _TOP_REFUSED
    assert set(read.labels) == {"s-hc", "s-gen"}
    assert [s.id for s in read.stores] == ["g1", "g3"]


def test_suggest_over_a_failing_retention_catalog_is_not_an_error_3985(monkeypatch):
    """The case loop answers a suggestion with the warning, never ``status: error``."""
    import uuid
    from types import SimpleNamespace

    from app.services import ctem_data_context as dc
    from app.services import ctem_data_context_loop as loop

    async def names(_db, ids):
        return {g: g for g in ids}

    monkeypatch.setattr(loop, "group_names", names)

    class _Db:
        def __init__(self) -> None:
            self.added: list = []

        def add(self, row) -> None:
            self.added.append(row)

    case = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        remediation_kind="migrate_cryptography",
        risk_scenario_ids=["scn-hndl"],
        risk_expected_loss=None,
        risk_currency=None,
    )
    assets = [
        dc.InventoryAsset(
            id="a", name="hr-db01", group_ids=("g-hr",), identifiers={"fqdn": ["hr-db01.corp.example"]}
        )
    ]
    provider = pdc.PurviewDataContext(_FakeClient(retention_error=_TOP_REFUSED))
    out = asyncio.run(loop.suggest(_Db(), case, user_id="u", actor="u", providers=[provider], assets=assets))
    assert out["status"] in {"suggested", "nothing_mapped"}
    assert out["warning"] == f"purview: {_TOP_REFUSED}"


def test_failing_retention_catalog_without_account_keeps_labels_3985():
    read = asyncio.run(pdc.PurviewDataContext(_FakeClient(account=False, retention_error=_TOP_REFUSED)).read())
    assert read.error == _TOP_REFUSED and set(read.labels) == {"s-hc", "s-gen"}
