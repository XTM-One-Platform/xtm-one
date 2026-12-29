# SPDX-License-Identifier: Apache-2.0

"""#4835: a patch case's Mobilize ticket lists the case's own assets, never the organization's.

The affected-assets line came from an organization-wide version read: a device of another case
running the product below its fix was listed, and a case member with no reading was dropped.
The line is now built from the case's members as the case page builds them; a member with no
reading is listed (doubt counts as exposure), and the disagreement is noted on the case.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCase
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import ticket_record
from app.services.ctem.ticketing import ticketing as ctem_ticketing

NOW = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)


def _assets_listed(names: str) -> str:
    """The Affected assets section of a ticket body listing *names* (#5688: a bulleted list)."""
    return "\n".join([ctem_ticketing.ASSETS_SECTION_HEADING, "", *(f"- {n}" for n in names.split(", ")), ""])


PRODUCT, FIX = "Google Chrome", "157.0.8103.50"
#: A session stand-in: the paths under test read through the monkeypatched helpers only.
DB: Any = SimpleNamespace()


def _case(**kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title=f"Patch CVE-2026-1 on {PRODUCT}",
        remediation_kind="patch",
        trigger_path="new_vulnerability",
        state="new",
        severity="P1",
        product_label=PRODUCT,
        fixed_version=FIX,
        fixed_versions={PRODUCT: FIX},
        created_at=NOW,
        sla_due_at=None,
    )
    base.update(kw)
    return CtemCase(**base)


def _entry(asset_id: str, status: str | None) -> dict[str, Any]:
    return {"asset_id": asset_id, "versions": [f"{PRODUCT} 1"], "sources": ["intune"], "status": status}


def _issues(*names: str) -> list[dict[str, Any]]:
    return [{"assets": [n], "open": True} for n in names]


def _case_page(names: list[str], merged: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The case page's affected assets for *names* over the inventory entries *merged* (pure path)."""
    answer = versions.affected_assets(_issues(*names))
    versions.exposed_first(versions.join_patch_assets(answer, merged))
    return versions.set_apart_unaffected(answer)


def test_acceptance_1_the_line_lists_the_members_never_a_device_outside_the_case() -> None:
    # D1 below the fix, D2 not comparable, D3 no reading; D4 outside the case below the fix.
    merged = {"d1": _entry("a1", "below_fixed"), "d2": _entry("a2", "unknown"), "d4": _entry("a4", "below_fixed")}
    page = _case_page(["D1", "D2", "D3"], merged)
    # The version read joins D4 on the case page; the ticket never lists it.
    assert "d4" in {r["name"] for r in page["assets"]}
    scope = versions.ticket_scope_of(page)
    assert scope["names"] == ["D1", "D2", "D3"]
    assert scope["more"] == 0
    assert scope["joined"] == ["d4"]
    assert scope["unread"] == ["D3"]
    draft = ctem_ticketing.draft_of(
        _case(), SimpleNamespace(priority_map={}, labels=[]), assets=(scope["names"], 0), provider="jira"
    )
    assert _assets_listed("D1, D2, D3") in draft.description
    assert "- d4" not in draft.description.lower().split("\n")


def test_acceptance_2_six_members_three_with_no_reading_are_all_listed() -> None:
    names = [f"PC-{i}" for i in range(1, 7)]
    merged = {f"pc-{i}": _entry(f"a{i}", "below_fixed") for i in range(1, 4)}
    scope = versions.ticket_scope_of(_case_page(names, merged))
    assert scope["names"] == names
    assert scope["unread"] == ["PC-4", "PC-5", "PC-6"]


def test_a_member_on_the_fix_is_left_off_and_the_ticket_equals_the_case_page() -> None:
    merged = {"d1": _entry("a1", "below_fixed"), "d2": _entry("a2", "fixed"), "d9": _entry("a9", "below_fixed")}
    page = _case_page(["D1", "D2", "D3"], merged)
    scope = versions.ticket_scope_of(page)
    # The case page's affected members (doubt counts as exposure), never a member joined from the read.
    shown = sorted(
        r["name"]
        for r in page["assets"]
        if r.get("joined_from") != versions.JOINED_FROM_INVENTORY
        and (r["affected"] or r.get("apart_reason") == versions.APART_PRODUCT_NOT_SEEN)
    )
    assert scope["names"] == shown == ["D1", "D3"]


def test_the_disagreement_is_named_for_the_case_note() -> None:
    text = ctem_ticketing.scope_disagreement({"names": ["D1"], "joined": ["d4"], "unread": ["D3"]})
    assert text == "not members, left off the ticket: d4; members with no product reading, listed: D3"
    assert ctem_ticketing.scope_disagreement({"names": ["D1"], "joined": [], "unread": []}) is None
    assert ctem_ticketing.scope_disagreement(None) is None


@pytest.mark.asyncio
async def test_other_case_kinds_list_no_asset() -> None:
    assert await versions.ticket_scope(DB, _case(remediation_kind="upgrade")) is None
    assert await versions.ticket_assets(DB, _case(remediation_kind="configuration")) is None


@pytest.mark.asyncio
async def test_ticket_scope_reads_the_case_members_never_an_organization_read(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[dict[str, Any]]] = []

    async def members(_db: Any, _case: Any) -> list[dict[str, Any]]:
        return _issues("D1", "D2", "D3")

    async def page(_db: Any, _case: Any, issues: Any) -> dict[str, Any]:
        seen.append(list(issues))
        return _case_page(["D1", "D2", "D3"], {"d1": _entry("a1", "below_fixed"), "d4": _entry("a4", "below_fixed")})

    async def org_wide(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the ticket never reads the organization's devices")

    monkeypatch.setattr(versions, "signal_member_issues", members)
    monkeypatch.setattr(versions, "assets_for_case", page)
    monkeypatch.setattr(versions, "patch_versions", org_wide)
    scope = await versions.ticket_scope(DB, _case())
    assert scope is not None and scope["names"] == ["D1", "D2", "D3"] and scope["joined"] == ["d4"]
    assert [i["assets"] for i in seen[0]] == [["D1"], ["D2"], ["D3"]]
    assert await versions.ticket_assets(DB, _case()) == (["D1", "D2", "D3"], 0)


@pytest.mark.asyncio
async def test_a_created_ticket_answers_its_description(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case()
    created: list[Any] = []
    added: list[Any] = []

    class Adapter:
        provider = "jira"

        async def find_all(self, _references: Any, *, since: Any = None) -> list[Any]:
            return []

        async def create(self, draft: Any) -> Any:
            created.append(draft)
            return SimpleNamespace(key="ITS-1", url="", status="open", external_status="To Do", priority="", refused=())

    async def scope(_db: Any, _case: Any) -> dict[str, Any]:
        return {"names": ["D1", "D3"], "more": 0, "joined": ["d4"], "unread": ["D3"]}

    monkeypatch.setattr(versions, "ticket_scope", scope)
    monkeypatch.setattr(ticket_record, "record_ticket", lambda *a, **k: None)

    async def commit() -> None:
        """#6871: the creation is committed before the tracker is called."""

    async def get(*_args: Any, **_options: Any) -> None:
        """#6871: the case is read again once the tracker answered."""

    db: Any = SimpleNamespace(add=added.append, commit=commit, get=get)
    adapter: Any = Adapter()
    outcome = await ctem_ticketing.ensure_ticket(
        db, case, adapter, SimpleNamespace(priority_map={}, labels=[]), integration="jira", now=NOW
    )
    assert outcome.created
    assert _assets_listed("D1, D3") in outcome.description
    assert outcome.description == created[0].description
    notes = [e for e in added if getattr(e, "reason", None) == ctem_ticketing.SCOPE_DISAGREEMENT_REASON]
    assert len(notes) == 1 and "d4" in notes[0].to_value and "D3" in notes[0].to_value
