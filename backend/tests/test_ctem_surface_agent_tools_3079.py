# SPDX-License-Identifier: Apache-2.0

"""#3079: agents re-raise the surface baseline and set the ticket priority map; passes name each
withheld host and what ended each provider read; the ticket keeps its priority."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import database
from app.integrations.providers.jira import ticketing as jira_tk
from app.integrations.providers.shodan.surface import ShodanSurfaceReader
from app.services import organizations
from app.services.builtin_tools.ctem_admin import (
    CTEM_ADMIN_TOOL_NAMES,
    NOT_ADMIN,
    PURGE_RUNNING,
    RERAISE,
    RUN_PASS_TOOL,
    TICKET_PRIORITIES_TOOL,
    build_ctem_admin_tools,
)
from app.services.ctem.cases import case_publish, intake_pause
from app.services.ctem.scheduling import signal_purge as ctem_signal_purge
from app.services.ctem.surface import attack_surface as ctem_attack_surface
from app.services.ctem.surface import attack_surface as surface
from app.services.ctem.ticketing import ticket_behaviors as ctem_ticket_behaviors
from app.services.ctem.ticketing import ticketing as ctem_ticketing

NOW = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)
ORG = uuid.uuid4()


class _Db:
    def __init__(self, user: Any) -> None:
        self.user = user
        self.commits = 0

    async def get(self, model: Any, _key: Any) -> Any:
        if getattr(model, "__name__", "") == "Integration":
            return SimpleNamespace(provider="jira")
        return self.user

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None

    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(db=None, published=[], paused=False)

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    async def _status() -> Any:
        return None

    async def _paused() -> bool:
        return bool(state.paused)

    async def _publish(pending: Any) -> None:
        state.published.append(pending)

    monkeypatch.setattr(database, "async_session", lambda: state.db)
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(ctem_signal_purge, "read_status", _status)
    monkeypatch.setattr(intake_pause, "intake_paused", _paused)
    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    return state


def _handler(user: Any, name: str) -> Any:
    _, executor = build_ctem_admin_tools(user_id=str(user.id))
    return executor.handler(name)


def _admin() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), is_admin=True)


def _member() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), is_admin=False)


# ── The baseline re-raise through run_ctem_pass ─────────────────────────────


def test_the_priority_tool_is_registered_and_the_reraise_is_a_run_pass_name() -> None:
    defs, executor = build_ctem_admin_tools(user_id="")
    assert TICKET_PRIORITIES_TOOL in CTEM_ADMIN_TOOL_NAMES
    assert executor.handler(TICKET_PRIORITIES_TOOL) is not None
    (run_pass,) = [d for d in defs if d.name == RUN_PASS_TOOL]
    assert RERAISE in run_pass.input_schema["properties"]["name"]["enum"]


@pytest.mark.asyncio
async def test_the_reraise_dry_run_answers_the_hosts_and_publishes_nothing(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _admin()
    world.db = _Db(admin)
    seen: dict[str, Any] = {}

    async def _reraise(
        db: Any, organization_id: Any, *, dry_run: bool = True, now: Any = None, offset: int = 0
    ) -> dict[str, Any]:
        seen.update(org=organization_id, dry_run=dry_run)
        return {"dry_run": dry_run, "hosts_found": 2, "hosts": ["a.corp.example", "b.corp.example"]}

    monkeypatch.setattr(ctem_attack_surface, "reraise_baseline", _reraise)
    answer = json.loads(await _handler(admin, RUN_PASS_TOOL)(name=RERAISE, dry_run=True))
    assert seen == {"org": ORG, "dry_run": True}
    assert answer["pass"] == RERAISE and answer["hosts_found"] == 2
    assert world.published == []


@pytest.mark.asyncio
async def test_the_reraise_records_commits_and_publishes_as_the_route(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _admin()
    world.db = _Db(admin)

    async def _reraise(
        db: Any, organization_id: Any, *, dry_run: bool = True, now: Any = None, offset: int = 0
    ) -> dict[str, Any]:
        return {"dry_run": False, "hosts_found": 1, "hosts": ["a.corp.example"], "recorded": 1, "pending": ["ev"]}

    monkeypatch.setattr(ctem_attack_surface, "reraise_baseline", _reraise)
    answer = json.loads(await _handler(admin, RUN_PASS_TOOL)(name=RERAISE))
    assert answer["recorded"] == 1 and "pending" not in answer
    assert world.db.commits == 1
    assert world.published == [["ev"]]


@pytest.mark.asyncio
async def test_the_reraise_is_refused_in_a_purge_and_for_a_member(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("re-raised")

    monkeypatch.setattr(ctem_attack_surface, "reraise_baseline", _never)
    member = _member()
    world.db = _Db(member)
    assert await _handler(member, RUN_PASS_TOOL)(name=RERAISE, dry_run=True) == NOT_ADMIN
    admin = _admin()
    world.db = _Db(admin)
    world.paused = True
    assert await _handler(admin, RUN_PASS_TOOL)(name=RERAISE) == PURGE_RUNNING


# ── The ticket priority map ─────────────────────────────────────────────────


class _Jira(jira_tk.JiraAdapter):
    def __init__(self, allowed: list[str] | None) -> None:
        self.project = "SEC"
        self._allowed = allowed

    async def allowed_priorities(self, record_type: str = "") -> list[str] | None:
        return self._allowed

    async def field_options(self, issue_type: str = "", field_ids: Any = ()) -> dict[str, Any] | None:
        return {}


def _priority_world(monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any], adapter: Any) -> list[Any]:
    """The Default ticket behaviour (#5258) holds *stored*; ``saved`` collects the fields each update writes."""
    saved: list[Any] = []
    row = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=ORG,
        is_default=True,
        slug="",
        name="",
        owner_group_id=None,
        repository_mode="fixed",
        repository="",
        revision=4,
        updated_at=None,
        **stored,
    )

    async def _rows(_db: Any, _org: Any) -> list[Any]:
        return [row]

    async def _get(_db: Any, _org: Any, _id: Any) -> Any:
        return row

    async def _update(_db: Any, _org: Any, _id: Any, fields: Any, **_k: Any) -> Any:
        saved.append(fields)
        row.sync = fields.sync.model_dump(mode="json")
        row.revision += 1
        return row

    async def _adapter(_db: Any, *, target: Any = None, repository: str = "") -> Any:
        return adapter

    monkeypatch.setattr(ctem_ticket_behaviors, "rows", _rows)
    monkeypatch.setattr(ctem_ticket_behaviors, "get", _get)
    monkeypatch.setattr(ctem_ticket_behaviors, "update", _update)

    async def _no_check(_db: Any, _target: Any) -> Any:
        return ctem_ticketing.TargetCheck(ok=None)

    monkeypatch.setattr(ctem_ticketing, "adapter_for", _adapter)
    monkeypatch.setattr(ctem_ticketing, "check_target", _no_check)
    return saved


