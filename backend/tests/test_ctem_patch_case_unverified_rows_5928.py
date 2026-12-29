# SPDX-License-Identifier: Apache-2.0

"""#5928: a patch case leaves the inventory scope only once every member row is checked.

A product a member signal names without a fix in the case, a member name the inventory does
not hold, a name several records carry with no reading to choose, and a resolved member absent
from the product read each keep the case open (``assets_unverified``). A name written with a
curly apostrophe resolves to its hostname spelling; a fix given as ``{product: version}`` widens
the fix map; a clean case keeps today's behaviour.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import ctem_case_assets as case_assets
from app.services import ctem_case_versions as versions
from app.services.ctem.assets import asset_keys, signal_facts
from app.services.ctem.scoping import case_fix, fix_resolution

ORG = uuid.uuid4()
LAPTOP = uuid.uuid4()
#: The reads are stubbed: the session is never used.
_DB = cast(AsyncSession, SimpleNamespace())


def _case(**kw: Any) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "organization_id": ORG,
        "remediation_kind": "patch",
        "product_label": "Google Chrome",
        "fixed_version": None,
        "fixed_versions": {"Google Chrome": "157.0.8103.50", "Microsoft Edge": "157.0.4341.57"},
    }
    return SimpleNamespace(**{**base, **kw})


def _answer(devices: dict[str, str], fixed: str) -> dict[str, Any]:
    return {
        "versions": [{"version": "x", "asset_count": 1, "asset_ids": [a], "sources": ["defender"]} for a in devices],
        "fixed_version": fixed,
        "devices": {a: {"versions": ["x"], "status": s, "sources": ["defender"]} for a, s in devices.items()},
    }


def _patch(monkeypatch: pytest.MonkeyPatch, states: dict[str, dict[str, str]], members: Any) -> None:
    async def _read(_db: Any, _org: Any, **kw: Any) -> dict[str, Any] | None:
        found = states.get(kw["product_label"])
        return _answer(found, kw["fixed_version"]) if found is not None else {"devices": {}}

    async def _members(_db: Any, _case: Any) -> Any:
        return members

    monkeypatch.setattr(versions, "read_running_versions", _read)
    monkeypatch.setattr(versions, "patch_member_rows", _members)


def _rows(*ids: str) -> list[dict[str, Any]]:
    return [{"name": i, "asset_id": i} for i in ids]


# -- Acceptance 1: two products, B below its own fix ------------------------------------------------


async def test_a_two_product_case_is_not_fixed_while_one_device_is_below_its_products_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = {"Google Chrome": {"a": "fixed"}, "Microsoft Edge": {"b": "below_fixed"}}
    _patch(monkeypatch, states, (["Google Chrome", "Microsoft Edge"], _rows("a", "b")))
    assert await versions.fixed_in_inventory(_DB, _case()) is False


def test_a_signal_fix_map_in_the_product_to_version_shape_widens_the_case_fix() -> None:
    evidence = {"fixes": {"Microsoft Edge": "157.0.4341.57", "Google Chrome": "157.0.8103.50"}}
    fix = fix_resolution.with_product_fixes(case_fix.CaseFix(key="", kind="patch", title=""), evidence)
    assert fix.fixed_versions == {"Microsoft Edge": "157.0.4341.57", "Google Chrome": "157.0.8103.50"}


async def test_a_product_a_signal_names_without_a_fix_keeps_the_case_open(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(fixed_versions={"Microsoft Edge": "157.0.4341.57"})
    _patch(monkeypatch, {"Microsoft Edge": {"a": "fixed"}}, (["Microsoft Edge", "Google Chrome"], _rows("a")))
    assert await versions.fixed_in_inventory(_DB, case) is False
    found = await versions.patch_case_unverified(_DB, case, {"devices": {"a": {}}})
    assert found is not None
    assert found["assets"] == [{"name": "Google Chrome", "reason": versions.UNVERIFIED_PRODUCT_NOT_COMPARED}]


def test_signal_products_reads_software_products_and_fixes_each_once() -> None:
    signal = SimpleNamespace(
        subject_kind="vulnerability",
        subject_ref="CVE-2026-1",
        evidence={"software": ["Microsoft Edge"], "fixes": [{"product": "google chrome", "fixed_version": "1"}]},
    )
    assert signal_facts.signal_products(signal) == ["Microsoft Edge", "google chrome"]


# -- Acceptance 2: a row not in the inventory -------------------------------------------------------


async def test_a_row_not_in_the_inventory_blocks_and_is_counted_unverified(monkeypatch: pytest.MonkeyPatch) -> None:
    states = {"Google Chrome": {"a": "fixed"}, "Microsoft Edge": {"b": "fixed"}}
    rows = [*_rows("a", "b"), {"name": "ghost-01"}]
    _patch(monkeypatch, states, (["Google Chrome"], rows))
    case = _case()
    assert await versions.fixed_in_inventory(_DB, case) is False
    running = await versions.for_case(_DB, case, with_devices=True)
    found = await versions.patch_case_unverified(_DB, case, running)
    assert found is not None and found["count"] == 1
    assert found["assets"] == [{"name": "ghost-01", "reason": versions.UNVERIFIED_NOT_IN_INVENTORY}]


# -- Acceptance 3: X's Laptop resolves to Xs-Laptop -------------------------------------------------


class _Result(list[Any]):
    def all(self) -> list[Any]:
        return list(self)


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Db:
    """The exact name read answers nothing, the loose read the hostname record, the source read none."""

    def __init__(self, loose: list[tuple[Any, ...]]):
        self.loose = loose
        self.texts: list[str] = []

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def execute(self, statement: Any) -> _Result:
        text = str(statement)
        self.texts.append(text)
        if "replace(" in text.lower():
            return _Result(self.loose)
        return _Result([])


def test_the_loose_key_drops_apostrophes_hyphens_and_spaces() -> None:
    assert asset_keys.loose_key("X\u2019s Laptop") == asset_keys.loose_key("Xs-Laptop") == "xslaptop"
    assert asset_keys.loose_key("x's laptop") == "xslaptop"


async def test_a_curly_apostrophe_name_resolves_to_its_hostname_spelling() -> None:
    db = _Db([(LAPTOP, "Xs-Laptop", "xs-laptop")])
    found = await case_assets.lookup_names(cast(Any, db), ORG, ["X\u2019s Laptop"])
    assert found is not None
    single, ambiguous = found
    assert single[asset_keys.asset_key("X\u2019s Laptop")]["asset_id"] == str(LAPTOP)
    assert ambiguous == {}


async def test_two_loose_matches_are_ambiguous_never_guessed() -> None:
    db = _Db([(uuid.uuid4(), "Xs-Laptop", "xs-laptop"), (uuid.uuid4(), "XS Laptop", "xs laptop")])
    found = await case_assets.lookup_names(cast(Any, db), ORG, ["X\u2019s Laptop"])
    assert found is not None and found[0] == {}
    assert found[1][asset_keys.asset_key("X\u2019s Laptop")]["count"] == 2


# -- Acceptance 4: two records for one name ---------------------------------------------------------


def test_the_one_record_holding_the_product_reading_is_used_and_named() -> None:
    answer = {"devices": {"mdm-rec": {"status": "fixed"}}}
    rows = [{"name": "mac-01", "ambiguous": True, "asset_ids": ["edr-rec", "mdm-rec"]}]
    found = versions.patch_unverified(answer, products=[], compared=[], rows=rows)
    assert found["count"] == 0
    assert found["chosen"] == [{"name": "mac-01", "chosen_asset_id": "mdm-rec", "other_asset_ids": ["edr-rec"]}]


def test_no_record_holding_the_reading_is_unverified_and_blocks() -> None:
    answer = {"devices": {"other": {"status": "fixed"}}}
    rows = [{"name": "mac-01", "ambiguous": True, "asset_ids": ["edr-rec", "mdm-rec"]}]
    found = versions.patch_unverified(answer, products=[], compared=[], rows=rows)
    assert found["count"] == 1 and found["assets"][0]["reason"] == versions.UNVERIFIED_AMBIGUOUS
    both: dict[str, Any] = {"devices": {"edr-rec": {}, "mdm-rec": {}}}
    assert versions.patch_unverified(both, products=[], compared=[], rows=rows)["count"] == 1


# -- Addendum points 6-7: a member absent from the product read -------------------------------------


async def test_a_member_absent_from_the_read_blocks_while_a_non_member_is_on_the_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _case(fixed_versions={"python3-perf_for_linux": "6.1.0"}, product_label="python3-perf_for_linux")
    _patch(monkeypatch, {"python3-perf_for_linux": {"non-member": "fixed"}}, ([], _rows("member-a")))
    assert await versions.fixed_in_inventory(_DB, case) is False
    found = await versions.patch_case_unverified(_DB, case, {"devices": {"non-member": {}}})
    assert found is not None
    assert found["assets"] == [
        {"name": "member-a", "reason": versions.UNVERIFIED_PRODUCT_NOT_READ, "asset_id": "member-a"}
    ]


async def test_the_member_once_read_on_the_fix_resolves_as_today(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(fixed_versions={"python3-perf_for_linux": "6.1.0"}, product_label="python3-perf_for_linux")
    states = {"python3-perf_for_linux": {"non-member": "fixed", "member-a": "fixed"}}
    _patch(monkeypatch, states, ([], _rows("member-a")))
    assert await versions.fixed_in_inventory(_DB, case) is True


# -- Acceptance 5: a clean case keeps today's behaviour ---------------------------------------------


async def test_a_clean_case_keeps_todays_behaviour(monkeypatch: pytest.MonkeyPatch) -> None:
    states = {"Google Chrome": {"a": "fixed"}, "Microsoft Edge": {"b": "fixed"}}
    _patch(monkeypatch, states, (["Google Chrome", "Microsoft Edge"], _rows("a", "b")))
    assert await versions.fixed_in_inventory(_DB, _case()) is True


async def test_unreadable_members_never_close_the_case(monkeypatch: pytest.MonkeyPatch) -> None:
    states = {"Google Chrome": {"a": "fixed"}, "Microsoft Edge": {"b": "fixed"}}
    _patch(monkeypatch, states, None)
    assert await versions.fixed_in_inventory(_DB, _case()) is False
