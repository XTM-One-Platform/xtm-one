# SPDX-License-Identifier: Apache-2.0

"""#7056 on PostgreSQL: the "set apart" note names the devices the case's table sets apart, and no other."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from app.models.ctem_case import CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding
from app.services import ctem_case_asset_table as asset_table
from app.services import ctem_case_assets as case_assets
from app.services import ctem_case_gate_products as gate_products
from app.services import ctem_case_versions as versions
from app.services.ctem.assets import signal_names
from app.services.ctem.cases import product_fix_repair
from tests.test_ctem_unaffected_close_hold_6661_postgres import NOW, READ_SINCE, _asset, _case, _database, _org

pytestmark = pytest.mark.integration

OTHER = ("example", "viewer", "1.0")
EDITOR: dict[str, Any] = {"product_label": "example editor", "fixed_versions": {"example editor": "2.0"}}
REPORTED = "1.4"


async def _signals(session: Any, case: Any) -> list[CtemSignal]:
    query = select(CtemSignal).where(CtemSignal.case_id == case.id).order_by(CtemSignal.subject_ref)
    return list((await session.execute(query)).scalars())


async def _scene(session: Any, **versions_of: str | None) -> Any:
    """A patch case with one signal per device, each reporting the version given; the inventory reads another product."""
    org_id = await _org(session)
    for name in versions_of:
        await _asset(session, org_id, name.upper(), OTHER)
    case = await _case(session, org_id, **EDITOR)
    (first,) = await _signals(session, case)
    await session.delete(first)
    for name, version in versions_of.items():
        signal = CtemSignal(
            organization_id=org_id,
            trigger_path="new_vulnerability",
            lens="inside",
            source_provider="defender",
            source_external_id=name,
            subject_kind="asset",
            subject_ref=name,
            dedupe_key=name,
            evidence={"cve": "CVE-2026-1001", **({"running_version": version} if version else {})},
            state="case_opened",
            decision={},
            recorded_via="listener",
            recorded_by="system",
            first_seen_at=NOW,
            last_seen_at=NOW,
            seen_count=1,
            case_id=case.id,
        )
        session.add(signal)
    await session.flush()
    return case


async def _table(session: Any, case: Any) -> dict[str, Any]:
    named = await signal_names.signal_names(session, case.organization_id, await _signals(session, case))
    affected = await asset_table.affected_for_case(session, case, {"issues": named.issues()})
    table: dict[str, Any] = (await asset_table.read(session, case, affected))["asset_table"]
    return table


async def _apart(session: Any, case: Any) -> set[str]:
    rows = (await _table(session, case))["rows"]
    return {r["name"].lower() for r in rows if r["apart_reason"] == versions.APART_PRODUCT_NOT_SEEN}


async def _pass(session: Any, case: Any, hour: int = 0) -> int:
    wrote = await product_fix_repair._record_set_apart(session, case, await _signals(session, case), now=NOW.replace(hour=hour))
    await session.flush()
    return wrote


async def _notes(session: Any, case: Any) -> list[str]:
    query = select(CtemCaseEvent.to_value).where(
        CtemCaseEvent.case_id == case.id, CtemCaseEvent.reason == product_fix_repair.SET_APART_REASON
    )
    return [str(v) for v in (await session.execute(query.order_by(CtemCaseEvent.at))).scalars()]


async def test_the_note_names_the_devices_the_table_sets_apart() -> None:
    async with _database() as sessions, sessions() as session:
        case = await _scene(session, reported=REPORTED, silent=None)
        assert await _apart(session, case) == {"silent"}
        assert await _pass(session, case) == 1
        assert await _notes(session, case) == ["SILENT"], "named as the inventory names it"
        assert await _pass(session, case, 1) == 0, "one note per change"


async def test_the_row_of_a_reported_version_says_it_and_holds_the_case_open() -> None:
    async with _database() as sessions, sessions() as session:
        case = await _scene(session, reported=REPORTED)
        table = await _table(session, case)
        (row,) = table["rows"]
        assert (row["affected"], row["apart_reason"], row["signal_version"]) == (True, None, REPORTED)
        assert (row["state"], row["state_reason"]) == ("no_data", asset_table.signal_version_reason(REPORTED))
        assert REPORTED in row["state_reason"] and "no source" not in row["state_reason"]
        assert table["closing"]["closable"] is False and table["closing"]["counts"]["no_data"] == 1


async def test_a_wrong_note_is_corrected_once_and_history_is_kept() -> None:
    async with _database() as sessions, sessions() as session:
        case = await _scene(session, reported=REPORTED)
        old = {"case_id": case.id, "actor": "system", "kind": "note", "reason": product_fix_repair.SET_APART_REASON}
        session.add(CtemCaseEvent(**old, at=READ_SINCE.replace(day=20), to_value="REPORTED"))
        await session.flush()
        assert [await _pass(session, case, hour) for hour in (1, 2)] == [1, 0]
        assert await _notes(session, case) == ["REPORTED", "none"]


async def test_a_case_that_never_named_a_device_gets_no_empty_note() -> None:
    async with _database() as sessions, sessions() as session:
        case = await _scene(session, reported=REPORTED)
        assert await _pass(session, case) == 0


async def test_a_name_several_assets_carry_is_neither_apart_nor_noted() -> None:
    async with _database() as sessions, sessions() as session:
        case = await _scene(session, shared=None, silent=None)
        await _asset(session, case.organization_id, "shared", OTHER)
        assert await _apart(session, case) == {"silent"}
        await _pass(session, case)
        assert await _notes(session, case) == ["SILENT"]


async def test_a_reading_that_is_not_comparable_is_neither_apart_nor_noted() -> None:
    async with _database() as sessions, sessions() as session:
        case = await _scene(session, silent=None)
        await _asset(session, case.organization_id, "ODD", ("example", "example editor", "nightly"))
        (signal,) = await _signals(session, case)
        signal.decision = {"reconcile": {"assets": ["odd"]}}
        await session.flush()
        assert await _apart(session, case) == {"silent"}
        await _pass(session, case)
        assert await _notes(session, case) == ["SILENT"]


async def test_a_device_whose_finding_is_still_open_is_neither_apart_nor_noted() -> None:
    async with _database() as sessions, sessions() as session:
        case = await _scene(session, listed=None, silent=None)
        session.add(
            ExposureFinding(
                organization_id=case.organization_id,
                source_provider="defender",
                asset_key="listed",
                main_value="listed",
                finding_key="CVE-2026-1001",
                kind="vulnerability",
                software_vendor="example",
                software_product="example editor",
                external_id="listed",
                state="open",
                first_seen_at=NOW,
                last_seen_at=NOW,
            )
        )
        await session.flush()
        assert await _apart(session, case) == {"silent"}
        await _pass(session, case)
        assert await _notes(session, case) == ["SILENT"]


async def _fails(*_a: Any, **_kw: Any) -> Any:
    raise RuntimeError("not read")


async def _unread(*_a: Any, **_kw: Any) -> None:
    return None


@pytest.mark.parametrize(
    ("owner", "name", "stub"),
    [
        pytest.param(signal_names, "signal_names", _fails, id="signals"),
        pytest.param(versions, "assets_with_known_software", _fails, id="software-lists"),
        pytest.param(gate_products, "of_case", _fails, id="gate-record"),
        pytest.param(case_assets, "lookup_names", _unread, id="names"),
        pytest.param(asset_table, "_findings_of", _fails, id="findings"),
    ],
)
async def test_a_failed_read_writes_no_note(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, stub: Any) -> None:
    """Neither a device the next pass takes back, nor "none" over a list that still holds."""
    async with _database() as sessions, sessions() as session:
        case = await _scene(session, reported=REPORTED, silent=None)
        with monkeypatch.context() as patched:
            patched.setattr(owner, name, stub)
            assert await _pass(session, case) == 0
        assert await _pass(session, case, 1) == 1
        with monkeypatch.context() as patched:
            patched.setattr(owner, name, stub)
            assert await _pass(session, case, 2) == 0
        assert await _notes(session, case) == ["SILENT"]
