"""The case routing the CTEM settings show (#4963): the open cases counted per routing step."""

from __future__ import annotations

import json
from types import SimpleNamespace

from app.services.ctem.cases import case_owner as owner_of


def _event(reason: str | None, actor: str = "system", basis: dict[str, object] | None = None) -> SimpleNamespace:
    evidence = json.dumps({"basis": basis}) if basis is not None else None
    return SimpleNamespace(kind="owner", actor=actor, reason=reason, evidence=evidence)


def test_the_steps_are_listed_in_routing_order() -> None:
    assert owner_of.ROUTING_BASES[:4] == ("asset_group", "primary_asset", "default", "decider")


def test_each_open_case_counts_once_by_its_newest_owner_basis() -> None:
    events = [
        _event(f"{owner_of.FROM_GROUP}: All endpoints (3 of 4 affected assets)"),
        _event(f"{owner_of.FROM_PRIMARY}: Payments"),
        _event(owner_of.FROM_DEFAULT),
        _event(owner_of.FROM_DEFAULT, basis={"kind": "default"}),
        _event(f"{owner_of.FROM_DECIDER} (administrator)"),
        _event(None, actor="admin@example.com"),
        _event(owner_of.FROM_KEPT),
    ]
    counts = owner_of.count_bases(events, open_cases=9)
    assert counts == {"asset_group": 1, "primary_asset": 1, "default": 2, "decider": 1, "person": 1, "other": 3}
    assert sum(counts.values()) == 9


def test_no_open_case_counts_nothing() -> None:
    assert set(owner_of.count_bases([], open_cases=0).values()) == {0}
