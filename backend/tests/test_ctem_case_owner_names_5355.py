# SPDX-License-Identifier: Apache-2.0

"""#5355 points 9, 10, 11: the owner says why, the history names actors and owners, worked by most active first."""

from __future__ import annotations

import json
from types import SimpleNamespace

from app.services.ctem.cases import case_owner as owner
from app.services.ctem.reporting import case_audit_view as view

TEAM = "7a1b2c3d-0000-4000-8000-000000000001"
PERSON = "7a1b2c3d-0000-4000-8000-000000000002"
OTHER = "7a1b2c3d-0000-4000-8000-000000000003"
AGENT_A = "7a1b2c3d-0000-4000-8000-0000000000aa"
AGENT_B = "7a1b2c3d-0000-4000-8000-0000000000bb"


def _event(**kw: object) -> SimpleNamespace:
    base = {"kind": "owner", "actor": "system", "to_value": None, "reason": None, "evidence": None}
    return SimpleNamespace(**{**base, **kw})


def test_a_person_giving_the_case_to_a_team_reads_team_not_person() -> None:
    details = owner.owner_details([_event(actor=PERSON, to_value=f"group:{TEAM}")])
    assert details["owner_basis"] == {"kind": "team", "team_id": TEAM}
    assert details["owner_route"] == {"version": None, "fallback": False, "set_by": PERSON}


def test_a_person_setting_a_person_stays_person() -> None:
    details = owner.owner_details([_event(actor=PERSON, to_value=OTHER)])
    assert details["owner_basis"] == {"kind": "person"}
    assert details["owner_route"]["set_by"] == PERSON


def test_a_fallback_route_names_its_version_and_says_fallback() -> None:
    reason = f"{owner.FROM_DECIDER} (decide group member, first of 2 by account creation)"
    evidence = json.dumps({"route": 7, "fallback": True, "basis": None, "contributors": []})
    details = owner.owner_details([_event(reason=reason, evidence=evidence, to_value=PERSON)])
    assert details["owner_basis"]["kind"] == "decider"
    assert details["owner_route"] == {"version": 7, "fallback": True, "set_by": None}


def test_an_asset_group_route_is_no_fallback() -> None:
    reason = f"{owner.FROM_GROUP}: Servers (3 of 4 affected assets)"
    evidence = json.dumps({"route": 7, "basis": owner.basis_of(reason), "contributors": []})
    details = owner.owner_details([_event(reason=reason, evidence=evidence, to_value=f"group:{TEAM}")])
    assert details["owner_route"] == {"version": 7, "fallback": False, "set_by": None}


def test_no_owner_event_has_no_route() -> None:
    assert owner.owner_details([])["owner_route"] is None


def test_a_case_given_to_a_team_counts_as_a_person_choice() -> None:
    counts = owner.count_bases([_event(actor=PERSON, to_value=f"group:{TEAM}")], 1)
    assert counts["person"] == 1


def test_owner_values_are_named_person_and_team() -> None:
    history = [{"kind": "owner", "from": PERSON, "to": f"group:{TEAM}"}, {"kind": "state", "from": "a", "to": "b"}]
    people, teams = view.owner_refs(history)
    assert people == {PERSON} and teams == {TEAM}
    assert view.owner_name(f"group:{TEAM}", {}, {TEAM: "Infra"}) == "Infra"
    assert view.owner_name(PERSON, {PERSON: "Ada"}, {}) == "Ada"
    assert view.owner_name(OTHER, {PERSON: "Ada"}, {}) is None
    assert view.owner_name(None, {}, {}) is None


def test_workers_most_active_first_and_only_visible_agents() -> None:
    history = [
        {"actor": AGENT_A, "at": "2026-12-13T10:00:00+00:00"},
        {"actor": AGENT_B, "at": "2026-12-13T10:01:00+00:00"},
        {"actor": AGENT_B, "at": "2026-12-13T10:02:00+00:00"},
        {"actor": "system", "at": "2026-12-13T10:03:00+00:00"},
        {"actor": OTHER, "at": "2026-12-13T10:04:00+00:00"},
    ]
    out = view.workers(history, {AGENT_A: "Loop Orchestrator", AGENT_B: "Threat Relevance Analyst"})
    assert [w["name"] for w in out] == ["Threat Relevance Analyst", "Loop Orchestrator"]
    assert out[0] == {
        "agent_id": AGENT_B,
        "name": "Threat Relevance Analyst",
        "events": 2,
        "last_at": "2026-12-13T10:02:00+00:00",
    }


def test_workers_tie_goes_to_the_latest_writer() -> None:
    history = [
        {"actor": AGENT_A, "at": "2026-12-13T10:00:00+00:00"},
        {"actor": AGENT_B, "at": "2026-12-13T11:00:00+00:00"},
    ]
    out = view.workers(history, {AGENT_A: "A", AGENT_B: "B"})
    assert [w["agent_id"] for w in out] == [AGENT_B, AGENT_A]
