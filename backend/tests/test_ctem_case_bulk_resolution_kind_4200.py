"""A bulk resolve says how the cases were closed (#4200).

``bulk_update_ctem_cases`` and ``POST /ctem-cases/bulk`` take ``resolution_kind``
as ``update_ctem_case`` does, passed to each case's update: an agent closing cases
that no longer apply resolves them ``not_relevant`` in one call; an unknown kind
fails each case with the reason the single update gives; none keeps the derived
kind (``closed_by_decision`` without a passing validation, #2675).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from app.models.ctem_case import DEFAULT_RESOLUTION_KIND
from tests.test_ctem_case_tools import _case, env  # noqa: F401 - fixture
from tests.test_ctem_cases_api import api  # noqa: F401 - fixture

EVIDENCE = "Not relevant: the asset left the scope"


def _two_cases(env: SimpleNamespace) -> list[str]:  # noqa: F811
    """The fixture case and a second one the acting user sees through the same issue."""
    other = _case(title="Upgrade OpenSSL to 3.0.15", keys=["upgrade:openssl@3.0.15"])
    env.created[other.id] = other
    return [str(env.case.id), str(other.id)]


def test_the_bulk_tool_schema_offers_the_kind(env: SimpleNamespace) -> None:  # noqa: F811
    bulk = next(d for d in env.defs if d.name == "bulk_update_ctem_cases")
    assert "resolution_kind" in bulk.input_schema["properties"]


async def test_a_bulk_resolve_closes_both_cases_not_relevant(env: SimpleNamespace) -> None:  # noqa: F811
    ids = _two_cases(env)
    body = json.loads(
        await env.call(
            "bulk_update_ctem_cases",
            case_ids=ids,
            state="resolved",
            resolution_kind="not_relevant",
            reason="Out of scope",
            evidence=EVIDENCE,
        )
    )
    assert set(body["updated"]) == set(ids) and body["failed"] == []
    cases = [env.case, *env.created.values()]
    assert {(c.state, c.resolution_kind) for c in cases} == {("resolved", "not_relevant")}


async def test_an_unknown_kind_fails_each_case_with_the_single_update_reason(env: SimpleNamespace) -> None:  # noqa: F811
    ids = _two_cases(env)
    single = await env.call(
        "update_ctem_case", case_id=ids[0], state="resolved", resolution_kind="gone", evidence=EVIDENCE
    )
    assert single.startswith("Refused: unknown resolution kind 'gone'")
    body = json.loads(
        await env.call(
            "bulk_update_ctem_cases", case_ids=ids, state="resolved", resolution_kind="gone", evidence=EVIDENCE
        )
    )
    assert body["updated"] == []
    assert {f["id"] for f in body["failed"]} == set(ids)
    assert {f["reason"] for f in body["failed"]} == {single}
    assert {c.state for c in [env.case, *env.created.values()]} == {"new"}


async def test_a_bulk_resolve_without_a_kind_keeps_the_derived_kind(env: SimpleNamespace) -> None:  # noqa: F811
    ids = _two_cases(env)
    body = json.loads(await env.call("bulk_update_ctem_cases", case_ids=ids, state="resolved", evidence=EVIDENCE))
    assert set(body["updated"]) == set(ids)
    assert {c.resolution_kind for c in [env.case, *env.created.values()]} == {DEFAULT_RESOLUTION_KIND}


async def test_the_bulk_route_resolves_with_the_kind_and_fails_an_unknown_one(api: SimpleNamespace) -> None:  # noqa: F811
    async with api.client as client:
        refused = await client.post(
            "/api/v1/ctem-cases/bulk",
            json={"case_ids": [str(api.case.id)], "state": "resolved", "resolution_kind": "gone", "evidence": "x"},
        )
        assert refused.status_code == 200, refused.text
        assert refused.json()["updated"] == []
        assert refused.json()["failed"] == [{"id": str(api.case.id), "reason": "unknown resolution kind 'gone'"}]
        assert api.case.state == "new"
        resolved = await client.post(
            "/api/v1/ctem-cases/bulk",
            json={
                "case_ids": [str(api.case.id)],
                "state": "resolved",
                "resolution_kind": "not_relevant",
                "evidence": EVIDENCE,
            },
        )
    assert resolved.status_code == 200 and resolved.json()["updated"] == [str(api.case.id)]
    assert (api.case.state, api.case.resolution_kind) == ("resolved", "not_relevant")
