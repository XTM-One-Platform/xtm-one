"""The cases list reads less per request (#3164): one profile parse per version, signal evidence keys only."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_signal import CtemSignal
from app.services import ctem_cases_view as view_of
from app.services import organization_context as oc

NOW = datetime.now(UTC)


def _row(version: int, profile: dict[str, Any], row_id: uuid.UUID | None = None) -> Any:
    return SimpleNamespace(id=row_id or uuid.uuid4(), version=version, profile=profile)


def test_a_saved_version_is_parsed_once_and_a_new_version_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    parsed: list[Any] = []
    real = oc.parse_profile

    def _counting(raw: Any) -> Any:
        parsed.append(raw)
        return real(raw)

    monkeypatch.setattr(oc, "parse_profile", _counting)
    monkeypatch.setattr(oc, "_PARSED", {})
    first = _row(3, {"ticketing": {"integration": "jira-1", "project": "ITS"}})
    assert oc.cached_profile(first).ticketing.integration == "jira-1"
    assert oc.cached_profile(first).ticketing.integration == "jira-1"
    assert len(parsed) == 1
    # A save inserts the next version: it is parsed, never answered from the older one.
    second = _row(4, {"ticketing": {"integration": "", "project": ""}}, row_id=uuid.uuid4())
    assert oc.cached_profile(second).ticketing.integration == ""
    assert len(parsed) == 2
    # The cache stays bounded on a long worker.
    for n in range(20):
        oc.cached_profile(_row(10 + n, {}))
    assert len(oc._PARSED) <= oc._PARSED_MAX


def test_a_row_without_a_version_is_parsed_each_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oc, "_PARSED", {})
    profile: dict[str, Any] = {"ticketing": {"integration": "", "project": ""}}
    double = SimpleNamespace(organization_id=uuid.uuid4(), profile=profile)
    assert oc.cached_profile(double).ticketing.integration == ""
    profile["ticketing"] = {"integration": "jira-1", "project": "ITS"}
    assert oc.cached_profile(double).ticketing.integration == "jira-1"
    assert oc._PARSED == {}


def _signal(**kw: Any) -> CtemSignal:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "trigger_path": "relevant_threat",
        "lens": "world",
        "source_provider": "opencti",
        "subject_kind": "threat",
        "subject_ref": "intrusion-set--1",
        "subject_label": "Campaign",
        "source_external_id": "vulnerability--1:org-1",
        "first_seen_at": NOW,
        "evidence": {
            "link": "https://cti.example/v/1",
            "opencti_id": "vulnerability--1",
            "decision": {"blob": "x" * 5000},
        },
    }
    base.update(kw)
    return CtemSignal(**base)


class _ColumnRow(SimpleNamespace):
    """A result row as ``select(columns...)`` answers it: attributes plus ``_mapping``."""

    @property
    def _mapping(self) -> dict[str, Any]:
        return dict(vars(self))


def _as_selected(signal: CtemSignal) -> _ColumnRow:
    fields = {name: getattr(signal, name) for name in view_of._DETAIL_COLUMNS}
    evidence = signal.evidence or {}
    keys = {f"evidence_{k}": evidence.get(k) for k in view_of._DETAIL_EVIDENCE_KEYS}
    return _ColumnRow(**fields, **keys)


async def test_signal_details_select_the_evidence_keys_and_answer_the_same_detail() -> None:
    signals = [
        _signal(),
        _signal(source_provider="openaev", source_external_id="f-1", evidence={"source_issue": "openaev:f-1"}),
        _signal(source_provider="openaev", source_external_id="s-1", evidence={"platform_url": "https://aev/s/1"}),
        _signal(source_provider="opencrq", evidence={"link": "https://crq.example/a/1"}),
        _signal(evidence=None, source_external_id="plain"),
    ]
    seen: list[str] = []

    class _Db:
        async def execute(self, query: Any) -> Any:
            seen.append(str(query))
            return SimpleNamespace(all=lambda: [_as_selected(s) for s in signals])

    details = await view_of.signal_details(_Db(), {f"signal:{s.id}" for s in signals})
    # Read results identical to the whole-row reading.
    assert details == {f"signal:{s.id}": view_of.signal_detail(s) for s in signals}
    # The evidence JSON is never selected whole: only the keys a row names.
    assert "ctem_signals.evidence ->>" in seen[0] or "ctem_signals.evidence[" in seen[0] or "->>" in seen[0]
    assert ", ctem_signals.evidence," not in seen[0] and not seen[0].rstrip().endswith("ctem_signals.evidence")
