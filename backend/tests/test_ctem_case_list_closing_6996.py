"""``list_ctem_cases`` on the cases closed since a date or for a reason, in a short form (#6996), through the handler.

1. ``state_since_from``, ``resolution_kind`` and ``remediation_kind`` narrow the rows and ``matched``, never the
   counts by state. A bad value is refused, never read as no filter.
2. A case with no state date is left out by the date filter, and the answer says how many were.
3. ``compact`` and ``fields`` shorten the rows, and a read whose keys are not answered is not made.
4. A call with none of them answers as before, in the same order.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import REMEDIATION_KINDS, RESOLUTION_KINDS, CtemCaseIssue
from app.services.builtin_tools.ctem_case_list import CASE_KEYS, CASE_SORTS, COMPACT_CASE_KEYS
from app.services.ctem.assets import version_match, version_missing
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_routing as routing
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.scoping import case_history
from tests.test_ctem_case_tools import _case, env  # noqa: F401 - fixture

NOON = datetime(2026, 12, 20, 12, tzinfo=UTC)
#: Title of each case -> its fields; the person sees every case but "hidden" and "hidden undated".
CASES: dict[str, dict[str, Any]] = {
    "before": {"state": "resolved", "state_since": NOON - timedelta(seconds=1), "resolution_kind": "fixed"},
    "at noon": {"state": "resolved", "state_since": NOON, "resolution_kind": "accepted_risk"},
    "after": {
        "state": "resolved",
        "state_since": NOON + timedelta(days=2),
        "resolution_kind": "fixed",
        "remediation_kind": "patch",
    },
    "undated": {"state": "resolved", "state_since": None, "resolution_kind": "fixed"},
    "open": {"state": "new", "state_since": NOON + timedelta(days=1)},
    "open undated": {"state": "new", "state_since": None},
    "hidden": {"state": "resolved", "state_since": NOON + timedelta(days=3), "resolution_kind": "fixed"},
    "hidden undated": {"state": "resolved", "state_since": None, "resolution_kind": "fixed"},
}
VISIBLE = sorted(title for title in CASES if not title.startswith("hidden"))
COUNTS = {"resolved": 4, "new": 2}
#: The keys a full row carries only when they say something.
OCCASIONAL = {"asset_count_as_of", "asset_count_reason", "version_inventory_unread", "catch_up", "listed_by_check"}


def _seed(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, cases: dict[str, dict[str, Any]]) -> None:  # noqa: F811
    issues = {
        title: SourceIssue(source="opencti", external_id=f"vuln--{n}", name=f"CVE-2026-{n}", cvss=float(n % 10))
        for n, title in enumerate(cases)
    }
    listed = [
        (
            (case := _case(title=title, **fields)),
            [CtemCaseIssue(case_id=case.id, source="opencti", external_id=issues[title].external_id, open=True)],
        )
        for title, fields in cases.items()
    ]
    seen = {i.member_id: i for title, i in issues.items() if not title.startswith("hidden")}
    env.reads = []

    async def _list(_db: object, **_scope: object) -> list[Any]:
        env.reads.append("cases")
        return listed

    async def _viewer(*_a: object, **_k: object) -> view_of.ViewerView:
        return view_of.ViewerView(issues=seen, open_ids=set(seen))

    async def _keep(_db: object, kept: list[Any], _view: object) -> list[Any]:
        return kept

    async def _events(_db: object, case_ids: list[Any]) -> dict[Any, list[Any]]:
        env.reads.append("history")
        return {cid: [] for cid in case_ids}

    async def _versions(_db: object, rows: list[dict[str, Any]], **_k: object) -> list[str]:
        env.reads.append("versions")
        for row in rows:
            row.pop(version_missing.MARKS, None)
        return []

    async def _places(_db: object, case_ids: list[Any], **_k: object) -> dict[str, dict[str, Any]]:
        env.reads.append("backlog")
        return {}

    monkeypatch.setattr(store, "list_cases", _list)
    monkeypatch.setattr(case_history, "events_of", _events)
    monkeypatch.setattr(view_of, "viewer_view", _viewer)
    monkeypatch.setattr(view_of, "drop_gone", _keep)
    monkeypatch.setattr(version_match, "reconcile_rows_unverified", _versions)
    monkeypatch.setattr(routing, "catch_up_places", _places)


@pytest.fixture
def seeded(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    _seed(env, monkeypatch, CASES)
    return env


async def _read(env: SimpleNamespace, **args: Any) -> dict[str, Any]:  # noqa: F811
    body: dict[str, Any] = json.loads(await env.call("list_ctem_cases", **args))
    return body


def _titles(body: dict[str, Any]) -> list[str]:
    assert body["matched"] == len(body["cases"])
    return sorted(row["title"] for row in body["cases"])


@pytest.mark.parametrize(
    "since", ["2026-12-20T12:00:00Z", "2026-12-20T12:00:00", "2026-12-20T14:00:00+02:00"], ids=["z", "no-zone", "zone"]
)
async def test_the_cases_resolved_since_a_time(seeded: SimpleNamespace, since: str) -> None:
    """The time itself is in; a value with no zone is UTC; a case the person cannot see is in no number."""
    body = await _read(seeded, state="resolved", state_since_from=since)
    assert _titles(body) == ["after", "at noon"]
    assert body["left_out_undated"] == 1, "the resolved visible case with no date, neither the open nor the hidden one"


async def test_a_date_reads_as_its_midnight_and_counts_every_undated_case(seeded: SimpleNamespace) -> None:
    body = await _read(seeded, state_since_from="2026-12-21")
    assert _titles(body) == ["after", "open"] and body["left_out_undated"] == 2
    everything_dated = await _read(
        seeded, state="resolved", resolution_kind="accepted_risk", state_since_from="2026-12-01"
    )
    assert _titles(everything_dated) == ["at noon"] and everything_dated["left_out_undated"] == 0


async def test_the_reason_and_the_fix_filter_the_rows(seeded: SimpleNamespace) -> None:
    assert _titles(await _read(seeded, resolution_kind="fixed")) == ["after", "before", "undated"]
    assert _titles(await _read(seeded, remediation_kind="patch")) == ["after"]
    assert _titles(await _read(seeded, resolution_kind="accepted_risk", remediation_kind="patch")) == []


async def test_the_counts_by_state_stay_those_of_every_case(seeded: SimpleNamespace) -> None:
    """``matched`` is the filtered total, and the tool says so (#6996 point 3)."""
    for args in ({}, {"state_since_from": "2026-12-20"}, {"resolution_kind": "fixed"}, {"remediation_kind": "patch"}):
        counts = (await _read(seeded, **args))["counts"]
        assert {state: n for state, n in counts.items() if n} == COUNTS, args
    (listing,) = [d for d in seeded.defs if d.name == "list_ctem_cases"]
    assert "matched: the filtered total; counts by state: narrowed by asset only" in listing.description


@pytest.mark.parametrize(
    ("field", "value", "accepted"),
    [
        ("resolution_kind", "Fixed", RESOLUTION_KINDS),
        ("remediation_kind", "reboot", REMEDIATION_KINDS),
        ("sort", "newest", CASE_SORTS),
    ],
)
async def test_an_unknown_value_is_refused_with_the_accepted_ones(
    seeded: SimpleNamespace, field: str, value: str, accepted: tuple[str, ...]
) -> None:
    answer = await seeded.call("list_ctem_cases", **{field: value})
    assert answer == f"Unknown {field} {value!r}: one of {', '.join(accepted)}. Nothing was listed."
    assert seeded.reads == []


@pytest.mark.parametrize("value", ["yesterday", "2026-13-01", "  "])
async def test_a_malformed_date_is_refused(seeded: SimpleNamespace, value: str) -> None:
    answer = await seeded.call("list_ctem_cases", state_since_from=value)
    assert answer.startswith("state_since_from must be an ISO-8601 date or time") and "Nothing was listed" in answer
    assert seeded.reads == []


async def test_the_latest_state_change_comes_first(seeded: SimpleNamespace) -> None:
    dated = [row["title"] for row in (await _read(seeded, sort="state_since"))["cases"]]
    assert dated[:4] == ["after", "open", "at noon", "before"] and set(dated[4:]) == {"undated", "open undated"}
    first = await _read(seeded, sort="state_since", limit=1)
    second = await _read(seeded, sort="state_since", limit=1, offset=1)
    assert [first["cases"][0]["title"], second["cases"][0]["title"]] == ["after", "open"]
    assert first["matched"] == len(VISIBLE)


async def test_a_call_with_none_of_them_answers_as_before(seeded: SimpleNamespace) -> None:
    body = await _read(seeded)
    assert _titles(body) == VISIBLE and list(body) == ["vertical", "counts", "matched", "cases", "scope"]
    assert body["cases"] == sorted(body["cases"], key=view_of.list_sort_key)
    assert body == await _read(seeded, sort="priority")
    assert seeded.reads == ["cases", "history", "versions", "backlog"] * 2


async def test_the_fields_offered_are_the_keys_of_a_full_row(seeded: SimpleNamespace) -> None:
    """A key added to the row and not to ``CASE_KEYS`` could not be asked for."""
    assert len(set(CASE_KEYS)) == len(CASE_KEYS)
    served = {key for row in (await _read(seeded))["cases"] for key in row}
    assert served <= set(CASE_KEYS) and set(CASE_KEYS) - served <= OCCASIONAL


async def test_a_compact_page_is_short(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _seed(env, monkeypatch, {f"case {n}": dict(CASES["after"]) for n in range(60)})
    full = await env.call("list_ctem_cases", limit=50)
    env.reads.clear()
    short = await env.call("list_ctem_cases", limit=50, compact=True)
    body = json.loads(short)
    assert body["matched"] == 60 and len(body["cases"]) == 50
    assert all(tuple(row) == tuple(k for k in COMPACT_CASE_KEYS if k != "listed_by_check") for row in body["cases"])
    assert [r["id"] for r in body["cases"]] == [r["id"] for r in json.loads(full)["cases"]]
    assert len(short) * 5 < len(full)
    assert env.reads == ["cases"], "no history, no running version, no evidence request, no backlog"


@pytest.mark.parametrize(
    ("fields", "reads"),
    [
        (["id", "resolution_kind"], []),
        ("title, state_since", []),
        (["id", "url"], []),
        (["id", "asset_count"], ["history"]),
        (["id", "version_unverified"], ["history", "versions"]),
        (["id", "version_missing"], ["history", "versions"]),
        (["id", "catch_up"], ["backlog"]),
    ],
)
async def test_fields_keep_the_asked_keys_and_make_their_reads_alone(
    seeded: SimpleNamespace, fields: list[str] | str, reads: list[str]
) -> None:
    whole = {row["id"]: row for row in (await _read(seeded))["cases"]}
    seeded.reads.clear()
    body = await _read(seeded, fields=fields)
    asked = [f.strip() for f in fields.split(",")] if isinstance(fields, str) else fields
    if "id" in asked:
        assert body["cases"] == [{k: whole[r["id"]][k] for k in asked if k in whole[r["id"]]} for r in body["cases"]]
    assert body["matched"] == len(VISIBLE) and all(set(row) <= set(asked) for row in body["cases"])
    assert seeded.reads == ["cases", *reads]


async def test_an_unknown_field_is_refused_with_the_valid_ones(seeded: SimpleNamespace) -> None:
    refused = await seeded.call("list_ctem_cases", fields=["id", "nope"])
    assert refused.startswith("Refused: unknown fields nope; valid fields: ") and ", ".join(CASE_KEYS) in refused
    short = await seeded.call("list_ctem_cases", compact=True, fields=["priority"])
    assert f"valid fields: {', '.join(COMPACT_CASE_KEYS)}." in short
    assert seeded.reads == []
    assert (await _read(seeded, compact=True, fields=["title"], sort="state_since", limit=1))["cases"] == [
        {"title": "after"}
    ]
