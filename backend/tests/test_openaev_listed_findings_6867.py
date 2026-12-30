# SPDX-License-Identifier: Apache-2.0

"""#6867: what OpenAEV's list of open findings hands over, and which of them are XTM One's own."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.finding_states import PUSHED, HeldFinding
from app.integrations.providers.openaev import finding_states as openaev
from app.integrations.providers.openaev.signal_resync import finding_delivery
from app.services.ctem.cases import openaev_events as events
from app.services.ctem.signals import signal_listeners as listeners


def _row(finding: str = "f1", **facts: Any) -> dict[str, Any]:
    return {
        "finding_id": finding,
        "finding_type": "vulnerability",
        "finding_value": "srv.example.com:3389 (ms-wbt-server, guessed from port)",
        "finding_assets": [{"asset_id": "a-1", "asset_name": "SRV-1"}],
        "finding_created_at": "2026-11-19T01:02:03.456789Z",
        "finding_first_seen": "2026-11-19T01:00:00Z",
        "finding_last_seen": "2026-12-27T02:00:00Z",
        "finding_observation": "ACTIVE",
        **facts,
    }


OURS = {"finding_origin": "xtm_one", "finding_observation": "PASSIVE"}


def _held(finding: str, *, open: bool = True, listed: bool = False) -> HeldFinding:
    return HeldFinding(finding, open, f"id:{finding}", listed=listed)


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """An OpenAEV answering ``pages`` (an error as text) to a search and ``details`` to a read by id."""
    fake = SimpleNamespace(pages=[[]], details={}, searches=[], read=[])

    async def api(_base: str, _headers: Any, _method: str, path: str, _action: str, **kw: Any) -> tuple[Any, Any]:
        answer: Any
        if path == "/api/findings/search":
            fake.searches.append(kw["json"])
            page = fake.pages[kw["json"]["page"]]
            answer = page if isinstance(page, str) else {"content": page, "totalPages": len(fake.pages)}
        else:
            fake.read.append(path)
            answer = fake.details.get(path.rsplit("/", 1)[1], "Error: OpenAEV read failed (HTTP 404 Not Found)")
        return (None, answer) if isinstance(answer, str) else (SimpleNamespace(json=lambda: answer), None)

    async def readers(_integration_id: str) -> tuple[str, list[str | None]]:
        return "OpenAEV", ["known"]

    async def connection(_integration_id: str, _user_id: str | None) -> tuple[str, Any]:
        return "https://openaev.example", {}

    monkeypatch.setattr(openaev, "_api", api)
    monkeypatch.setattr(events, "_readers", readers)
    monkeypatch.setattr(events, "reader_connection", connection)
    return fake


async def test_each_open_finding_is_the_delivery_its_webhook_would_make(source: SimpleNamespace) -> None:
    source.pages = [[_row()], [_row("f2", finding_assets=[], finding_location={"target_name": "srv.example.com"})]]
    read = await openaev.read_states("i", [])
    assert [f.id for f in read.listed] == ["f1", "f2"] and (read.error, read.listed_after) == ("", "")
    first = read.listed[0]
    assert (first.first_seen_at, first.last_seen_at) == (
        datetime(2026, 11, 19, 1, tzinfo=UTC),
        datetime(2026, 12, 27, 2, tzinfo=UTC),
    )
    found = [listeners.match("openaev", f.event, f.payload) for f in read.listed]
    rows = [
        listeners.delivered_finding(
            m[1], provider="openaev", trigger_path=m[0].trigger_path, subject_kind=m[0].subject_kind
        )
        for m in found
        if m is not None
    ]
    assert [(r.asset_key, r.external_id) for r in rows if r] == [("SRV-1", "f1"), ("srv.example.com", "f2")]
    assert source.read == [], "no other read per finding"
    assert source.searches[0]["sorts"][0] == {"property": "finding_created_at", "direction": "ASC"}


async def test_a_list_cut_by_an_error_goes_on_from_the_last_finding_named(source: SimpleNamespace) -> None:
    source.pages = [[_row()], "Error: HTTP 500"]
    source.details = {"f9": _row("f9", finding_status="OPEN")}
    cut = await openaev.read_states("i", [_held("f9")])
    assert cut.states == {"f9": "open"}, "a finding the cut list does not name is read by its id"
    assert [f.id for f in cut.listed] == ["f1"] and cut.error
    assert cut.listed_after == "2026-11-19T01:02:03.000Z"

    source.pages, source.searches = [[_row("f2")]], []
    rest = await openaev.read_states("i", [], listed_after=cut.listed_after)
    created = source.searches[0]["filterGroup"]["filters"][1]
    assert (created["key"], created["operator"], created["values"]) == (
        "finding_created_at",
        "gte",
        ["2026-11-19T01:02:03.000Z"],
    )
    assert [f.id for f in rest.listed] == ["f2"] and rest.listed_after == ""


async def test_a_list_past_the_page_cap_goes_on_and_a_refused_one_stays(
    source: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(openaev, "MAX_PAGES", 1)
    source.pages = [[_row()], [_row("f2")]]
    assert (await openaev.read_states("i", [])).listed_after == "2026-11-19T01:02:03.000Z"
    source.pages = ["Error: OpenAEV authentication failed"]
    refused = await openaev.read_states("i", [_held("f1")], after="f0", listed_after="2026-11-01T00:00:00.000Z")
    assert (refused.listed, refused.states, refused.after, refused.listed_after) == (
        [],
        {},
        "f0",
        "2026-11-01T00:00:00.000Z",
    )
    assert refused.error


async def test_what_xtm_one_pushed_is_told_apart_until_a_simulation_proves_it(source: SimpleNamespace) -> None:
    source.pages = [[_row("ours", **OURS), _row("proven", finding_origin="xtm_one"), _row("theirs")]]
    source.details = {"closed": _row("closed", finding_status="RESOLVED", **OURS)}
    held = [_held(i) for i in ("proven", "theirs", "closed")] + [_held("ours", open=False)]
    read = await openaev.read_states("i", held)
    assert [f.id for f in read.listed] == ["proven", "theirs"]
    assert read.states == {"ours": PUSHED, "closed": PUSHED, "proven": "open", "theirs": "open"}


async def test_a_finding_once_listed_is_deleted_when_openaev_no_longer_knows_it(source: SimpleNamespace) -> None:
    source.pages = [[_row()]]
    assert (await openaev.read_states("i", [_held("gone", listed=True)])).states == {"gone": "deleted"}


@pytest.mark.parametrize(("facts", "ours"), [(OURS, True), ({**OURS, "finding_observation": "ACTIVE"}, False)])
async def test_the_live_and_the_replayed_delivery_carry_the_origin(
    monkeypatch: pytest.MonkeyPatch, facts: dict[str, Any], ours: bool
) -> None:
    replayed = finding_delivery(_row(**facts), "https://openaev.example") or {}
    meta = {"resource_type": "FINDING", "resource_id": "f1", "message": "[finding] Portscan created"}
    live = {"_openaev_event": meta}

    async def read(_integration_id: str, path: str, **_kw: Any) -> Any:
        return _row(**facts) if "/findings/" in path else None

    monkeypatch.setattr(events, "_read_object", read)
    await events.stamp_finding_facts("finding_created", live, integration_id="i", verified=True)
    for payload in (replayed, live):
        assert listeners.delivery_is_xtm_one_authored("openaev", payload) is ours
        assert (listeners.match("openaev", "finding_created", payload) is None) is ours
