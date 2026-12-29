"""#6430: an evidence request's assets part not read as a host is reported, never dropped silently.

``update_ctem_case`` with ``evidence_request.assets`` = ``developer laptops host-a, host-b`` used to add
``host-b`` to the case assets and drop ``developer laptops host-a`` with no trace: the part holds words, so
it is never read as a host (never guessed, #6306), but the tool answer and the case read now name it in
``evidence_assets_not_read`` so the caller rewrites it; the schema describes the field.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_case_assets as case_assets
from app.services import ctem_gate_order as gate_order
from tests.test_ctem_case_tools import env  # noqa: F401 - fixture

T0 = datetime(2026, 12, 21, 8, 0, tzinfo=UTC)


def _request(assets: str, status: str = "open", minutes: int = 0, what: str = "Confirm") -> Any:
    return SimpleNamespace(
        kind="evidence_request", to_value=status, reason=what, evidence=assets, at=T0 + timedelta(minutes=minutes)
    )


def test_a_part_with_words_is_reported_beside_the_hosts_read() -> None:
    hosts, not_read = case_assets.evidence_host_parts("repository x; developer laptops host-a, host-b")
    assert hosts == ["host-b"]
    assert not_read == ["repository x", "developer laptops host-a"]


def test_a_pure_sentence_is_never_a_host_and_is_reported() -> None:
    assert case_assets.evidence_host_parts("all developer laptops") == ([], ["all developer laptops"])


def test_a_part_is_either_a_host_or_reported_never_absent_from_both() -> None:
    text = "developer laptops host-a, host-b"
    events = [_request(text)]
    hosts = case_assets.decision_hosts(events)
    reported = case_assets.decision_parts_not_read(events)
    assert hosts == ["host-b"]
    assert reported == ["developer laptops host-a"]


def test_the_case_read_names_the_open_requests_parts_once_and_not_the_answered_ones() -> None:
    events = [
        _request("all developer laptops, host-1"),
        _request("All  developer laptops", minutes=1),
        # Another request, answered: an answer clears the request that names the same thing (#7276).
        _request("the old server", minutes=1, what="Confirm the owner"),
        _request("the old server", status="answered", minutes=2, what="Confirm the owner"),
    ]
    assert case_assets.decision_parts_not_read(events) == ["all developer laptops"]
    assert case_assets.decision_hosts(events) == ["host-1"]


def test_the_tool_schema_describes_the_assets_field(env: SimpleNamespace) -> None:  # noqa: F811
    update = next(d for d in env.defs if d.name == "update_ctem_case")
    assets = update.input_schema["properties"]["evidence_request"]["properties"]["assets"]
    assert "Host names only" in assets["description"]


async def test_the_tool_answer_names_the_parts_not_read(env: SimpleNamespace) -> None:  # noqa: F811
    answer = await env.call(
        "update_ctem_case",
        case_id=str(env.case.id),
        evidence_request={
            "what": "Confirm the version",
            "assets": "developer laptops host-a, host-b",
            "status": "open",
        },
    )
    assert json.loads(answer)["updated"]["evidence_assets_not_read"] == ["developer laptops host-a"]


async def test_the_tool_answer_warns_on_a_change_asked_on_an_unconfirmed_exposure(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gate_order, "unconfirmed_exposure", lambda _events: {"score": 30, "bar": 50})
    request = {"what": "the build", "assets": "host-a", "reader": "none", "remediation": "update, proven by the build"}
    answer = await env.call("update_ctem_case", case_id=str(env.case.id), evidence_request=request)
    updated = json.loads(answer)["updated"]
    assert "evidence_request" in updated["changed"] and "below the bar of 50" in updated["warning"]


async def test_the_tool_answer_has_no_key_when_every_part_is_a_host(env: SimpleNamespace) -> None:  # noqa: F811
    answer = await env.call(
        "update_ctem_case",
        case_id=str(env.case.id),
        evidence_request={"what": "Confirm the version", "assets": "host-a, host-b", "status": "open"},
    )
    assert "evidence_assets_not_read" not in json.loads(answer)["updated"]
