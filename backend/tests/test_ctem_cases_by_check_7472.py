# SPDX-License-Identifier: Apache-2.0

"""#7472: the cases of an asset include a case whose check ran on that asset, though no issue names it.

Through the tool handler and the REST list. The row says why it is listed, with the result of the check.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.v1 import ctem_cases as api_module
from app.models.ctem_case import CtemCaseIssue
from app.services.builtin_tools.ctem_cases import UNKNOWN_ASSET_ID
from app.services.ctem.assets import case_check_evidence as evidence
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of
from app.services.inventory import asset_store
from tests.test_ctem_case_tools import _case, env  # noqa: F401 - fixture
from tests.test_ctem_cases_api import api  # noqa: F401 - fixture

SRV_A, SRV_B, SRV_C, TWIN, GONE, SECRET, LAST, HEX_ID = (str(uuid.UUID(int=n << 96 | n)) for n in range(1, 9))
#: A device named like an id, held by a check alone.
HEX_NAME = str(uuid.UUID(int=77))
INVENTORY = {SRV_A: "srv-a", SRV_B: "srv-b", SRV_C: "srv-c", TWIN: "srv-a", LAST: "srv-59"}


def _check(result: str, *assets: tuple[str, str], at: str = "2026-12-30T10:00:00+00:00", **more: Any) -> dict[str, Any]:
    """An active check on *assets*, each ``(name, inventory id)``."""
    held = [{"name": name, "asset_id": asset_id, "matched": name} for name, asset_id in assets]
    return {
        "provider": "openaev",
        "ref": "sim-1",
        "kind": "validation",
        "evidence_type": "exposure",
        "source_mode": "active",
        "conclusive": True,
        "result": result,
        "at": at,
        "assets": held,
        **more,
    }


#: Title -> the checks of the case, whose one issue names "ns1.example.net" alone.
CHECKS: dict[str, list[dict[str, Any]]] = {
    "proven": [_check("failed", ("srv-a", SRV_A), ("srv-b", SRV_B), ("srv-c", SRV_C))],
    "passed": [_check("passed", ("srv-c", SRV_C))],
    "many": [
        _check(
            "failed",
            *((f"srv-{n}", LAST if n == 59 else str(uuid.uuid5(uuid.NAMESPACE_DNS, str(n)))) for n in range(10, 60)),
            ("z", str(uuid.UUID(int=5))),
        ),
        _check("failed", *((f"new-{n}", str(uuid.uuid5(uuid.NAMESPACE_URL, str(n)))) for n in range(50))),
    ],
    "gone": [_check("failed", ("old-host", GONE))],
    "hex": [_check("failed", (HEX_NAME, HEX_ID))],
    "hidden": [_check("failed", ("srv-a", SRV_A), ("secret-host", SECRET))],
}


def _cases() -> tuple[list[Any], view_of.ViewerView]:
    cases, seen = [], {}
    for n, (title, checks) in enumerate(CHECKS.items()):
        issue = SourceIssue(source="opencti", external_id=f"vuln--{n}", name="Open port", assets=("ns1.example.net",))
        case = _case(title=title, remediation_kind="close_exposure", validations=checks)
        cases.append((case, [CtemCaseIssue(case_id=case.id, source="opencti", external_id=f"vuln--{n}", open=False)]))
        if title != "hidden":
            seen[issue.member_id] = issue
    return cases, view_of.ViewerView(issues=seen, open_ids=set(seen))


async def _assets_by_id(_db: object, _org: object, *, asset_id: Any = None, group_id: Any = None) -> Any:
    if group_id is not None:
        return ((SRV_B, "srv-b"), (SRV_C, "srv-c"))
    if str(asset_id) not in INVENTORY:
        raise asset_store.UnknownInventoryIdError("No asset with this id")
    return ((str(asset_id), INVENTORY[str(asset_id)]),)


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> None:
    cases, view = _cases()

    async def _list(*_a: object, **_k: object) -> list[Any]:
        return cases

    async def _viewer(*_a: object, **_k: object) -> view_of.ViewerView:
        return view

    async def _keep(_db: object, kept: list[Any], _view: object) -> list[Any]:
        return kept

    async def _holds_name(_db: object, _org: object, name: str) -> bool:
        return name in INVENTORY.values()

    monkeypatch.setattr(store, "list_cases", _list)
    monkeypatch.setattr(view_of, "viewer_view", _viewer)
    monkeypatch.setattr(view_of, "drop_gone", _keep)
    monkeypatch.setattr(asset_store, "assets_by_id", _assets_by_id)
    monkeypatch.setattr(asset_store, "holds_name", _holds_name)


async def _tool(env: SimpleNamespace, **args: Any) -> dict[str, dict[str, Any]]:  # noqa: F811
    body = json.loads(await env.call("list_ctem_cases", **args))
    assert body["matched"] == len(body["cases"]) == sum(body["counts"].values())
    return {row["title"]: row for row in body["cases"]}


@pytest.mark.parametrize(
    ("asset", "titles"),
    [
        ("srv-a", {"proven"}),
        (" SRV-B ", {"proven"}),
        ("srv-c", {"proven", "passed"}),
        (SRV_A, {"proven"}),
        (SRV_B, {"proven"}),
        (SRV_C, {"proven", "passed"}),
        (TWIN, set()),
        ("srv-59", {"many"}),
        (LAST, {"many"}),
        (GONE, {"gone"}),
        (HEX_NAME, {"hex"}),
        ("secret-host", set()),
        ("ns1.example.net", set(CHECKS) - {"hidden"}),
    ],
)
async def test_the_tool_finds_the_case_by_each_checked_asset(
    env: SimpleNamespace,  # noqa: F811
    stored: None,
    asset: str,
    titles: set[str],
) -> None:
    rows = await _tool(env, asset=asset)
    assert set(rows) == titles
    assert all(("listed_by_check" in row) == (asset != "ns1.example.net") for row in rows.values())
    whole = await _tool(env)
    assert all(row["asset_count"] == whole[title]["asset_count"] for title, row in rows.items())


async def test_a_proven_server_is_counted_and_still_listed_by_its_check(env: SimpleNamespace, stored: None) -> None:  # noqa: F811
    """#7484: the servers a check proved exposed count as devices of the case; no issue names them, so the row says why."""
    rows = await _tool(env, asset=SRV_C)
    assert {title: row["asset_count"] for title, row in rows.items()} == {"proven": 4, "passed": 1}
    assert all("listed_by_check" in row for row in rows.values())


