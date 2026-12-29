# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#5508: a passive read labelled active, or an undated passive pass, never resolves a case."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import close_cancel, validation_record
from tests.test_ctem_exposure_source_age_4303 import NOW, _case, _Session


@pytest.fixture(autouse=True)
def _no_close_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """A resolving pass cancels the case's work (#3337): stubbed, the fake session holds no rows."""

    async def _cancel(_db: Any, _case: Any, **_kw: Any) -> int:
        return 0

    monkeypatch.setattr(close_cancel, "cancel_on_close", _cancel)


async def _pass(case: Any, session: _Session | None = None, **kwargs: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "provider": "defender",
        "kind": "validation",
        "ref": "check-1",
        "result": "not_exposed",
        "conclusive": True,
        "now": NOW,
    }
    params.update(kwargs)
    await validation_record.record_validation(session or _Session(), case, **params)  # type: ignore[arg-type]
    entry: dict[str, Any] = case.validations[-1]
    return entry


@pytest.mark.asyncio
async def test_an_undated_passive_pass_is_inconclusive_and_the_case_stays_open() -> None:
    case = _case()
    entry = await _pass(case, source_mode="passive")
    assert entry["conclusive"] is False
    assert entry["result"] == "inconclusive"
    assert entry["reported_result"] == "not_exposed"
    assert "no source observation date" in entry["not_conclusive_reason"]
    assert case.state == "remediating"


@pytest.mark.asyncio
async def test_an_old_passive_pass_is_inconclusive() -> None:
    case = _case()
    entry = await _pass(case, source_mode="passive", observed_at=(NOW - timedelta(days=30)).isoformat())
    assert entry["conclusive"] is False
    assert "30 days ago" in entry["not_conclusive_reason"]
    assert case.state == "remediating"


@pytest.mark.asyncio
async def test_a_fresh_passive_pass_still_resolves() -> None:
    case = _case()
    entry = await _pass(case, source_mode="passive", observed_at=(NOW - timedelta(days=1)).isoformat())
    assert entry["conclusive"] is True
    assert case.state == "resolved"


@pytest.mark.asyncio
async def test_an_inventory_read_labelled_active_is_recorded_passive_and_never_resolves_undated() -> None:
    case = _case()
    session = _Session()
    entry = await _pass(
        case, session, ref="advanced-hunting-DeviceTvmSecureConfigurationAssessment", source_mode="active"
    )
    assert entry["source_mode"] == "passive"
    assert "hunting" in entry["source_mode_corrected"]
    assert entry["conclusive"] is False
    assert case.state == "remediating"
    events = [row for row in session.added if isinstance(row, CtemCaseEvent) and row.kind == "validation"]
    assert events and "recorded passive, not active" in (events[0].reason or "")


@pytest.mark.asyncio
async def test_the_ref_timestamp_is_the_observation_date() -> None:
    case = _case()
    session = _Session()
    entry = await _pass(
        case, session, ref="inventory-edr-sync-2026-12-08T06:46:30Z", source_mode="active", result="failed"
    )
    assert entry["observed_at"] == "2026-12-08T06:46:30+00:00"
    assert entry["observed_at_derived"] == "ref"
    assert entry["source_mode"] == "passive"
    events = [row for row in session.added if isinstance(row, CtemCaseEvent) and row.kind == "validation"]
    assert "no observation date" not in (events[0].reason or "")
    assert "read from the reference" in (events[0].reason or "")


@pytest.mark.asyncio
async def test_a_recent_inventory_sync_ref_pass_resolves_as_passive() -> None:
    case = _case()
    entry = await _pass(case, ref="inventory-edr-sync-2026-12-08T06:46:30Z", source_mode="active")
    assert entry["source_mode"] == "passive"
    assert entry["conclusive"] is True
    assert case.state == "resolved"


@pytest.mark.asyncio
async def test_a_simulation_run_stays_active() -> None:
    case = _case()
    entry = await _pass(case, provider="openaev", ref="3f1c2a40-5b6d-4e7f-8a9b-0c1d2e3f4a5b", source_mode="active")
    assert entry["source_mode"] == "active"
    assert "source_mode_corrected" not in entry
    assert case.state == "resolved"


def test_markers_and_ref_timestamps() -> None:
    assert validation_record.passive_read_marker("defender", "validation", "kql-query-1") == "kql"
    assert validation_record.passive_read_marker("openaev", "retest", "scan-42") is None
    found = validation_record.observed_at_from_ref("x-2026-12-14T06:46Z")
    assert found is not None and found.isoformat() == "2026-12-14T06:46:00+00:00"
    assert validation_record.observed_at_from_ref("no-time-here") is None


@pytest.mark.asyncio
async def test_the_tool_answer_names_the_correction() -> None:
    from app.services.builtin_tools import ctem_cases as ctem_tools

    case = _case()
    await _pass(case, ref="inventory-edr-sync-2026-12-08T06:46:30Z", source_mode="active")
    shown = ctem_tools._recorded_validation(case, "defender", "inventory-edr-sync-2026-12-08T06:46:30Z")
    assert shown is not None
    assert shown["source_mode"] == "passive"
    assert shown["observed_at_derived"] == "ref"
    assert "source_mode_corrected" in shown
