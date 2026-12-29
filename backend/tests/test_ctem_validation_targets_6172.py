"""The validation gate's target guard reads the case's assets as ``get_ctem_case`` serves them (#6172)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCase
from app.services.ctem.assets import case_assets
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.reporting import validation_target_checks
from app.services.ctem.validation import validation_scopes as scopes
from app.services.ctem.validation import validation_targets as targets

ORG = uuid.uuid4()
CASE_ID = uuid.uuid4()
READER = uuid.uuid4()
SINGLE = ["dexpc", "fili-gp", "fredo", "lapt-fili-0058", "lapt-fili-0060"]
SHARED = ["lapt-fili-0061", "lapt-fili-0062", "lapt-fili-0063"]
INVENTORY = {name: uuid.uuid4() for name in [*SINGLE, *SHARED]}
# OpenAEV asset ids are UUIDs of OpenAEV's own id space, never the inventory's.
OPENAEV = {name: str(uuid.uuid4()) for name in [*SINGLE, *SHARED]}
DEVICE = {name: f"{i:040x}" for i, name in enumerate(SHARED, start=1)}


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_a: Any) -> None:
        return None


def _issues(names: list[str]) -> list[dict[str, Any]]:
    # Each host reaches the case page through an issue row only (no asset-subject signal).
    return [{"source": "signal", "external_id": str(uuid.uuid4()), "assets": [name]} for name in names]


def _wire(monkeypatch: pytest.MonkeyPatch, names: list[str], *, devices: dict[str, str]) -> dict[str, Any]:
    case = SimpleNamespace(id=CASE_ID, organization_id=ORG, validations=[])
    rendered: dict[str, Any] = {}

    async def get(model: Any, _id: Any) -> Any:
        return case if model is CtemCase else SimpleNamespace(ctem_vertical="cyber")

    async def get_case(_db: Any, case_id: Any, *, organization_id: Any, for_update: bool = False) -> Any:
        assert case_id == CASE_ID and organization_id == ORG
        return case, [], []

    async def viewer_view(_db: Any, user_id: str, _vertical: str, **_kw: Any) -> Any:
        assert user_id == str(READER)
        return SimpleNamespace()

    def hydrate(_case: Any, _rows: Any, _events: Any, _view: Any, **_kw: Any) -> dict[str, Any]:
        issues = _issues(names)
        rendered.update(issues=issues, assets=case_assets.merged_assets(issues, []))
        return rendered

    async def device_ids(_db: Any, _case_id: Any) -> dict[str, str]:
        return dict(devices)

    async def lookup(_db: Any, _org: Any, asked: list[str]) -> Any:
        single = {
            n: {
                "asset_id": str(INVENTORY[n]),
                "name": n,
                "sources": ["openaev"],
                "source_ids": [{"source": "openaev", "external_id": OPENAEV[n]}],
            }
            for n in asked
            if n in SINGLE
        }
        ambiguous = {n: {"count": 2, "asset_ids": []} for n in asked if n in SHARED}
        return single, ambiguous

    async def by_device(_db: Any, _org: Any, wanted: Any) -> dict[str, Any]:
        return {DEVICE[n]: (INVENTORY[n], n) for n in SHARED if DEVICE[n] in set(wanted)}

    async def source_ids(_db: Any, ids: Any) -> dict[str, Any]:
        by_id = {str(INVENTORY[n]): n for n in SHARED}
        return {i: [{"source": "openaev", "external_id": OPENAEV[by_id[i]]}] for i in map(str, ids) if i in by_id}

    monkeypatch.setattr(store, "get_case", get_case)
    monkeypatch.setattr(view_of, "viewer_view", viewer_view)
    monkeypatch.setattr(view_of, "hydrate", hydrate)
    monkeypatch.setattr(case_assets, "case_device_ids", device_ids)
    monkeypatch.setattr(case_assets, "lookup_names", lookup)
    monkeypatch.setattr(case_assets, "_assets_by_device_id", by_device)
    monkeypatch.setattr(case_assets, "_source_ids", source_ids)
    return {"db": SimpleNamespace(get=get, begin_nested=lambda: _Nested()), "rendered": rendered}


def _key() -> str:
    return f"ctem:validation:{CASE_ID}"


@pytest.mark.asyncio
async def test_eight_issue_named_assets_three_on_shared_names_are_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    wired = _wire(monkeypatch, [*SINGLE, *SHARED], devices=DEVICE)
    db = cast("Any", wired["db"])
    payload = {"targets": [OPENAEV[n] for n in [*SINGLE, *SHARED]]}
    await validation_target_checks.refuse_targets_outside_case(db, _key(), payload, {}, READER)
    held = await validation_target_checks.case_assets(db, CASE_ID, READER)
    assert held is not None and len(held) == 8
    # The shared names resolved by their device id, as the case page resolves them (#5987).
    assert all(row.get("asset_id") for row in held)


@pytest.mark.asyncio
async def test_openaev_external_id_and_inventory_id_are_both_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    db = cast("Any", _wire(monkeypatch, [*SINGLE, *SHARED], devices=DEVICE)["db"])
    for target in (OPENAEV["dexpc"], str(INVENTORY["dexpc"]), "FREDO", OPENAEV["lapt-fili-0063"]):
        await validation_target_checks.refuse_targets_outside_case(db, _key(), {"targets": [target]}, {}, READER)


@pytest.mark.asyncio
async def test_a_foreign_host_is_refused_with_the_case_assets_and_their_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    db = cast("Any", _wire(monkeypatch, [*SINGLE, *SHARED], devices=DEVICE)["db"])
    with pytest.raises(ValueError, match="not assets of its case: srv-foreign") as refused:
        await validation_target_checks.refuse_targets_outside_case(
            db, _key(), {"targets": ["srv-foreign", OPENAEV["fredo"]]}, {}, READER
        )
    text = str(refused.value)
    assert "The case holds 8 asset(s)" in text
    assert f"fredo ({INVENTORY['fredo']}, {OPENAEV['fredo']})" in text
    assert f"lapt-fili-0061 ({INVENTORY['lapt-fili-0061']}, {OPENAEV['lapt-fili-0061']})" in text
    assert "Nothing was written" in text


@pytest.mark.asyncio
async def test_an_unresolved_case_asset_never_makes_an_id_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # The shared names carry no device id: they stay unresolved, so an unmatched id may be theirs.
    db = cast("Any", _wire(monkeypatch, [*SINGLE, *SHARED], devices={})["db"])
    await validation_target_checks.refuse_targets_outside_case(
        db, _key(), {"targets": [OPENAEV["lapt-fili-0061"]]}, {}, READER
    )
    with pytest.raises(ValueError, match="not resolved in the inventory") as refused:
        await validation_target_checks.refuse_targets_outside_case(db, _key(), {"targets": ["srv-foreign"]}, {}, READER)
    assert "srv-foreign" in str(refused.value)


@pytest.mark.asyncio
async def test_the_guard_set_is_the_case_asset_count_of_the_same_read(monkeypatch: pytest.MonkeyPatch) -> None:
    wired = _wire(monkeypatch, [*SINGLE, *SHARED], devices=DEVICE)
    held = await validation_target_checks.case_assets(cast("Any", wired["db"]), CASE_ID, READER)
    rendered = wired["rendered"]
    counted = scopes.candidate_scopes(rendered["assets"], [], {})["case_asset_count"]
    assert held is not None
    assert counted == len(rendered["assets"]) == len(held) == 8
    assert [r["name"] for r in held] == [r["name"] for r in rendered["assets"]]
    # A cached view is never changed in place: the rendered rows stay unresolved.
    assert not any(r.get("asset_id") for r in rendered["assets"])


@pytest.mark.asyncio
async def test_no_reader_or_an_unreadable_case_is_never_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    db = cast("Any", _wire(monkeypatch, SINGLE, devices={})["db"])
    await validation_target_checks.refuse_targets_outside_case(db, _key(), {"targets": ["srv-foreign"]}, {}, None)

    async def broken(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("store down")

    monkeypatch.setattr(store, "get_case", broken)
    await validation_target_checks.refuse_targets_outside_case(db, _key(), {"targets": ["srv-foreign"]}, {}, READER)


def test_asset_ids_read_the_external_id_of_each_source() -> None:
    row = {
        "asset_id": "inv-1",
        "source_ids": [{"source": "openaev", "external_id": "aev-1"}, {"source": "opencti", "external_id": "cti-1"}],
    }
    assert targets.asset_ids(row) == ["inv-1", "aev-1", "cti-1"]
