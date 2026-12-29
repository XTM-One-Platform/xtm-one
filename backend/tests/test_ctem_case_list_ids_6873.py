"""``list_ctem_cases`` on the ids an agent passes (#6873), through the tool handler.

1. ``asset`` takes a name or an inventory id: the id lists the cases of its own device alone, a name those of
   every device that has it, and a device whose name looks like an id is found by that name.
2. An id the inventory no longer holds is found on the visible case that keeps it. An id in neither is refused,
   in the same words whether a case the person cannot see holds it or none does.
3. A malformed owner id and an unknown priority are refused, never read as no filter or as 0 cases.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CASE_PRIORITIES, CtemCaseIssue
from app.services.builtin_tools.ctem_cases import UNKNOWN_ASSET_ID
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of
from app.services.inventory import asset_store
from tests.test_ctem_case_tools import _case, env  # noqa: F401 - fixture

WEB, LAPTOP, NAMESAKE, GONE, SECRET, ID_NAMED, QUIET = (str(uuid.UUID(int=n << 96 | n)) for n in range(1, 8))
#: Names that look like ids: a device on a case, and one the inventory holds with no case.
HEX_NAME, QUIET_HEX_NAME = str(uuid.UUID(int=77)), str(uuid.UUID(int=78))
INVENTORY = {
    WEB: "Web-01",
    LAPTOP: "macbook-pro",
    NAMESAKE: "macbook-pro",
    ID_NAMED: HEX_NAME,
    QUIET: QUIET_HEX_NAME,
}


def _issue(n: int, *assets: tuple[str, str]) -> SourceIssue:
    """An issue naming *assets*, each ``(name, inventory id)``; an empty id: the issue only names it."""
    return SourceIssue(
        source="opencti",
        external_id=f"vuln--{n}",
        name=f"CVE-2026-{n}",
        assets=tuple(name for name, _ in assets),
        asset_ids=tuple((name, asset_id) for name, asset_id in assets if asset_id),
    )


#: Title of each case -> its one issue; the person sees every issue but "hidden"'s.
CASES = {
    "web held": _issue(1, ("Web-01", WEB)),
    "web named": _issue(2, ("web-01", "")),
    "laptop": _issue(3, (f"macbook-pro ({LAPTOP[:8]})", LAPTOP)),
    "namesake": _issue(4, (f"macbook-pro ({NAMESAKE[:8]})", NAMESAKE)),
    "retired": _issue(5, ("old-host", GONE)),
    "hex": _issue(6, (HEX_NAME, ID_NAMED)),
    "hidden": _issue(7, ("secret-host", SECRET)),
}


@pytest.fixture
def seeded(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    cases = [(_case(title=title), issue) for title, issue in CASES.items()]
    seen = {i.member_id: i for title, i in CASES.items() if title != "hidden"}

    async def _list(_db: object, *, organization_id: object, vertical: object) -> list[Any]:
        return [
            (c, [CtemCaseIssue(case_id=c.id, source=i.source, external_id=i.external_id, open=True)]) for c, i in cases
        ]

    async def _viewer(*_a: object, **_k: object) -> view_of.ViewerView:
        return view_of.ViewerView(issues=seen, open_ids=set(seen))

    async def _assets_by_id(_db: object, _org: object, *, asset_id: uuid.UUID) -> tuple[tuple[str, str], ...]:
        if str(asset_id) not in INVENTORY:
            raise asset_store.UnknownInventoryIdError("No asset with this id")
        return ((str(asset_id), INVENTORY[str(asset_id)]),)

    async def _holds_name(_db: object, _org: object, name: str) -> bool:
        return name.casefold() in {held.casefold() for held in INVENTORY.values()}

    async def _keep(_db: object, cases: list[Any], _view: object) -> list[Any]:
        return cases

    monkeypatch.setattr(store, "list_cases", _list)
    monkeypatch.setattr(view_of, "viewer_view", _viewer)
    monkeypatch.setattr(view_of, "drop_gone", _keep)
    monkeypatch.setattr(asset_store, "assets_by_id", _assets_by_id)
    monkeypatch.setattr(asset_store, "holds_name", _holds_name)
    return env


async def _titles(env: SimpleNamespace, **args: Any) -> list[str]:  # noqa: F811
    body = json.loads(await env.call("list_ctem_cases", **args))
    assert body["matched"] == len(body["cases"])
    return sorted(row["title"] for row in body["cases"])


async def test_a_unique_name_and_its_id_list_the_same_cases(seeded: SimpleNamespace) -> None:
    """The issue that only names the asset is found by the id too; the id is read in any case."""
    for asset in ("web-01", WEB, f" {WEB.upper()} "):
        assert await _titles(seeded, asset=asset) == ["web held", "web named"], asset


async def test_two_devices_of_one_name_are_told_apart_by_id_only(seeded: SimpleNamespace) -> None:
    assert await _titles(seeded, asset="macbook-pro") == ["laptop", "namesake"]
    assert await _titles(seeded, asset=LAPTOP) == ["laptop"]
    assert await _titles(seeded, asset=NAMESAKE) == ["namesake"]


async def test_an_id_that_left_the_inventory_lists_the_visible_case_that_holds_it(seeded: SimpleNamespace) -> None:
    assert await _titles(seeded, asset=GONE) == ["retired"]


async def test_an_id_in_neither_is_refused_and_a_hidden_case_reads_the_same(seeded: SimpleNamespace) -> None:
    unknown = await seeded.call("list_ctem_cases", asset=str(uuid.UUID(int=99)))
    hidden = await seeded.call("list_ctem_cases", asset=SECRET)
    assert unknown == hidden == UNKNOWN_ASSET_ID and "matched" not in unknown


async def test_a_name_that_looks_like_an_id_is_read_as_a_name(seeded: SimpleNamespace) -> None:
    assert await _titles(seeded, asset=HEX_NAME) == ["hex"]
    assert await _titles(seeded, asset=QUIET_HEX_NAME) == [], "a known device with no case, never an unknown id"


async def test_a_name_and_no_asset_answer_as_before(seeded: SimpleNamespace) -> None:
    assert await _titles(seeded) == sorted(set(CASES) - {"hidden"})
    assert await _titles(seeded, asset="  ") == sorted(set(CASES) - {"hidden"})
    assert await _titles(seeded, asset="no-such-host") == []


@pytest.mark.parametrize("field", ["owner_user_id", "owner_group_id"])
async def test_a_malformed_owner_id_is_refused(seeded: SimpleNamespace, field: str) -> None:
    answer = await seeded.call("list_ctem_cases", asset="web-01", **{field: "not-an-id"})
    assert answer.startswith(f"{field} must be a ") and "Nothing was listed" in answer
    assert await _titles(seeded, asset="web-01", **{field: ""}) == ["web held", "web named"]
    assert await _titles(seeded, asset="web-01", **{field: str(uuid.UUID(int=5))}) == []


@pytest.mark.parametrize("priority", ["P1", "High", "urgent"])
async def test_an_unknown_priority_is_refused_with_the_accepted_values(seeded: SimpleNamespace, priority: str) -> None:
    answer = await seeded.call("list_ctem_cases", priority=priority)
    assert answer.startswith(f"Unknown priority {priority!r}") and all(p in answer for p in CASE_PRIORITIES)
    assert "Nothing was listed" in answer


async def test_every_accepted_priority_is_listed(seeded: SimpleNamespace) -> None:
    listed = [title for p in CASE_PRIORITIES for title in await _titles(seeded, priority=p)]
    assert sorted(listed) == sorted(set(CASES) - {"hidden"})
