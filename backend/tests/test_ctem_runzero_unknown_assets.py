# SPDX-License-Identifier: Apache-2.0

"""runZero assets no other inventory source knows as path 7 signals (#3929): fields, source, evaluation."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.integrations.providers.runzero import signals as unknown
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals import source_paths

ORG = uuid.UUID("00000000-0000-0000-0000-0000000000aa")


def _finding(**over: Any) -> dict[str, Any]:
    base = unknown.finding_of(
        "rz-1",
        "printer-3.corp.example",
        {"ip": ["10.0.0.7"], "mac": ["aa:bb:cc:dd:ee:ff"]},
        {"hostname": "printer-3", "ip": ["10.0.0.7"], "os_family": "linux", "last_seen": "2026-12-05T10:00:00+00:00"},
    )
    return {**base, **over}


def test_an_unknown_asset_is_a_path_7_signal_named_by_its_runzero_id_and_identity_keys() -> None:
    fields = unknown.unknown_asset_fields(_finding())
    assert fields is not None
    assert fields["external_id"] == "unknown:rz-1"
    assert fields["ref"] == fields["label"] == "printer-3.corp.example"
    evidence = fields["evidence"]
    assert evidence["event"] == "runzero_unknown_asset"
    assert evidence["runzero_asset_id"] == "rz-1"
    assert evidence["addresses"] == ["10.0.0.7"]
    assert evidence["assets"] == ["printer-3.corp.example", "rz-1", "ip:10.0.0.7", "mac:aa:bb:cc:dd:ee:ff"]
    assert evidence["os_family"] == "linux" and evidence["hostname"] == "printer-3"


def test_an_asset_without_its_runzero_id_is_not_recorded() -> None:
    assert unknown.unknown_asset_fields(_finding(runzero_id="")) is None
    assert unknown.unknown_asset_fields(_finding(external_id="")) is None


def test_an_asset_with_no_name_reads_as_its_runzero_id() -> None:
    fields = unknown.unknown_asset_fields(_finding(name=""))
    assert fields is not None and fields["ref"] == "rz-1"


def test_the_spec_records_on_path_7_lens_outside_subject_asset() -> None:
    spec = unknown.UNKNOWN_ASSETS
    assert (spec.provider, spec.trigger_path, spec.lens, spec.subject_kind, spec.source_kind) == (
        "runzero",
        "surface_drift",
        "outside",
        "asset",
        "sync",
    )
    assert ctem_signals.PATH_CATALOG[spec.trigger_path][1] == spec.lens


def test_the_runzero_source_is_on_path_7_off_by_default_and_bound_when_connected() -> None:
    (source,) = [s for s in source_paths.PATH_SOURCES["surface_drift"] if s.provider == "runzero"]
    assert source.kind == "sync" and source.default_on is False
    assert ("runzero", "sync") in sources.sync_pairs({"runzero": {"i-1"}})
    assert ctem_signals.provider_name("runzero") == "runZero"
    # #2436: off until included, so the exclusion map of an empty profile names it.
    assert sources.is_excluded(sources.parse_excluded(None), "surface_drift", "runzero", "sync")


class _Db:
    async def flush(self) -> None:
        return None


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    from app.core.config import settings
    from app.services.ctem.sources import code_findings as ctem_code_findings

    calls: list[dict[str, Any]] = []

    async def _record(db: Any, findings: Any, *, organization_id: Any, spec: Any) -> dict[str, int]:
        calls.append({"findings": findings, "organization_id": organization_id, "spec": spec})
        return {"recorded": len(findings[unknown.GROUP]), "closed": 0}

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _self: False), raising=False)
    monkeypatch.setattr(ctem_code_findings, "record_findings", _record)
    return calls


def _sources_state(monkeypatch: pytest.MonkeyPatch, excluded: dict[str, set[tuple[str, ...]]]) -> None:
    async def _excluded(_db: Any, _org: Any) -> dict[str, set[tuple[str, ...]]]:
        return excluded

    monkeypatch.setattr(sources, "excluded_sources", _excluded)


async def test_the_evaluation_records_nothing_while_the_source_is_off(
    monkeypatch: pytest.MonkeyPatch, recorded: list[dict[str, Any]]
) -> None:
    _sources_state(monkeypatch, sources.parse_excluded(None))

    async def _never(_db: Any, _org: Any) -> list[dict[str, Any]]:
        raise AssertionError("the inventory is not read while the source is off")

    monkeypatch.setattr(unknown, "unknown_assets", _never)
    assert await unknown.evaluate(_Db(), ORG) == {"recorded": 0, "closed": 0, "unknown": 0}  # type: ignore[arg-type]
    assert recorded == []


async def test_the_evaluation_records_the_unknown_assets_once_included(
    monkeypatch: pytest.MonkeyPatch, recorded: list[dict[str, Any]]
) -> None:
    _sources_state(monkeypatch, {})

    async def _found(_db: Any, _org: Any) -> list[dict[str, Any]]:
        return [_finding()]

    monkeypatch.setattr(unknown, "unknown_assets", _found)
    counts = await unknown.evaluate(_Db(), ORG)  # type: ignore[arg-type]
    assert counts == {"recorded": 1, "closed": 0, "unknown": 1}
    (call,) = recorded
    assert call["spec"] is unknown.UNKNOWN_ASSETS and call["organization_id"] == ORG
    assert [f["external_id"] for f in call["findings"][unknown.GROUP]] == ["unknown:rz-1"]


async def test_an_empty_read_still_runs_so_the_known_ones_close(
    monkeypatch: pytest.MonkeyPatch, recorded: list[dict[str, Any]]
) -> None:
    """Every runZero asset now known elsewhere: the gone keys of the one group close their case members."""
    _sources_state(monkeypatch, {})

    async def _none(_db: Any, _org: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(unknown, "unknown_assets", _none)
    await unknown.evaluate(_Db(), ORG)  # type: ignore[arg-type]
    (call,) = recorded
    assert call["findings"] == {unknown.GROUP: []}


async def test_over_the_cap_nothing_is_recorded(
    monkeypatch: pytest.MonkeyPatch, recorded: list[dict[str, Any]]
) -> None:
    _sources_state(monkeypatch, {})

    async def _many(_db: Any, _org: Any) -> list[dict[str, Any]]:
        return [_finding(external_id=f"unknown:{i}", runzero_id=str(i)) for i in range(unknown.MAX_UNKNOWN + 1)]

    monkeypatch.setattr(unknown, "unknown_assets", _many)
    counts = await unknown.evaluate(_Db(), ORG)  # type: ignore[arg-type]
    assert counts == {"recorded": 0, "closed": 0, "unknown": unknown.MAX_UNKNOWN + 1}
    assert recorded == []


async def test_a_failure_never_raises(monkeypatch: pytest.MonkeyPatch, recorded: list[dict[str, Any]]) -> None:
    _sources_state(monkeypatch, {})

    async def _broken(_db: Any, _org: Any) -> list[dict[str, Any]]:
        raise RuntimeError("database gone")

    monkeypatch.setattr(unknown, "unknown_assets", _broken)
    assert (await unknown.evaluate(_Db(), ORG))["recorded"] == 0  # type: ignore[arg-type]
