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

"""Exposure evidence names its source mode and observation date; a stale passive read proves nothing (#4303)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import builtin_agents as ba
from app.api.v1.ctem_cases import CaseValidation
from app.core.config import Settings
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import validation_record

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def _case(state: str = "remediating") -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Exposed management port",
        remediation_kind="config",
        keys=["cve:CVE-2026-0001"],
        pinned_issues=[],
        state=state,
        state_since=NOW,
        validations=[],
    )


class _Session:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def execute(self, *_args: Any) -> Any:
        """The closed issues a reopening reads (#7484): this case has none."""
        return SimpleNamespace(scalars=lambda: [])


async def _record(case: CtemCase, session: _Session | None = None, **kwargs: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "provider": "openaev",
        "kind": "retest",
        "ref": "finding-1",
        "result": "failed",
        "conclusive": True,
        "evidence_type": "exposure",
        "now": NOW,
    }
    params.update(kwargs)
    await validation_record.record_validation(session or _Session(), case, **params)  # type: ignore[arg-type]
    return case.validations[-1]


def test_the_bound_is_a_setting_of_seven_days() -> None:
    assert Settings.model_fields["ctem_passive_exposure_max_age_days"].default == 7


@pytest.mark.asyncio
async def test_a_passive_read_observed_30_days_ago_is_not_conclusive_with_its_age() -> None:
    case = _case()
    session = _Session()
    entry = await _record(case, session, source_mode="passive", observed_at=(NOW - timedelta(days=30)).isoformat())
    assert entry["conclusive"] is False
    assert entry["result"] == "failed"
    assert entry["source_mode"] == "passive"
    assert entry["observed_at"].startswith("2026-11-08")
    assert "30 days ago" in entry["not_conclusive_reason"]
    assert "7-day bound" in entry["not_conclusive_reason"]
    # The case state follows today's behaviour: an open case stays where a failed read puts it.
    assert case.state == "remediating"
    # The history event names the source and why the read proves nothing.
    events = [row for row in session.added if isinstance(row, CtemCaseEvent) and row.kind == "validation"]
    assert events and "source passive, observed 2026-11-08" in (events[0].reason or "")
    assert "30 days ago" in (events[0].reason or "")


@pytest.mark.asyncio
async def test_a_passive_read_with_no_observation_date_is_not_conclusive() -> None:
    case = _case()
    entry = await _record(case, source_mode="passive")
    assert entry["conclusive"] is False
    assert "observed_at" not in entry
    assert "no source observation date" in entry["not_conclusive_reason"]


@pytest.mark.asyncio
async def test_a_recent_passive_read_stays_conclusive() -> None:
    case = _case()
    entry = await _record(case, source_mode="passive", observed_at=(NOW - timedelta(days=2)).isoformat())
    assert entry["conclusive"] is True
    assert "not_conclusive_reason" not in entry


@pytest.mark.asyncio
async def test_a_fresh_active_read_keeps_todays_behaviour() -> None:
    case = _case()
    entry = await _record(case, source_mode="active", observed_at=(NOW - timedelta(hours=1)).isoformat())
    assert entry["result"] == "failed"
    assert entry["conclusive"] is True
    assert entry["source_mode"] == "active"
    assert "not_conclusive_reason" not in entry


@pytest.mark.asyncio
async def test_an_old_active_read_is_not_bounded() -> None:
    case = _case()
    entry = await _record(case, source_mode="active", observed_at=(NOW - timedelta(days=30)).isoformat())
    assert entry["conclusive"] is True


@pytest.mark.asyncio
async def test_an_exposure_read_with_no_source_mode_keeps_todays_behaviour() -> None:
    case = _case()
    entry = await _record(case)
    assert entry["conclusive"] is True
    assert "source_mode" not in entry


@pytest.mark.asyncio
async def test_a_stale_passive_read_still_reopens_a_resolved_case() -> None:
    # Conservative direction: the state effect of a failed read is unchanged, only its proof value.
    case = _case(state="resolved")
    entry = await _record(case, source_mode="passive")
    assert entry["conclusive"] is False
    assert case.state != "resolved"


@pytest.mark.asyncio
async def test_the_bound_follows_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "ctem_passive_exposure_max_age_days", 60)
    case = _case()
    entry = await _record(case, source_mode="passive", observed_at=(NOW - timedelta(days=30)).isoformat())
    assert entry["conclusive"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"source_mode": "cached"}, "unknown source_mode"),
        ({"observed_at": "last tuesday"}, "not an ISO-8601"),
        ({"observed_at": (NOW + timedelta(days=2)).isoformat()}, "in the future"),
    ],
)
async def test_a_bad_source_is_refused(kwargs: dict[str, Any], match: str) -> None:
    case = _case()
    with pytest.raises(rules.CaseRuleError, match=match):
        await _record(case, **kwargs)
    assert case.validations == []


def test_observed_at_reads_a_date_a_z_time_and_a_naive_time_as_utc() -> None:
    assert validation_record.parse_observed_at("2026-12-01") == datetime(2026, 12, 1, tzinfo=UTC)
    assert validation_record.parse_observed_at("2026-12-01T10:00:00Z") == datetime(2026, 12, 1, 10, tzinfo=UTC)
    assert validation_record.parse_observed_at("2026-12-01T10:00:00") == datetime(2026, 12, 1, 10, tzinfo=UTC)
    assert validation_record.parse_observed_at("") is None


def test_the_api_body_takes_the_source() -> None:
    body = CaseValidation(
        provider="openaev",
        ref="finding-1",
        result="failed",
        evidence_type="exposure",
        source_mode="passive",
        observed_at="2026-11-08T00:00:00Z",
    )
    assert body.source_mode == "passive"
    assert body.observed_at == datetime(2026, 11, 8, tzinfo=UTC)


def test_the_tool_description_no_longer_says_every_exposure_read_is_conclusive() -> None:
    import inspect

    from app.services.builtin_tools import ctem_cases as ctem_tools

    source = inspect.getsource(ctem_tools)
    assert "exposure: endpoints below it (failed, conclusive)." not in source
    assert '"source_mode": {' in source and '"observed_at": {' in source


def test_the_case_loop_and_retest_prompts_carry_the_active_first_and_passive_age_rules() -> None:
    rule = ba.CTEM_EXPOSURE_SOURCE_RULE
    assert "the latest active result is the one that holds" in rule
    assert "say so in the case note with its observation age" in rule
    assert "Never write that an exposure is re-confirmed from passive evidence alone" in rule
    assert "active scan of the same window is inconclusive or negative" in rule
    assert rule in ba.CTEM_F1_CASE_ASSIGNMENT["prompt"]
    assert rule in ba.CTEM_F2_CASE_ASSIGNMENT["prompt"]
    retests = [
        a["prompt"]
        for a in ba.CTEM_F1_ASSIGNMENTS
        if (a.get("trigger_config") or {}).get("correlation_prefix") == "ctem:f1:retest:"
    ]
    assert retests and all(rule in prompt for prompt in retests)