async def test_a_hidden_case_is_refused_in_the_words_of_an_unknown_id(env: SimpleNamespace, stored: None) -> None:  # noqa: F811
    unknown = await env.call("list_ctem_cases", asset=str(uuid.UUID(int=99)))
    assert await env.call("list_ctem_cases", asset=SECRET) == unknown == UNKNOWN_ASSET_ID


async def test_the_row_says_the_result_of_the_check_a_compact_one_too(env: SimpleNamespace, stored: None) -> None:  # noqa: F811
    for args in ({}, {"compact": True}):
        rows = await _tool(env, asset=SRV_C, **args)
        said = {title: row["listed_by_check"] for title, row in rows.items()}
        assert {title: s["result"] for title, s in said.items()} == {"proven": "failed", "passed": "passed"}
        assert all(s["asset"] == "srv-c" and s["asset_id"] == SRV_C for s in said.values())
        assert all(s["why"] == evidence.RAN_ON_IT for s in said.values())


@pytest.mark.parametrize(
    ("params", "titles"),
    [
        ({"asset": "srv-a"}, {"proven"}),
        ({"asset_id": SRV_B}, {"proven"}),
        ({"asset_id": TWIN}, set()),
        ({"asset_group": str(uuid.UUID(int=6))}, {"proven", "passed"}),
        ({"asset": "secret-host"}, set()),
    ],
)
async def test_the_rest_list_finds_it_too(api: Any, stored: None, params: dict[str, str], titles: set[str]) -> None:  # noqa: F811
    api_module._ended_list_reads.clear()
    async with api.client as client:
        answer = await client.get("/api/v1/ctem-cases", params=params)
    body = answer.json()
    assert answer.status_code == 200 and body["total"] == sum(body["counts"].values()) == len(titles)
    assert {row["title"] for row in body["cases"]} == titles
    assert all(row["listed_by_check"]["result"] in ("failed", "passed") for row in body["cases"])


def _read(*checks: dict[str, Any], ids: set[str] | None = None, names: tuple[str, ...] = ("srv-a",)) -> Any:
    return evidence.reading_on(list(checks), kind="close_exposure", names=set(names), ids=ids)


def test_the_newest_result_that_settles_the_asset_is_told() -> None:
    on_a = ("srv-a", SRV_A)
    later = {"at": "2026-12-31T10:00:00+00:00"}
    failed, passed = _check("failed", on_a), _check("passed", on_a, **later)
    assert _read(failed, passed)["result"] == "passed"
    assert _read(passed, failed)["result"] == "passed", "the date of the evidence decides, not the order"
    assert _read(failed, _check("pending", on_a, **later, conclusive=None))["result"] == "failed"
    assert _read(_check("passed", on_a, conclusive=False))["result"] == "inconclusive"
    closed_at_source = {"result": "passed", "kind": "rescan", "at": later["at"]}
    assert _read(failed, closed_at_source)["result"] == "passed", (
        "a pass of the whole case clears it, as on the case page"
    )
    assert _read(failed, closed_at_source | {"asset_count": 2})["result"] == "failed", "a count says it may be a part"
    assert _read(failed, _check("passed", ("srv-a", TWIN), **later), ids={SRV_A})["result"] == "failed", "its namesake"
    planned = _read(_check("pending", on_a))
    assert (planned["result"], planned["why"]) == ("pending", evidence.PLANNED_ON_IT)


def test_a_pass_a_reopening_overruled_is_never_told_as_a_pass() -> None:
    from datetime import UTC, datetime

    from app.services.ctem.core import check_results, reopened_proof

    check = _check("passed", ("srv-a", SRV_A))
    check[check_results.BEFORE_REOPENING] = reopened_proof.mark(datetime(2026, 12, 31, tzinfo=UTC))
    assert _read(check)["result"] == "inconclusive"


def test_of_several_assets_the_one_still_exposed_is_told() -> None:
    said = _read(_check("passed", ("srv-a", SRV_A)), _check("failed", ("srv-b", SRV_B)), names=(), ids={SRV_A, SRV_B})
    assert (said["asset"], said["result"]) == ("srv-b", "failed")


def test_a_check_that_only_names_the_asset_is_compared_by_name() -> None:
    named = _check("failed", run_order=["Srv-A"], unresolved=["Srv-A"])
    assert _read(named) == _read(named, ids={SRV_A}) != None  # noqa: E711
    assert _read(named)["asset_id"] is None
    assert _read(_check("failed", ("srv-a", TWIN), run_order=["srv-a"]), ids={SRV_A}) is None, "the check holds its id"
    assert _read(_check("passed", ("srv-a", SRV_A)), named | {"at": "2026-12-31"}, ids={SRV_A})["result"] == "failed"


@pytest.mark.parametrize("checks", [None, [], [None, "x"], [{"result": "failed", "scope": "case_assets"}]])
def test_a_check_of_the_whole_case_names_no_asset(checks: Any) -> None:
    assert evidence.reading_on(checks, kind="close_exposure", names={"srv-a"}) is None
