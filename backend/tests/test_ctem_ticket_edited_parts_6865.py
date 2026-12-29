# SPDX-License-Identifier: Apache-2.0
"""#6865: in a description a person edited, the parts still as the sync wrote them follow the case.

- The severity and SLA line, the title under "Why" and the asset list are replaced one by one; every other character
  stays, on a Markdown body, a plain text and a Jira document.
- A part somebody touched, the fix, the version and the steps stay, and the case says the text is out of date.
- A ticket with no record of its parts, or shared by several cases, keeps the whole text.
"""

from __future__ import annotations

import copy
from datetime import timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.github import ticketing as gh_tk
from app.models.ctem_case import CtemCase
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticketing as tk
from tests.test_ctem_ticket_fields_6865 import Jira, ServiceNow
from tests.test_ctem_ticket_ownership_6448 import (  # noqa: F401
    APPROVED,
    BASE,
    NOW,
    STEPS,
    SYNC,
    UNAPPROVED,
    Session,
    _case,
    _no_reads,
    _record,
)
from tests.test_ctem_ticket_untouched_body_6608 import _change


class GitHub(gh_tk.GitHubIssuesAdapter):
    """The adapter on one issue held in memory."""

    def __init__(self) -> None:
        super().__init__("token", "acme/app")
        self.issue: dict[str, Any] = {}
        self.sent: list[dict[str, Any]] = []

    async def _call(self, method: str, path: str, action: str, **kwargs: Any) -> Any:
        body = kwargs.get("json") or {}
        if path == "graphql":
            return {"data": {"repository": {"issue": {"lastEditedAt": "2026-12-20T08:00:00Z"}}}}
        if (method, path) == ("post", "repos/acme/app/issues"):
            self.issue = {"number": 7, "state": "open", **body}
        elif method == "patch":
            self.sent.append(body)
            self.issue |= body
        elif method == "post":
            self.sent.append({"comment": body})
        return [] if path == "repos/acme/app/issues" and method == "get" else self.issue


class World:
    """One of the three trackers behind the same words: its text, an edit of it, and what the sync wrote."""

    def __init__(self, provider: str) -> None:
        self.provider = provider
        self.adapter: Any = {"github": GitHub, "servicenow": ServiceNow, "jira": Jira}[provider]()

    def _field(self) -> tuple[dict[str, Any], str]:
        if self.provider == "servicenow":
            return self.adapter.row, "description"
        return self.adapter.issue, "body" if self.provider == "github" else "description"

    @property
    def raw(self) -> Any:
        holder, name = self._field()
        return copy.deepcopy(holder[name])

    def edit(self, old: str, new: str) -> None:
        """A person changes *old* into *new*, in one place."""
        holder, name = self._field()
        if self.provider != "jira":
            assert holder[name].count(old) >= 1, holder[name]
            holder[name] = holder[name].replace(old, new, 1)
            return
        doc = copy.deepcopy(holder[name])
        assert _in_nodes(doc, old, new), doc
        self.adapter.by("Ana", description=doc)

    async def text(self) -> str:
        return cast(str, (await self.adapter.read_body("acme/app#7" if self.provider == "github" else "ITS-7")).text)

    def writes(self) -> list[Any]:
        name = self._field()[1]
        return [body for body in self.adapter.sent if name in body or "comment" in body or "work_notes" in body]


def _in_nodes(node: dict[str, Any], old: str, new: str) -> bool:
    if old in str(node.get("text") or ""):
        node["text"] = node["text"].replace(old, new, 1)
        return True
    return any(_in_nodes(child, old, new) for child in node.get("content") or [])


async def _pass(case: CtemCase, world: World, minutes: int, *others: CtemCase) -> tk.SyncOutcome:
    db = cast(AsyncSession, Session(case, *others))
    at = NOW + timedelta(minutes=minutes)
    return await tk.sync_case(db, case, world.adapter, SYNC, integration="jira", base_url=BASE, now=at)


async def _open(case: CtemCase, world: World, steps: list[str] | None = None) -> None:
    APPROVED[case.id] = steps or []
    db = cast(AsyncSession, Session(case))
    await tk.ensure_ticket(db, case, world.adapter, SYNC, integration="jira", base_url=BASE, now=NOW, steps=steps or [])
    await _pass(case, world, 1)
    world.adapter.sent.clear()


def _state(case: CtemCase) -> tuple[Any, Any]:
    return _record(case)["state"], _record(case).get("description_outdated")


PROVIDERS = pytest.mark.parametrize("provider", ["github", "servicenow", "jira"])


