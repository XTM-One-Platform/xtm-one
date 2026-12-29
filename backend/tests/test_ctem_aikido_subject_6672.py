# SPDX-License-Identifier: Apache-2.0

"""#6672: the ids, bare name and image of one Aikido finding are never listed as hosts not in the inventory.

The finding's own repository name decides, never another asset the signal matched; an Aikido id matches the rows
of source ``aikido`` alone; the image of a held repository leaves the list and still blocks a patch close.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.aikido import repo_names as names
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets.primary_assets import (
    decision_images_not_read,
    decision_unmatched_assets,
    decision_unmatched_assets_more,
)
from app.services.ctem.scoping import scope_gate as gate
from tests.test_ctem_aikido_bare_repo_name_6136 import _delivery, _facts, _profile, _Reader, _repo, _signal

TODAY = date(2026, 12, 26)
REPOSITORY: dict[str, Any] = {"code_repo_name": "app", "code_repo_id": 1234567}
IMAGE: dict[str, Any] = {"container_repo_name": "vendor/image-a", "container_repo_id": 7654321}
RESOLVES: dict[str, Mapping[str, Any] | None] = {
    "/repositories/code/1234567": {"id": 1234567, "name": "app", "url": "https://github.com/Org/app"}
}


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    names.clear_cache()


async def _fields(*, read: bool = True, **body: Any) -> dict[str, Any]:
    return await _signal(_delivery(**body), _Reader(dict(RESOLVES) if read else {}))


def _reconcile(fields: Mapping[str, Any], *rows: dict[str, Any]) -> dict[str, Any]:
    record: dict[str, Any] = gate.decide(_profile(*rows), _facts(fields), today=TODAY).record["reconcile"]
    return record


def _stored(evidence: dict[str, Any], provider: str = "aikido", **reconcile: Any) -> tuple[dict[str, Any], Any]:
    return {"reconcile": reconcile}, SimpleNamespace(source_provider=provider, evidence=evidence)


async def test_a_resolved_repository_lists_nothing_and_keeps_its_image_apart() -> None:
    fields = await _fields(**REPOSITORY, **IMAGE)
    assert fields["evidence"]["assets"] == ["Org/app", "app", "1234567", "vendor/image-a", "7654321"], "order kept"
    out = _reconcile(fields, _repo("Org/app"))
    assert out["assets"] == ["Org/app"]
    assert out["unmatched_assets"] == [] and out["unmatched_assets_more"] == 0
    assert out["images_not_read"] == ["vendor/image-a"]


async def test_a_repository_without_an_image_leaves_nothing_unread() -> None:
    out = _reconcile(await _fields(**REPOSITORY), _repo("Org/app"))
    assert out["unmatched_assets"] == [] and "images_not_read" not in out


async def test_an_image_the_inventory_holds_is_matched() -> None:
    out = _reconcile(await _fields(**REPOSITORY, **IMAGE), _repo("Org/app"), _repo("vendor/image-a"))
    assert sorted(out["assets"]) == ["Org/app", "vendor/image-a"]
    assert out["unmatched_assets"] == [] and "images_not_read" not in out


async def test_a_failed_id_read_with_a_bare_match_lists_nothing() -> None:
    out = _reconcile(await _fields(read=False, **REPOSITORY, **IMAGE), _repo("Org/app"))
    assert out["unmatched_assets"] == [] and out["images_not_read"] == ["vendor/image-a"]


@pytest.mark.parametrize("key", ["1234567", "1418672846"], ids=["repository-id", "issue-id"])
async def test_an_aikido_id_never_matches_a_row_of_another_source(key: str) -> None:
    out = _reconcile(await _fields(**REPOSITORY, **IMAGE), {**_repo("Other/unrelated"), "external_id": key})
    assert out["assets"] == []
    assert out["unmatched_assets"] == ["Org/app", "vendor/image-a"] and "images_not_read" not in out


async def test_an_asset_named_as_the_package_hides_no_unknown_repository() -> None:
    fields = await _fields(**REPOSITORY, **IMAGE)
    out = _reconcile({**fields, "ref": "lodash"}, _repo("lodash"))
    assert out["assets"] == ["lodash"]
    assert out["unmatched_assets"] == ["Org/app", "vendor/image-a"]


async def test_a_known_image_does_not_cover_an_unknown_repository() -> None:
    out = _reconcile(await _fields(**REPOSITORY, **IMAGE), _repo("vendor/image-a"))
    assert out["assets"] == ["vendor/image-a"] and out["unmatched_assets"] == ["Org/app"]


async def test_nothing_resolved_lists_the_names_and_no_id() -> None:
    out = _reconcile(await _fields(read=False, **REPOSITORY, **IMAGE), _repo("Org/other"))
    assert out["unmatched_assets"] == ["app", "vendor/image-a"]


async def test_a_repository_named_with_digits_is_a_name() -> None:
    out = _reconcile(await _fields(read=False, code_repo_name="2048", code_repo_id=99), _repo("Org/other"))
    assert out["unmatched_assets"] == ["2048"]


async def test_an_aikido_row_keyed_by_its_own_id_still_matches() -> None:
    row = {**_repo("Portal"), "source": "aikido", "external_id": "1234567"}
    out = _reconcile(await _fields(**REPOSITORY, **IMAGE), row)
    assert out["assets"] == ["Portal"]
    assert out["unmatched_assets"] == [] and out["images_not_read"] == ["vendor/image-a"]


OLD_EVIDENCE = {
    "code_repo_name": "Org/app",
    "container_repo_name": "vendor/image-a",
    "assets": ["Org/app", "app", "1234567", "vendor/image-a", "7654321"],
}
OLD_LIST = ["app", "1234567", "vendor/image-a", "7654321"]


def test_a_stored_decision_with_no_source_entry_is_read_by_the_same_rule() -> None:
    decision, signal = _stored(
        OLD_EVIDENCE, keys=["org/app"], assets=["Org/app"], unmatched_assets=OLD_LIST, unmatched_assets_more=2
    )
    assert decision_unmatched_assets(decision, signal) == []
    assert decision_images_not_read(decision, signal) == ["vendor/image-a"]
    assert decision_unmatched_assets_more(decision, signal) == 0


@pytest.mark.parametrize("stale", ["1230000", "7650000"], ids=["repository-id", "image-id"])
def test_a_stored_decision_lists_no_id_its_evidence_no_longer_holds(stale: str) -> None:
    unmatched = ["app", stale, "vendor/image-a"]
    decision, signal = _stored(
        OLD_EVIDENCE, keys=["org/app", stale], assets=["Org/app"], unmatched_assets=unmatched, unmatched_assets_more=1
    )
    assert stale not in OLD_EVIDENCE["assets"]
    assert decision_unmatched_assets(decision, signal) == []
    assert decision_images_not_read(decision, signal) == ["vendor/image-a"]
    assert decision_unmatched_assets_more(decision, signal) == 0


@pytest.mark.parametrize("key", ["code_repo_name", "container_repo_name"])
def test_a_stored_name_made_of_digits_stays_listed_beside_an_old_id(key: str) -> None:
    decision, signal = _stored(
        {key: "2048", "assets": ["2048", "99"]}, keys=["2048", "98"], assets=[], unmatched_assets=["2048", "98"]
    )
    assert decision_unmatched_assets(decision, signal) == ["2048"]


def test_a_stored_decision_matched_on_another_asset_keeps_the_missing_repository() -> None:
    decision, signal = _stored(
        OLD_EVIDENCE, keys=["org/app"], assets=["Other/unrelated"], unmatched_assets=["Org/app", *OLD_LIST]
    )
    assert decision_unmatched_assets(decision, signal) == ["Org/app", "vendor/image-a"]
    assert decision_images_not_read(decision, signal) == []


def test_a_host_another_source_names_is_still_listed() -> None:
    decision, signal = _stored(
        {"assets": ["srv-9", "1234567"]}, "defender", assets=["A"], unmatched_assets=["srv-9", "1234567"]
    )
    assert decision_unmatched_assets(decision, signal) == ["srv-9", "1234567"]
    assert decision_images_not_read(decision, signal) == []


def test_an_unread_image_blocks_the_patch_close_with_its_own_reason() -> None:
    answer = {"devices": {"a": {"status": "fixed"}}}
    rows: list[dict[str, Any]] = [{"name": "org/app", "asset_id": "a"}, {"name": "vendor/image-a", "image": True}]
    found = versions.patch_unverified(answer, products=[], compared=[], rows=rows)
    assert found["count"] == 1
    assert found["assets"] == [{"name": "vendor/image-a", "reason": versions.UNVERIFIED_IMAGE_NOT_READ}]
    assert versions.patch_unverified(answer, products=[], compared=[], rows=rows[:1])["count"] == 0
