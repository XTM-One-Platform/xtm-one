# SPDX-License-Identifier: Apache-2.0
"""Any source declared an EDR is a sensor, whatever its name (#6760)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.services import source_types
from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import sensor_coverage as coverage

NOW = datetime(2026, 12, 26, 7, 0, tzinfo=UTC)
LIMIT = NOW - timedelta(days=14)
#: The four sources the module listed before the catalog decided.
LISTED_BEFORE = ("defender", "crowdstrike", "sentinelone", "tanium")
INVENTED = "acme_sensor"


@pytest.fixture(autouse=True)
def invented_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(PROVIDER_CATALOG, INVENTED, {"name": "Acme Sensor", "integration_types": ["edr"]})
    monkeypatch.setitem(PROVIDER_CATALOG, "acme_cmdb", {"name": "Acme CMDB", "integration_types": ["cmdb"]})
    monkeypatch.setitem(PROVIDER_CATALOG, "acme_untyped", {"name": "Acme"})


def _record(source: str, *, days: int = 1, fields: dict[str, Any] | None = None) -> Any:
    seen = NOW - timedelta(days=days)
    return SimpleNamespace(
        id=uuid.uuid4(), name="srv-01", source=source, asset_id=None, last_seen_at=seen, fields=fields or {}
    )


def _details(record: Any) -> list[str]:
    return [d for _, d, _ in coverage.findings([record], {}, now=NOW, stale_days=14)]


def test_every_source_listed_before_is_still_a_sensor() -> None:
    assert set(LISTED_BEFORE) <= set(coverage.edr_sources())


@pytest.mark.parametrize("source", [*LISTED_BEFORE, INVENTED])
def test_a_device_the_source_reports_is_covered_then_silent(source: str) -> None:
    assert _details(_record(source)) == []
    assert _details(_record(source.upper())) == []
    assert _details(_record(source, days=20)) == ["sensor_silent"]
    assert _details(_record(source, fields={"sensor_status": "silent"})) == ["sensor_silent"]


@pytest.mark.parametrize("source", ["intune", "acme_cmdb", "acme_untyped", "a-source-nothing-declares"])
def test_a_source_that_declares_no_sensor_covers_nothing(source: str) -> None:
    assert source not in coverage.edr_sources()
    assert _details(_record(source)) == ["no_sensor"]


@pytest.mark.parametrize("source", [*LISTED_BEFORE, INVENTED])
def test_a_silent_sensor_with_no_other_source_is_handed_to_the_stale_path(source: str) -> None:
    device = f"asset:{uuid.uuid4()}"
    seen = NOW - timedelta(days=20)
    context = rescope.CoverageContext(sensor_seen={device: seen}, agents={}, device_seen={device: ((source, seen),)})
    verdict = rescope._edr_only_stale(SimpleNamespace(id=None), device, seen, context, LIMIT, 14)
    assert verdict is not None and verdict.reason == rescope.HANDED_TO_STALE
    assert f"sensor {source} last seen" in verdict.evidence


@pytest.mark.parametrize("source", [*LISTED_BEFORE, INVENTED])
def test_the_sensor_of_a_host_named_gap_is_the_edr_record_of_the_host(source: str) -> None:
    dates = ((source, NOW - timedelta(days=30)), ("intune", NOW - timedelta(days=1)))
    context = rescope.CoverageContext(sensor_seen={}, agents={}, device_seen={"srv-01": dates})
    verdict = rescope._decide_asset_gap(SimpleNamespace(id=None), "srv-01", context, LIMIT, 14)
    assert verdict.holds and verdict.reason == rescope.STILL_UNCOVERED


def test_the_types_are_read_live_from_the_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(PROVIDER_CATALOG, INVENTED)
    assert INVENTED not in source_types.sources_typed(source_types.EDR)