@pytest.mark.asyncio
@PROVIDERS
async def test_the_case_facts_follow_and_a_corrected_step_stays(provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    case, world = _case(fixed_version="3.0.15"), World(provider)
    await _open(case, world, STEPS)
    world.edit("Take a backup", "Take two backups, and call Ana")
    world.edit("3.0.15", "3.0.16")
    before = world.raw
    _change(case, "both", monkeypatch)
    case.severity, case.sla_due_at = "P3", NOW + timedelta(days=30)
    outcomes = [await _pass(case, world, minutes) for minutes in (2, 3, 4)]
    text = await world.text()
    assert "Take two backups, and call Ana" in text and "3.0.16" in text
    assert "P3" in text and f"{case.sla_due_at:%Y-%m-%d}" in text and case.title in text and "web-3" in text
    assert "P1" not in text and "OpenSSL on web-1" not in text and "- web-1" not in text
    assert len(world.writes()) == 1 and not any(o.error for o in outcomes)
    assert any("only its severity and due date, title, affected assets" in note for note in outcomes[0].notes)
    # The version is an instruction: neither side is taken as right, and the case says so.
    assert _state(case) == ("out_of_date", ownership.OUTDATED_KEPT)
    # Put the four parts back as they were: nothing else moved, down to the last character or node.
    after = world.raw
    if provider == "jira":
        kept = [node for node in before["content"] if node in after["content"]]
        assert len(kept) == len(before["content"]) - 3 == len(after["content"]) - 3
    else:
        assert len(set(before.split("\n")) - set(after.split("\n"))) == 3


@pytest.mark.asyncio
@PROVIDERS
async def test_an_edit_that_leaves_the_facts_alone_ends_in_sync(provider: str) -> None:
    case, world = _case(), World(provider)
    await _open(case, world, STEPS)
    world.edit("Take a backup", "Take two backups")
    for n, severity in enumerate(("P3", "P2")):
        case.severity = severity
        await _pass(case, world, 10 * n + 2)
        await _pass(case, world, 10 * n + 3)
        text = await world.text()
        assert severity in text and "Take two backups" in text and _state(case) == ("in_sync", None)
        assert len(world.writes()) == n + 1


@pytest.mark.asyncio
@PROVIDERS
async def test_a_part_a_person_touched_stays_and_the_others_follow(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case, world = _case(), World(provider)
    await _open(case, world)
    mine = "web-1, Ana's: call her first"
    world.edit("web-1", mine) if provider == "jira" else world.edit("- web-1", f"- {mine}")
    _change(case, "both", monkeypatch)
    case.severity = "P3"
    for minutes in (2, 3):
        await _pass(case, world, minutes)
    text = await world.text()
    # On Jira the first "web-1" is the one of the title: that part stays and the assets follow.
    assert mine in text and "P3" in text and len(world.writes()) == 1
    assert (case.title in text, "web-3" in text) == ((False, True) if provider == "jira" else (True, False))
    assert _state(case) == ("out_of_date", ownership.OUTDATED_KEPT)


@pytest.mark.asyncio
@PROVIDERS
@pytest.mark.parametrize("why", ["no record of its parts", "steps nobody approved"])
async def test_a_text_the_sync_cannot_tell_apart_stays_whole(provider: str, why: str) -> None:
    case, world = _case(), World(provider)
    await _open(case, world, STEPS)
    world.edit("Take a backup", "Take two backups")
    if why == "steps nobody approved":
        _record(case).pop("plan_steps")
        UNAPPROVED[case.id] = STEPS
    else:
        _record(case).pop("parts_written")
    before = world.raw
    case.severity = "P3"
    for minutes in (2, 3):
        await _pass(case, world, minutes)
    assert world.raw == before and world.writes() == []
    assert _state(case) == ("out_of_date", ownership.OUTDATED_KEPT)


@pytest.mark.asyncio
@PROVIDERS
async def test_the_parts_of_an_older_record_are_learnt_once_while_the_text_is_the_syncs(provider: str) -> None:
    case, world = _case(), World(provider)
    await _open(case, world, STEPS)
    learnt = _record(case).pop("parts_written")
    await _pass(case, world, 2)
    assert _record(case)["parts_written"] == learnt and all(learnt.values()) and world.writes() == []
    world.edit("Take a backup", "Take two backups")
    case.severity = "P3"
    await _pass(case, world, 3)
    text = await world.text()
    assert "P3" in text and "Take two backups" in text and _state(case) == ("in_sync", None)


@pytest.mark.asyncio
async def test_windows_line_ends_stay() -> None:
    case, world = _case(), World("github")
    await _open(case, world, STEPS)
    world.adapter.issue["body"] = world.raw.replace("\n", "\r\n").replace("Take a backup", "Take two backups")
    case.severity = "P3"
    await _pass(case, world, 2)
    assert "P3" in world.raw and world.raw.count("\n") == world.raw.count("\r\n")


@pytest.mark.asyncio
async def test_a_servicenow_text_never_grows_past_its_column() -> None:
    case, world = _case(), World("servicenow")
    await _open(case, world, STEPS)
    world.adapter.row["description"] += "\n" + "x" * (4000 - len(world.raw) - 1)
    before = world.raw
    case.title = f"{case.title}, and on every other server of the group"
    await _pass(case, world, 2)
    assert world.raw == before and _state(case) == ("out_of_date", ownership.OUTDATED_KEPT)


def test_a_part_that_cannot_be_told_apart_has_no_digest() -> None:
    summary = "**Severity:** P1 | **Trigger:** New exposure"
    whole = f"{summary}\n\n## Why\n\nPatch it\n\n## Affected assets\n\n- web-1\n\n## Done when\n\nx"
    assert all(ownership.part_digests(whole).values())
    assert ownership.part_digests("") == dict.fromkeys(ownership.FACT_PARTS, "")
    twice = f"{whole}\n\n{whole}"
    assert ownership.part_digests(twice) == dict.fromkeys(ownership.FACT_PARTS, "")
    # One node of a Jira document holding the severity and a person's line is never replaced.
    digests = ownership.part_digests(whole)
    units = [f"{summary}\nCall Ana", "Why", "Patch it", "Affected assets", "- web-1\n", "Done when", "x"]
    new = [summary.replace("P1", "P3"), "Why", "Patch them", "Affected assets", "- web-2\n", "Done when", "x"]
    assert [name for name, _here, _by in ownership.stale_parts(units, new, digests)] == ["assets", "why"]