STORED = {"integration": str(uuid.uuid4()), "project": "SEC", "sync": {"record_type": "Bug"}}


@pytest.mark.asyncio
async def test_the_priority_read_names_the_map_the_defaults_and_the_project_priorities(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _admin()
    world.db = _Db(admin)
    saved = _priority_world(monkeypatch, STORED, _Jira(["Blocker", "Major", "Minor"]))
    answer = json.loads(await _handler(admin, TICKET_PRIORITIES_TOOL)())
    assert answer["allowed"] == ["Blocker", "Major", "Minor"]
    assert answer["defaults"] == jira_tk.DEFAULT_PRIORITY
    assert answer["record_type"] == "Bug" and answer["provider"] == "jira"
    assert saved == []


@pytest.mark.asyncio
async def test_the_priority_map_is_saved_when_the_project_offers_it(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _admin()
    world.db = _Db(admin)
    saved = _priority_world(monkeypatch, STORED, _Jira(["Blocker", "Major", "Minor"]))
    answer = json.loads(await _handler(admin, TICKET_PRIORITIES_TOOL)(priority_map={"P1": "Blocker", "P2": "Major"}))
    assert answer["saved_revision"] == 5
    assert saved[0].sync.priority_map == {"P1": "Blocker", "P2": "Major"}
    assert world.db.commits == 1


@pytest.mark.asyncio
async def test_a_priority_the_project_lacks_or_a_bad_key_is_refused(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _admin()
    world.db = _Db(admin)
    saved = _priority_world(monkeypatch, STORED, _Jira(["Blocker", "Major"]))
    refused = await _handler(admin, TICKET_PRIORITIES_TOOL)(priority_map={"P1": "Highest"})
    assert refused.startswith("Refused:") and "Highest" in refused and "Blocker" in refused
    bad_key = await _handler(admin, TICKET_PRIORITIES_TOOL)(priority_map={"P9": "Blocker"})
    assert bad_key.startswith("Refused: priority_map keys")
    assert saved == []


@pytest.mark.asyncio
async def test_the_priority_tool_is_refused_for_a_member(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    member = _member()
    world.db = _Db(member)
    _priority_world(monkeypatch, STORED, _Jira(["Blocker"]))
    assert await _handler(member, TICKET_PRIORITIES_TOOL)() == NOT_ADMIN


# ── The pass names its withheld and unraised hosts ──────────────────────────


class _Row:
    def __init__(self, host: str, *, signalled: list[str] | None = None) -> None:
        self.host = host
        self.ip = "203.0.113.20"
        self.dns_target = ""
        self.ports = [{"port": 443, "transport": "tcp", "product": ""}]
        self.last_seen_at = NOW
        self.signalled = signalled or []
        self.source_provider = "shodan"


def test_the_unraised_baseline_lists_silent_hosts_and_skips_raised_and_withheld_ones() -> None:
    profile = type("P", (), {"owned_domains": ["corp.example"], "address_ranges": [], "assets_exposure": []})()
    rows: Any = {
        "silent.corp.example": _Row("silent.corp.example"),
        "raised.corp.example": _Row("raised.corp.example"),
        "withheld.corp.example": _Row("withheld.corp.example"),
        "held.corp.example": _Row("held.corp.example", signalled=[surface.REARM_NEW_HOST]),
        "shared.other.example": _Row("shared.other.example"),
    }
    found = surface._unraised_baseline(
        rows,
        profile,
        at=NOW,
        domains=["corp.example"],
        ranges=[],
        found={"raised.corp.example"},
        skip={"withheld.corp.example"},
    )
    assert [f.host for f in found] == ["silent.corp.example"]


# ── What ended each provider read ───────────────────────────────────────────


def _search(monkeypatch: pytest.MonkeyPatch, pages: dict[int, int], total: int) -> None:
    async def _get(self: Any, path: str, action: str, params: Any = None) -> Any:
        if path.startswith("/dns/domain/"):
            return {"more": False, "data": []}
        page = int((params or {}).get("page") or 1)
        size = pages.get(page, 0)
        return {
            "total": total,
            "matches": [{"ip_str": f"198.51.100.{page}", "port": 1000 + i, "hostnames": []} for i in range(size)],
        }

    monkeypatch.setattr(ShodanSurfaceReader, "_get", _get)


@pytest.mark.parametrize(
    ("pages", "total", "stop", "truncated"),
    [
        ({1: 27}, 27, "provider_end", False),
        ({1: 27}, 60, "empty_page", False),
        ({1: 100, 2: 100, 3: 100}, 4029, "bound", True),
    ],
    ids=["provider-end", "empty-page", "bound"],
)
@pytest.mark.asyncio
async def test_each_search_read_names_the_provider_total_and_what_stopped_it(
    monkeypatch: pytest.MonkeyPatch, pages: dict[int, int], total: int, stop: str, truncated: bool
) -> None:
    _search(monkeypatch, pages, total)
    reader = ShodanSurfaceReader("k")
    await reader.observe(["corp.example"], [])
    (search,) = [c.as_dict() for c in reader.coverage if c.kind == "search"]
    (dns,) = [c.as_dict() for c in reader.coverage if c.kind == "dns"]
    assert (search["total"], search["stop"], search["truncated"]) == (total, stop, truncated)
    assert dns["stop"] == "provider_end"


# ── The ticket keeps its priority ───────────────────────────────────────────


def test_a_jira_issue_read_carries_its_priority() -> None:
    adapter = jira_tk.JiraAdapter("https://jira.example", {}, "SEC")
    remote = adapter._remote({"key": "SEC-1", "fields": {"status": {"name": "To Do"}, "priority": {"name": "Highest"}}})
    assert remote.priority == "Highest"
    assert adapter._remote({"key": "SEC-2", "fields": {"status": {"name": "To Do"}}}).priority == ""
