# SPDX-License-Identifier: Apache-2.0

"""#3164: the fleet setup's software count equals len(software_profile(...).software) without the asset records."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.inventory import software_store
from app.services.organization import profile as oc

ORG = uuid.uuid4()


def _row(raw: dict, organization_id=ORG):
    return SimpleNamespace(organization_id=organization_id, profile=raw)


async def test_no_saved_version_counts_zero():
    assert await oc.software_count(None, None) == 0


def _keys_of(store: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(software_store._key(s["vendor"]), software_store._key(s["product"])) for s in store]


async def test_an_organizationless_version_counts_zero():
    """#5261: the Software store is the one store; a version with no organization holds none."""
    assert await oc.software_count(None, _row({"software": []}, organization_id=None)) == 0


async def test_store_software_counts_as_software_profile_does(monkeypatch):
    store = [{"vendor": "Microsoft", "product": "Edge", "cpe": "", "versions": ["120"]}]

    async def _unsure(_db: Any, _org: uuid.UUID) -> int | None:
        return None

    async def _keys(_db: Any, _org: uuid.UUID) -> list[tuple[str, str]]:
        return _keys_of(store)

    async def _never(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        raise AssertionError("the software rows are loaded")

    monkeypatch.setattr(software_store, "software_with_product_count", _unsure)
    monkeypatch.setattr(software_store, "software_entry_keys", _keys)
    # The count reads the stored keys alone, never the software rows (#3164).
    monkeypatch.setattr(software_store, "matcher_software", _never)
    expected = len(software_store.matcher_entries(store))
    assert await oc.software_count(None, _row({})) == expected


@pytest.mark.parametrize(
    "store",
    [
        [],
        [
            {"vendor": "Microsoft", "product": "Edge"},
            {"vendor": "", "product": "Edge"},
            {"vendor": "Google", "product": " Chrome "},
        ],
        [
            {"vendor": "", "product": "Nginx"},
            {"vendor": "F5", "product": "Nginx"},
            {"vendor": "Igor", "product": "Nginx"},
            {"vendor": "X", "product": ""},
        ],
        [{"vendor": "Microsoft", "product": "Edge"}, {"vendor": "", "product": "Edge"}],
    ],
)
def test_entry_count_equals_the_matcher_entries(store: list[dict[str, Any]]) -> None:
    """The key-only count folds vendor-less software exactly as matcher_entries does (#3164)."""
    full = [{**s, "cpe": "", "versions": []} for s in store]
    assert software_store.entry_count(_keys_of(store)) == len(software_store.matcher_entries(full))


async def test_the_store_is_counted_in_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    """The count comes from one SQL count, the store rows are never loaded (#3164)."""

    async def _count(_db: Any, org: uuid.UUID) -> int:
        assert org == ORG
        return 4210

    async def _never(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        raise AssertionError("the software rows are loaded")

    monkeypatch.setattr(software_store, "software_with_product_count", _count)
    monkeypatch.setattr(software_store, "matcher_software", _never)
    assert await oc.software_count(cast(Any, None), _row({"software": []})) == 4210


async def test_a_vendorless_software_falls_back_to_the_matcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """A software with no vendor may fold into another entry: the SQL count says so, the matcher counts."""
    store: list[dict[str, Any]] = [
        {"vendor": "Microsoft", "product": "Edge", "cpe": "", "versions": []},
        {"vendor": "", "product": "Edge", "cpe": "", "versions": []},
    ]

    async def _unsure(_db: Any, _org: uuid.UUID) -> int | None:
        return None

    async def _keys(_db: Any, _org: uuid.UUID) -> list[tuple[str, str]]:
        return _keys_of(store)

    monkeypatch.setattr(software_store, "software_with_product_count", _unsure)
    monkeypatch.setattr(software_store, "software_entry_keys", _keys)
    expected = len(software_store.matcher_entries(store))
    assert await oc.software_count(cast(Any, None), _row({"software": []})) == expected


def test_versions_and_families_never_change_the_number_of_entries():
    """One entry per vendor and product whatever the versions: the count may skip reading them."""
    full = [
        {"vendor": "Microsoft", "product": "Edge", "cpe": "", "versions": ["120", "121"], "os_families": ["windows"]},
        {"vendor": "Google", "product": "Chrome", "cpe": "", "versions": ["98"], "os_families": []},
        {"vendor": "", "product": "Nginx", "cpe": "", "versions": [], "os_families": []},
    ]
    bare = [{**s, "versions": [], "os_families": []} for s in full]
    assert len(software_store.matcher_entries(bare)) == len(software_store.matcher_entries(full))


def test_the_posture_stamp_never_reads_the_os_families():
    """posture_inputs_stamp asks matcher_software for no OS family (#3164): the fingerprint hashes none."""
    from app.services.ctem.reporting import posture_inputs as inputs

    with_families = [
        {"vendor": "Microsoft", "product": "Edge", "cpe": "", "versions": ["120"], "os_families": ["windows"]}
    ]
    without = [{**s, "os_families": []} for s in with_families]
    stamp = lambda software: inputs.fingerprint(ORG, software=software, assets=[], groups=[])  # noqa: E731
    assert stamp(with_families) == stamp(without)
