# SPDX-License-Identifier: Apache-2.0
"""The validation scopes a case offers, read without a gate (#3052).

Pinned without a database and without a seeded case:
- a bounded case (1 to 50 assets) offers its own assets, the matching sample groups (#6272)
  and custom, one recommended with its reason;
- a broad case offers the default (counted at the gate), the sample groups with
  their inventory counts, and custom, in that order; the sample is the one
  recommendation when a configured group is in the inventory, else the default (#5355);
- a sample group the inventory does not hold is named with no count;
- no sample group set answers the agent's pick of 3;
- ``for_case`` reads the profile and the counts, and never fails the case read.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.validation import validation_scopes as scopes
from app.services.organization import profile as oc

_SAMPLES = [
    {"platform": "Windows", "asset_group_id": "g-win", "name": "Windows sample"},
    {"platform": "Linux", "asset_group_id": "g-lin", "name": "Linux sample"},
]


class _Savepoint:
    """A session stub whose begin_nested records the savepoint and whether it was rolled back."""

    def __init__(self) -> None:
        self.entered = 0
        self.rolled_back = 0

    def begin_nested(self) -> _Savepoint:
        return self

    async def __aenter__(self) -> _Savepoint:
        self.entered += 1
        return self

    async def __aexit__(self, exc_type: Any, _exc: Any, _tb: Any) -> bool:
        if exc_type is not None:
            self.rolled_back += 1
        return False


def test_a_bounded_case_without_a_held_sample_offers_its_own_assets() -> None:
    """#6272: no sample group the inventory holds: the case's assets, recommended, and each group left out says why."""
    out = scopes.candidate_scopes([{"name": "web-01"}, {"name": "web-02"}], _SAMPLES, {})
    assert out["bounded"] is True and out["case_asset_count"] == 2
    assert out["scopes"] == [
        {"kind": "case_assets", "asset_count": 2, "recommended": True},
        {"kind": "custom", "recommended": False, "asset_count": None},
    ]
    assert out["recommended_because"] == "no configured validation sample group can run this case"
    assert [(g["name"], g["reason"]) for g in out["left_out"]] == [
        ("Windows sample", "not in the inventory"),
        ("Linux sample", "not in the inventory"),
    ]


def test_a_broad_case_offers_default_then_sample_then_custom_with_counts() -> None:
    assets = [{"name": f"host-{i}"} for i in range(scopes.BOUNDED_MAX + 1)]
    counts = {
        "g-win": {"name": "Windows sample", "asset_count": 1},
        "g-lin": {"name": "Linux sample", "asset_count": 2},
    }
    out = scopes.candidate_scopes(assets, _SAMPLES, counts)
    assert out["bounded"] is False
    assert out["case_asset_count"] == 51
    assert [s["kind"] for s in out["scopes"]] == ["default", "sample", "custom"]
    default, sample, custom = out["scopes"]
    # #5355: the configured sample group is the one recommendation, as the card and the agent say.
    assert default["recommended"] is False and default["asset_count"] is None and default["count_note"]
    assert sample["recommended"] is True and sample["asset_count"] == 3
    assert [(g["platform"], g["asset_count"], g["in_inventory"]) for g in sample["groups"]] == [
        ("Windows", 1, True),
        ("Linux", 2, True),
    ]
    assert custom == {"kind": "custom", "recommended": False, "asset_count": None}


def test_a_case_with_no_asset_list_is_broad() -> None:
    out = scopes.candidate_scopes([], _SAMPLES, {"g-win": {"name": "W", "asset_count": 4}})
    assert out["bounded"] is False
    sample = out["scopes"][1]
    # The Linux group is not in the inventory: named, no count, so the scope total is unknown.
    assert sample["groups"][1] == {
        "platform": "Linux",
        "asset_group_id": "g-lin",
        "name": "Linux sample",
        "asset_count": None,
        "in_inventory": False,
    }
    assert sample["asset_count"] is None


def test_no_sample_group_answers_the_agent_pick() -> None:
    default, sample, _custom = scopes.candidate_scopes(None, [], {})["scopes"]
    assert sample["groups"] == [] and sample["agent_pick"] == scopes.AGENT_SAMPLE
    # #5355: no configured group, the default stays the one recommendation.
    assert default["recommended"] is True and sample["recommended"] is False


def test_one_scope_is_recommended_and_a_group_out_of_the_inventory_keeps_the_default() -> None:
    """#5355: never two recommendations; a sample group the inventory does not hold is not recommended."""
    for counts in ({"g-win": {"name": "W", "asset_count": 1}}, {}):
        out = scopes.candidate_scopes(None, _SAMPLES, counts)
        assert sum(1 for s in out["scopes"] if s["recommended"]) == 1
    held = scopes.candidate_scopes(None, _SAMPLES, {"g-win": {"name": "W", "asset_count": 1}})
    assert [s["kind"] for s in held["scopes"] if s["recommended"]] == ["sample"]
    unheld = scopes.candidate_scopes(None, _SAMPLES, {})
    assert [s["kind"] for s in unheld["scopes"] if s["recommended"]] == ["default"]


async def test_for_case_reads_the_profile_and_the_inventory_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    org = uuid.uuid4()

    async def _fields(_db: Any, organization_id: Any, names: Any) -> Any:
        assert organization_id == org and tuple(names) == scopes.PROFILE_FIELDS
        return oc.parse_profile({"validation_sample_groups": [_SAMPLES[0]]})

    async def _counts(_db: Any, organization_id: Any, ids: Any) -> dict[str, Any]:
        assert list(ids) == ["g-win"]
        return {"g-win": {"name": "Windows sample", "asset_count": 1, "active_count": 1}}

    monkeypatch.setattr(oc, "fields_profile", _fields)
    monkeypatch.setattr(scopes, "sample_group_counts", _counts)
    db = _Savepoint()
    out = await scopes.for_case(db, SimpleNamespace(id=uuid.uuid4(), organization_id=org), {"assets": []})  # type: ignore[arg-type]
    assert out is not None
    assert db.entered == 1 and db.rolled_back == 0
    assert out["scopes"][1]["asset_count"] == 1


async def test_for_case_never_fails_the_case_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(_db: Any, _org: Any, _names: Any) -> Any:
        raise RuntimeError("database gone")

    monkeypatch.setattr(oc, "fields_profile", _boom)
    case = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4())
    db = _Savepoint()
    assert await scopes.for_case(db, case, {"assets": []}) is None  # type: ignore[arg-type]
    # The failed read rolled back to its savepoint, so the request's transaction stays usable.
    assert db.entered == 1 and db.rolled_back == 1


async def test_for_case_without_an_organization_answers_none() -> None:
    assert await scopes.for_case(None, SimpleNamespace(id=1, organization_id=None), {}) is None  # type: ignore[arg-type]
