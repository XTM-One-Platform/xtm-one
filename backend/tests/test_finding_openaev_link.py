# SPDX-License-Identifier: Apache-2.0

"""The page of an XTM One finding in OpenAEV (the finding page's counterpart icons).

OpenAEV holds one CVE finding per CVE and asset: the same finding is the one of the same CVE on the asset the XTM One
finding sits on, read as the viewer. Any other case is no link. The OpenAEV calls are stubbed.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import exposure_findings as api
from app.integrations.providers.openaev import _common
from app.services import exposure_finding_openaev_link as link
from app.services import exposure_finding_opencrq_link as crq_link
from app.services import exposure_findings as findings_service
from app.services.ctem.core import product_credentials

FINDING_ID = str(uuid.uuid4())
USER = str(uuid.uuid4())
CVE = "CVE-2026-122852"
FINDING = {"id": FINDING_ID, "finding_key": CVE, "asset_name": "lapt-fili-0045"}


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    link._cache.clear()


def _row(fid: str, value: str, *assets: str) -> dict[str, Any]:
    return {
        "finding_id": fid,
        "finding_type": "cve",
        "finding_value": value,
        "finding_assets": [{"asset_id": f"a-{a}", "asset_name": a} for a in assets],
    }


class _Resp:
    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        return self._body


def _stub(
    monkeypatch: pytest.MonkeyPatch, rows: Any, err: Any = None, creds: Any = ("https://aev.example", {})
) -> list[Any]:
    calls: list[Any] = []

    async def user_creds(_db: Any, user_id: str, provider: str, **kw: Any) -> Any:
        calls.append(("creds", user_id, provider, kw))
        return creds

    async def api_call(_base: str, _headers: Any, method: str, path: str, _action: str, **kw: Any) -> Any:
        calls.append(("api", method, path, kw.get("json")))
        return (None, err) if err else (_Resp({"content": rows}), None)

    monkeypatch.setattr(product_credentials, "user_creds", user_creds)
    monkeypatch.setattr(_common, "_api", api_call)
    return calls


async def test_the_same_cve_on_the_same_asset_links_to_its_openaev_page(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub(monkeypatch, [_row("other", CVE, "srv-01"), _row("aev-1", CVE, "LAPT-FILI-0045", "srv-02")])
    url = await link.openaev_finding_url(cast(AsyncSession, None), FINDING, USER)
    assert url == "https://aev.example/admin/findings/aev-1"
    assert calls[0][:3] == ("creds", USER, "openaev")
    method, path, body = calls[1][1:]
    assert (method, path) == ("post", "/api/findings/search")
    values = [f["values"] for f in body["filterGroup"]["filters"]]
    assert ["cve"] in values and [CVE] in values
    # Kept per viewer: a reload calls OpenAEV no more.
    assert await link.openaev_finding_url(cast(AsyncSession, None), FINDING, USER) == url
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("finding", "rows"),
    [
        (
            {**FINDING, "finding_key": "ssh-weak-cipher", "main_value": "Weak SSH cipher"},
            [_row("x", CVE, "lapt-fili-0045")],
        ),
        ({**FINDING, "asset_name": None}, [_row("x", CVE, "lapt-fili-0045")]),
    ],
)
async def test_no_cve_or_no_asset_calls_nothing(monkeypatch: pytest.MonkeyPatch, finding: Any, rows: Any) -> None:
    calls = _stub(monkeypatch, rows)
    assert await link.openaev_finding_url(cast(AsyncSession, None), finding, USER) is None
    assert calls == []


@pytest.mark.parametrize(
    ("rows", "err", "creds"),
    [
        ([_row("x", CVE, "srv-01")], None, ("https://aev.example", {})),  # another asset only
        ([_row("x", "CVE-2020-0001", "lapt-fili-0045")], None, ("https://aev.example", {})),  # another CVE
        (None, "HTTP 500", ("https://aev.example", {})),
        ([_row("x", CVE, "lapt-fili-0045")], None, None),  # OpenAEV not connected for the viewer
    ],
)
async def test_no_match_a_failed_read_or_no_connection_is_no_link(
    monkeypatch: pytest.MonkeyPatch, rows: Any, err: Any, creds: Any
) -> None:
    _stub(monkeypatch, rows, err, creds)
    assert await link.openaev_finding_url(cast(AsyncSession, None), FINDING, USER) is None


async def test_the_route_adds_the_openaev_link_or_null(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    async def _finding(_db: Any, _org: Any, finding_id: Any) -> dict[str, Any]:
        return {**FINDING, "id": str(finding_id)}

    async def _crq(_db: Any, _found: Any) -> None:
        return None

    answers: list[str | None] = ["https://aev.example/admin/findings/aev-1", None]

    async def _aev(_db: Any, _found: Any, user_id: str) -> str | None:
        assert user_id == USER
        return answers.pop(0)

    monkeypatch.setattr(api, "get_primary", _primary)
    monkeypatch.setattr(findings_service, "get_finding", _finding)
    monkeypatch.setattr(crq_link, "opencrq_finding_url", _crq)
    monkeypatch.setattr(link, "openaev_finding_url", _aev)

    async def _bases(_db: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr("app.services.inventory.record_links.link_bases", _bases)
    user = cast(Any, SimpleNamespace(id=USER))
    first = await api.get_exposure_finding(uuid.uuid4(), db=cast(AsyncSession, None), user=user)
    assert first["openaev"] == {"url": "https://aev.example/admin/findings/aev-1"}
    second = await api.get_exposure_finding(uuid.uuid4(), db=cast(AsyncSession, None), user=user)
    assert second["openaev"] is None
