# SPDX-License-Identifier: Apache-2.0

"""#5173: a sync's findings layer is written before the asset lock, so a busy lock never loses the read."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_code_findings as ccf
from app.services import exposure_findings as ef
from app.services import organization_context_import as imp

ORG = uuid.uuid4()


def _plan(**kw: Any) -> imp.ImportPlan:
    plan = imp.ImportPlan(section="assets", source=kw.pop("source", "defender"), source_total=None, read=0)
    for k, v in kw.items():
        setattr(plan, k, v)
    return plan


@pytest.fixture
def layer_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def _committed(**kwargs: Any) -> ef.RecordResult:
        calls.append(kwargs)
        return ef.RecordResult(written=sum(len(r) for r in kwargs["rows"].values()))

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    async def _iid(_db: Any, _source: str, _user: Any) -> str:
        return "iid-1"

    monkeypatch.setattr(ef, "record_committed", _committed)
    monkeypatch.setattr("app.services.organizations.get_primary", _primary)
    monkeypatch.setattr(imp, "_findings_integration_id", _iid)
    return calls


def test_record_layer_answers_counts_and_kept(
    layer_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ef, "rows_of_read", lambda f, _fields, trigger_path: ({"dev-1": [object(), object()]}, {}))
    got = asyncio.run(ccf.record_layer({"dev-1": [{}, {}]}, organization_id=ORG, spec=ccf.DEFENDER_TVM))
    assert got == {"layer_written": 2, "layer_kept": True}
    assert layer_calls[0]["provider"] == ccf.DEFENDER_TVM.provider


def test_record_layer_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("bad row")

    monkeypatch.setattr(ef, "rows_of_read", _boom)
    got = asyncio.run(ccf.record_layer({"dev-1": [{}]}, organization_id=ORG, spec=ccf.DEFENDER_TVM))
    assert got["layer_errors"] == 1
    assert "RuntimeError" in got["layer_error"]


def test_keep_findings_layer_writes_once(layer_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ef, "rows_of_read", lambda f, _fields, trigger_path: ({"dev-1": [object()]}, {}))
    plan = _plan(findings={"dev-1": [{"cve": "CVE-2026-1"}]})
    asyncio.run(imp.keep_findings_layer(None, plan, user_id="u"))  # type: ignore[arg-type]
    asyncio.run(imp.keep_findings_layer(None, plan, user_id="u"))  # type: ignore[arg-type]
    assert len(layer_calls) == 1
    assert layer_calls[0]["integration_id"] == "iid-1"
    assert plan.findings_recorded == {"layer_written": 1, "layer_kept": True}


def test_keep_findings_layer_skips_error_and_empty(layer_calls: list[dict[str, Any]]) -> None:
    asyncio.run(imp.keep_findings_layer(None, _plan(findings={}), user_id="u"))  # type: ignore[arg-type]
    asyncio.run(
        imp.keep_findings_layer(None, _plan(findings={"d": [{}]}, error="defender: 403"), user_id="u")  # type: ignore[arg-type]
    )
    assert layer_calls == []


def test_record_findings_does_not_rewrite_a_kept_layer(
    layer_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The routing after the lock leaves the layer alone (layer_kept): one write per read, before the lock."""
    monkeypatch.setattr(ef, "rows_of_read", lambda f, _fields, trigger_path: ({"dev-1": [object()]}, {}))
    got = asyncio.run(
        ccf.record_findings(
            None,  # type: ignore[arg-type]
            {"dev-1": [{}]},
            organization_id=ORG,
            spec=ccf.GITHUB,  # layer only: returns right after the layer step
            layer_committed=True,
            layer_kept=True,
        )
    )
    assert layer_calls == []
    assert "layer_written" not in got
