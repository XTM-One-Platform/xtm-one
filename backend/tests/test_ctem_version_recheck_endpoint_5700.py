# SPDX-License-Identifier: Apache-2.0

"""#5700: a CVE signal parked ``version_not_verified`` is decided again once an endpoint source proves its version.

The four acceptance tests of the issue:

- a parked signal becomes a case (``version_basis`` ``below_fix``) once a Defender read wrote a row below the fix;
- a row at or above the fix discards it ``version_not_affected`` (#5238, unchanged);
- a Defender finding on the same CVE and device verifies the hop without an installed row;
- a read writing no versioned row for the matched product decides nothing again.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.inventory import sync as osync
from app.services.organization import profile as oc

TODAY = date(2026, 12, 15)
WORKSTATIONS = "Employee workstations"
LABEL = "Google Chrome"
FIX = "157.0.8103.50"
CVE = "CVE-2026-570001"


@pytest.fixture(autouse=True)
def _no_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "_platform_of_ref", lambda _ref: None)


def _device(name: str, *versions: str, finding: dict[str, set[str]] | None = None) -> pa.Reacher:
    reacher = pa.Reacher(
        name=name,
        keys={name.lower()},
        products={LABEL.lower(): LABEL, "windows": "Windows"},
        os_family="Windows",
        versioned={LABEL} if versions else set(),
        versions={LABEL: set(versions)} if versions else {},
        cve_versions=dict(finding or {}),
    )
    reacher.links.append((pa.Link(pa.primary_asset_key(WORKSTATIONS), "rule", ("used_by",)), "asset", name))
    return reacher


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": WORKSTATIONS, "criticality": "critical"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium"},
        }
    )


def _facts() -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="opencti",
        evidence={"software": [LABEL], "cve": CVE, "cvss": 8.8, "fixed_version": FIX},
    )


def _decide(*reachers: pa.Reacher) -> gate.Decision:
    index = pa.PrimaryAssetIndex(loaded=True, reachers=list(reachers))
    return gate.decide(_profile(), _facts(), primary_assets=index, today=TODAY)


# ── the gate, before and after the read ────────────────────────────────────


def test_a_parked_signal_becomes_a_case_once_a_row_below_the_fix_is_written() -> None:
    before = _decide(_device("WS-01"))
    assert before.record["reason_code"] == "version_not_verified"
    after = _decide(_device("WS-01", "156.0.8078.79"))
    assert after.record["reason_code"] not in {"version_not_verified", gate.VERSION_NOT_AFFECTED_CODE}
    hop = after.record["reconcile"]["primary_assets"][0]
    assert hop["version_verified"] is True
    assert hop["version_basis"] == "below_fix"


def test_a_row_at_or_above_the_fix_discards_it_not_affected() -> None:
    decision = _decide(_device("WS-02", FIX))
    assert decision.outcome == "discarded"
    assert decision.record["reason_code"] == gate.VERSION_NOT_AFFECTED_CODE


def test_an_endpoint_finding_on_the_same_cve_verifies_the_hop_without_an_installed_row() -> None:
    decision = _decide(_device("WS-03", finding={CVE: {"156.0.8078.79"}}))
    assert decision.record["reason_code"] not in {"version_not_verified", gate.VERSION_NOT_AFFECTED_CODE}
    hop = decision.record["reconcile"]["primary_assets"][0]
    assert hop["version_verified"] is True
    assert hop["version_basis"] == "below_fix"
    # The rule is bumped, so the 3044 retry pass also decides the held backlog again.
    assert gate.VERSION_RULE >= 5700


def test_a_finding_on_another_cve_or_at_the_fix_proves_nothing() -> None:
    other = _decide(_device("WS-04", finding={"CVE-2026-000001": {"156.0.1"}}))
    assert other.record["reason_code"] == "version_not_verified"
    fixed = _decide(_device("WS-05", finding={CVE: {FIX}}))
    assert fixed.record["reason_code"] == "version_not_verified"


def test_finding_versions_are_kept_by_cve_and_unknown_is_left_out() -> None:
    asset = uuid.uuid4()
    by_asset = {asset: pa.Reacher(name="WS-06")}
    pa._add_finding_versions(
        by_asset, [(asset, "cve-2026-570001", "156.0"), (asset, CVE, "unknown"), (uuid.uuid4(), CVE, "1")]
    )
    assert by_asset[asset].cve_versions == {CVE: {"156.0"}}


def test_the_endpoint_finding_providers_are_the_mdm_and_edr_sources() -> None:
    providers = pa.endpoint_finding_providers()
    assert {"defender", "intune"} <= providers
    assert "opencti" not in providers


# ── the recheck after an endpoint read ─────────────────────────────────────


def test_only_the_products_read_with_a_version_are_kept() -> None:
    software = {
        "dev-1": [{"product": LABEL, "version": "156.0.8078.79"}, {"product": "Notepad", "version": "unknown"}],
        "dev-2": [{"product": LABEL, "version": "158.0"}, {"product": "Zoom", "version": ""}],
    }
    assert store.versioned_products(software) == [LABEL]
    assert store.versioned_products(None) == []


def test_a_read_that_changed_no_software_owes_no_version_recheck() -> None:
    plan = SimpleNamespace(error=None, software={"d": [{"product": LABEL, "version": "1.0"}]})
    assert osync.version_recheck_products(plan, {"software_changed": 0}) == []
    assert osync.version_recheck_products(plan, {"software_changed": 2}) == [LABEL]


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows

    def scalars(self) -> list[Any]:
        return self._rows


@pytest.mark.asyncio
async def test_a_read_naming_another_product_decides_nothing_again(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    parked: list[tuple[Any, ...]] = [(uuid.uuid4(), datetime(2026, 12, 14, tzinfo=UTC), [LABEL], [])]

    class _Db:
        async def execute(self, statement: Any) -> _Rows:
            seen.append(statement)
            return _Rows(parked)

    async def _never(*_a: Any, **_k: Any) -> dict[str, int]:
        raise AssertionError("nothing to decide")

    monkeypatch.setattr(store, "_decide_again", _never)
    counts = await store.recheck_version_unverified(
        _Db(),  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        products=["Notepad++"],
        since=datetime(2026, 12, 15, tzinfo=UTC),
    )
    assert counts == {}
    sql = str(seen[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[no-untyped-call]
    assert "version_not_verified" in sql and "to_validate" in sql
    assert "source_provider" not in sql  # any source
    assert (
        await store.recheck_version_unverified(
            _Db(),  # type: ignore[arg-type]
            organization_id=uuid.uuid4(),
            products=[],
            since=datetime(2026, 12, 15, tzinfo=UTC),
        )
        == {}
    )


@pytest.mark.asyncio
async def test_a_read_naming_the_product_decides_the_parked_signal_again(monkeypatch: pytest.MonkeyPatch) -> None:
    signal = SimpleNamespace(id=uuid.uuid4())
    answers: Iterator[list[Any]] = iter([[(signal.id, datetime(2026, 12, 14, tzinfo=UTC), [LABEL], None)], [signal]])

    class _Db:
        async def execute(self, _statement: Any) -> _Rows:
            return _Rows(next(answers))

    decided: list[Any] = []

    async def _prepare(_db: Any, rows: list[Any], **_k: Any) -> None:
        return None

    async def _again(_db: Any, rows: list[Any], **_k: Any) -> dict[str, int]:
        decided.extend(rows)
        return {"case": len(rows)}

    monkeypatch.setattr(store, "prepare_cve_reads", _prepare)
    monkeypatch.setattr(store, "_decide_again", _again)
    counts = await store.recheck_version_unverified(
        _Db(),  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        products=[LABEL],
        since=datetime(2026, 12, 15, tzinfo=UTC),
    )
    assert counts == {"case": 1}
    assert decided == [signal]
