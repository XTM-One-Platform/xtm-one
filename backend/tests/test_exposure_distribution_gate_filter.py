# SPDX-License-Identifier: Apache-2.0

"""The gate filter of the findings destinations (#5062, Sam 11 Dec 2026): off by default, every finding the
card's other filters select leaves; on, only the findings whose signal passed the gates and joined a case
leave, and the rest is a counted ``not_a_case`` skip, never silent."""

from __future__ import annotations

from typing import Any

import pytest

from app.services import exposure_destinations as dest
from app.services import exposure_distribution as distribution
from app.services import exposure_findings


def test_the_box_is_off_unless_saved_true() -> None:
    assert dest.clean_filters("opencti", {}) == {}
    assert "finding_cases_only" not in dest.clean_filters("opencrq", {"finding_cases_only": "yes"})
    assert dest.clean_filters("openaev", {"finding_cases_only": True})["finding_cases_only"] is True
    assert "finding_cases_only" in dest.filter_keys("opencti")
    assert distribution.cases_only({"finding_cases_only": True})
    assert not distribution.cases_only({})
    assert not distribution.cases_only(None)


@pytest.mark.asyncio
async def test_off_keeps_every_finding_without_reading_the_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_a: Any, **_k: Any) -> set[str]:
        raise AssertionError("the cases are read only with the box on")

    monkeypatch.setattr(exposure_findings, "case_backed", never)
    rows = [{"id": "a", "source_provider": "github", "external_id": "1"}]
    kept, excluded = await distribution.gate_filter(object(), "org", rows, {})
    assert kept == rows
    assert excluded == 0


@pytest.mark.asyncio
async def test_on_keeps_the_case_backed_findings_and_counts_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    async def backed(_db: Any, _org: Any, findings: Any) -> set[str]:
        return {"b"}

    monkeypatch.setattr(exposure_findings, "case_backed", backed)
    rows = [
        {"id": "a", "source_provider": "github", "external_id": "1"},
        {"id": "b", "source_provider": "defender", "external_id": "2"},
        {"id": "c", "source_provider": "defender", "external_id": ""},
    ]
    kept, excluded = await distribution.gate_filter(object(), "org", rows, {"finding_cases_only": True})
    assert [f["id"] for f in kept] == ["b"]
    assert excluded == 2


class _Result:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, str]]:
        return self._rows


class _Db:
    """Answers the signals that joined a case, as ``(lower(provider), source_external_id)`` pairs."""

    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self.rows = rows
        self.calls = 0

    async def execute(self, _stmt: Any) -> _Result:
        self.calls += 1
        return _Result(self.rows)


@pytest.mark.asyncio
async def test_a_finding_is_case_backed_by_its_signal_of_the_same_source_and_external_id() -> None:
    db = _Db([("defender", "dev-1|CVE-2026-1"), ("github", "alert-7")])
    findings = [
        {"id": "f1", "source_provider": "Defender", "external_id": "dev-1|CVE-2026-1"},
        {"id": "f2", "source_provider": "defender", "external_id": "dev-2|CVE-2026-1"},
        {"id": "f3", "source_provider": "github", "external_id": "alert-7"},
        {"id": "f4", "source_provider": "github", "external_id": None},
    ]
    assert await exposure_findings.case_backed(db, "org", findings) == {"f1", "f3"}  # type: ignore[arg-type]
    assert db.calls == 1


@pytest.mark.asyncio
async def test_no_finding_with_an_external_id_reads_nothing() -> None:
    db = _Db([])
    assert await exposure_findings.case_backed(db, "org", [{"id": "f", "external_id": ""}]) == set()  # type: ignore[arg-type]
    assert db.calls == 0
