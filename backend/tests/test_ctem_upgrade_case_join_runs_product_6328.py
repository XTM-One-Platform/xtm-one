"""An upgrade case is joined only by a signal whose assets run its product (#6328, point 1).

Seen on a production tenant: a Windows cumulative-update case (``upgrade:microsoft/windows@latest``)
listed a source-code repository. The repository came in through a ``relationship:has`` delivery of a
KEV CVE also linked to Windows, from an un-inventoried hardware SKU; the case was joined on the CVE's
fix key alone. A signal whose assets none of which runs the case's product (inventory software or OS
family) now stays out of the case, parked to validate with its reason; doubt never refuses.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.assets import case_versions as ctem_case_versions
from app.services.ctem.cases import case_open
from app.services.ctem.scoping import case_join, open_cases

WINDOWS_KEY = "upgrade:microsoft/windows@latest"
REPO = "acme/plc-cc-tools"


def _case(kind: str = "upgrade") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        remediation_kind=kind,
        keys=[WINDOWS_KEY],
        product_label="Microsoft Windows",
    )


def _signal(assets: list[str], *, evidence: dict[str, Any] | None = None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="new_vulnerability",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-1001",
        subject_label="CVE-2026-1001",
        source_provider="opencti",
        organization_id=uuid.uuid4(),
        evidence={"cve": "CVE-2026-1001", "kev": True, **(evidence or {})},
        decision={"outcome": "case", "reconcile": {"assets": assets}},
        state="confirmed",
        case_id=None,
    )


@pytest.fixture
def running(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    names: list[str] = ["WS-001", "WS-002"]

    async def fake(_db: Any, _case: Any) -> list[str]:
        return list(names)

    monkeypatch.setattr(ctem_case_versions, "running_asset_names", fake)
    return names


async def test_a_repository_that_does_not_run_windows_never_joins_the_windows_case(running: list[str]) -> None:
    assert await case_join.upgrade_join_refused(cast(Any, None), _signal([REPO]), _case()) is True


async def test_an_asset_that_runs_the_product_joins(running: list[str]) -> None:
    assert await case_join.upgrade_join_refused(cast(Any, None), _signal(["ws-001", REPO]), _case()) is False


async def test_doubt_never_refuses(running: list[str]) -> None:
    # No asset named, a patch case, a dependency alert, an unreadable inventory: joined as before.
    assert await case_join.upgrade_join_refused(cast(Any, None), _signal([]), _case()) is False
    assert await case_join.upgrade_join_refused(cast(Any, None), _signal([REPO]), _case("patch")) is False
    dependency = _signal([REPO], evidence={"affected_package": "lodash", "repository": REPO})
    assert await case_join.upgrade_join_refused(cast(Any, None), dependency, _case()) is False
    running.clear()
    assert await case_join.upgrade_join_refused(cast(Any, None), _signal([REPO]), _case()) is False


async def test_a_name_match_hop_is_not_an_asset_of_the_signal(running: list[str]) -> None:
    # The repository reached only by a one-word name match (point 2) brings no asset at all.
    signal = _signal([])
    signal.decision["reconcile"]["primary_assets"] = [
        {"asset": REPO, "software": "cc", "match": "name", "version_verified": False, "source": "opencrq"}
    ]
    assert case_join.signal_member_assets(signal) == []
    assert await case_join.upgrade_join_refused(cast(Any, None), signal, _case()) is False


def test_the_refused_signal_is_parked_with_its_reason() -> None:
    case, signal = _case(), _signal([REPO])
    case_open.park_not_running(signal, case)
    assert signal.state == "to_validate"
    assert signal.decision["outcome"] == "review"
    assert signal.decision["reason_code"] == case_open.UPGRADE_ASSET_NOT_RUNNING_CODE
    assert signal.decision["reason_params"] == {"case_key": WINDOWS_KEY, "case_id": str(case.id)}
    assert signal.decision["reconcile"] == {"assets": [REPO]}


async def test_open_from_signal_keeps_the_repository_out_of_the_windows_case(
    running: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fix = {"key": WINDOWS_KEY, "kind": "upgrade", "title": "Upgrade Microsoft Windows to a fixed version"}
    case, signal = _case(), _signal([REPO], evidence={"case_fix": fix})

    async def on(*_a: Any, **_k: Any) -> bool:
        return True

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def found(*_a: Any, **_k: Any) -> Any:
        return case

    from app.services.ctem.cases import case_drift_declared as ctem_case_drift_declared
    from app.services.ctem.scoping import accepted_sightings, opening_pause

    monkeypatch.setattr(opening_pause, "is_on", on)
    monkeypatch.setattr(ctem_case_drift_declared, "drop_if_declared", nothing)
    monkeypatch.setattr(accepted_sightings, "hold_on_accepted", nothing)
    monkeypatch.setattr(open_cases, "hold_key_lock", nothing)
    monkeypatch.setattr(open_cases, "open_case_for_key", found)

    assert await case_open.open_from_signal(cast(Any, None), signal) is None
    assert signal.case_id is None
    assert signal.decision["reason_code"] == case_open.UPGRADE_ASSET_NOT_RUNNING_CODE
