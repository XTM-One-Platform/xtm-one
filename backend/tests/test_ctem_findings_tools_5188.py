"""#5188: the exposure findings reads of the agents, with the gate of ``GET /exposure-findings``.

``list_exposure_findings`` and ``get_exposure_finding`` read for the person the
turn acts for: an administrator in XTM One mode; anyone else is refused and the
store is never read. A finding of another organization is not answered.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import database
from app.core.config import settings
from app.services import exposure_findings, organizations
from app.services.builtin_tools.ctem import _names, build_ctem_tools
from app.services.builtin_tools.ctem_findings import (
    COPILOT,
    CTEM_FINDING_TOOL_NAMES,
    GET_FINDING_TOOL,
    LIST_FINDINGS_TOOL,
    NOT_ADMIN,
    build_ctem_finding_tools,
)

ORG = uuid.uuid4()


class _Db:
    def __init__(self, user: Any, finding: Any = None) -> None:
        self.user, self.finding = user, finding

    async def get(self, model: Any, _key: Any) -> Any:
        return self.finding if model.__name__ == "ExposureFinding" else self.user

    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(db=None, listed=[])

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    async def _list(
        _db: Any, organization_id: Any, flt: Any, *, limit: int, cursor: Any, **_count: Any
    ) -> dict[str, Any]:
        state.listed.append((organization_id, flt, limit, cursor))
        return {"findings": [{"id": "f1"}], "next_cursor": None, "total": 1}

    monkeypatch.setattr(database, "async_session", lambda: state.db)
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(exposure_findings, "list_findings", _list)
    monkeypatch.setattr(exposure_findings, "to_dict", lambda row: {"id": str(row.id), "kind": row.kind})
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    return state


def _handler(name: str) -> Any:
    _defs, executor = build_ctem_finding_tools(user_id=str(uuid.uuid4()))
    return executor.handler(name)


async def test_an_administrator_lists_open_findings_with_the_filter(world: SimpleNamespace) -> None:
    world.db = _Db(SimpleNamespace(is_admin=True))
    out = json.loads(await _handler(LIST_FINDINGS_TOOL)(severity="critical,high", kev=True, asset="web-01", limit=900))
    assert out["total"] == 1
    organization_id, flt, limit, _cursor = world.listed[0]
    assert organization_id == ORG
    assert flt.states == ("open",)
    assert flt.severities == ("critical", "high")
    assert flt.kev is True and flt.asset == "web-01" and flt.query == ""
    assert limit == 200, "the page is bounded for an agent"


async def test_a_person_who_is_not_an_administrator_is_refused_and_nothing_is_read(world: SimpleNamespace) -> None:
    world.db = _Db(SimpleNamespace(is_admin=False))
    assert await _handler(LIST_FINDINGS_TOOL)() == NOT_ADMIN
    assert await _handler(GET_FINDING_TOOL)(finding_id=str(uuid.uuid4())) == NOT_ADMIN
    assert world.listed == []


async def test_copilot_mode_has_no_findings(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "platform_mode", "copilot")
    world.db = _Db(SimpleNamespace(is_admin=True))
    assert await _handler(LIST_FINDINGS_TOOL)() == COPILOT


async def test_a_finding_of_another_organization_is_not_answered(world: SimpleNamespace) -> None:
    fid = uuid.uuid4()
    world.db = _Db(SimpleNamespace(is_admin=True), SimpleNamespace(id=fid, organization_id=uuid.uuid4(), kind="cve"))
    assert await _handler(GET_FINDING_TOOL)(finding_id=str(fid)) == "No exposure finding with that id."
    world.db = _Db(SimpleNamespace(is_admin=True), SimpleNamespace(id=fid, organization_id=ORG, kind="cve"))
    assert json.loads(await _handler(GET_FINDING_TOOL)(finding_id=str(fid))) == {"id": str(fid), "kind": "cve"}


async def test_a_bad_cursor_or_date_is_named(world: SimpleNamespace) -> None:
    world.db = _Db(SimpleNamespace(is_admin=True))
    assert "cursor" in await _handler(LIST_FINDINGS_TOOL)(cursor="nope")
    assert "since" in await _handler(LIST_FINDINGS_TOOL)(since="yesterday")


def test_the_inventory_tile_serves_the_findings_reads() -> None:
    # #5222: the findings reads moved from ctem to the "Inventory and findings" tile.
    from app.services.builtin_tools.inventory_tile import build_inventory_tile_tools

    assert not set(CTEM_FINDING_TOOL_NAMES) & set(_names())
    defs, executor = build_inventory_tile_tools(user_id=str(uuid.uuid4()), caller_is_admin=False)
    assert set(CTEM_FINDING_TOOL_NAMES) <= {d.name for d in defs}
    assert all(executor.handler(name) is not None for name in CTEM_FINDING_TOOL_NAMES)
    ctem_defs, _ = build_ctem_tools(user_id=str(uuid.uuid4()), agent_id="")
    assert not set(CTEM_FINDING_TOOL_NAMES) & {d.name for d in ctem_defs}


async def test_asset_and_query_reach_the_filter_apart(world: SimpleNamespace) -> None:
    """#6017: ``query`` is no longer dropped when ``asset`` is set."""
    world.db = _Db(SimpleNamespace(is_admin=True))
    await _handler(LIST_FINDINGS_TOOL)(asset=" host-a ", query="CVE-2026-0001")
    _org, flt, _limit, _cursor = world.listed[0]
    assert (flt.asset, flt.query) == ("host-a", "CVE-2026-0001")


def _matching(flt: Any) -> set[str]:
    """The titles of the seeded rows *flt*'s clauses select (one SQL dialect is enough for the AND)."""
    from sqlalchemy import JSON, MetaData, create_engine, select
    from sqlalchemy.orm import Session

    from app.models.exposure_finding import ExposureFinding as F

    engine = create_engine("sqlite://")
    copy = MetaData()  # whole: the foreign keys name their tables
    for mapped in F.metadata.tables.values():
        mapped.to_metadata(copy)
    table = copy.tables[F.__tablename__]
    table.c.other_issues.type = table.c.ended_issues.type = JSON()  # SQLite has no JSONB (#6859, #6858)
    table.create(engine)
    rows = [
        ("a1", "host-a", "CVE-X", []),
        ("a2", "host-a", "CVE-Y", []),
        ("b1", "host-b", "CVE-X", []),
        # #6017 (reopened): a weak-quality Defender row keys its asset by a hash; the host is in identity_keys only.
        ("c1", "9f86d081884c7d659a2feaa0c55ad015", "CVE-X", ["lapt-fili-0021", "10.0.0.21"]),
        ("c2", "9f86d081884c7d659a2feaa0c55ad015", "CVE-Z", ["lapt-fili-0021"]),
    ]
    with Session(engine) as db:
        for title, asset, cve, identity in rows:
            db.add(
                F(
                    organization_id=ORG,
                    source_provider="defender",
                    asset_key=asset,
                    finding_key=cve,
                    kind="vulnerability",
                    title=title,
                    identity_keys=identity,
                )
            )
        db.commit()
        found = db.execute(select(F.title).where(*exposure_findings.filter_clauses(ORG, flt))).scalars()
        return {title for title in found if title}


def test_asset_and_query_combine_with_and() -> None:
    """#6017 acceptance: asset A and CVE-X is one row; asset alone and query alone are unchanged."""
    flt = exposure_findings.FindingFilter
    assert _matching(flt(asset="host-a", query="CVE-X")) == {"a1"}
    assert _matching(flt(asset="HOST-A")) == {"a1", "a2"}
    assert _matching(flt(query="cve-x")) == {"a1", "b1", "c1"}


def test_asset_matches_a_hashed_asset_key_by_its_identity_keys() -> None:
    """#6017 reopened: the host name in identity_keys finds the rows of a hashed asset key, ANDed with query."""
    flt = exposure_findings.FindingFilter
    assert _matching(flt(asset="LAPT-FILI-0021")) == {"c1", "c2"}
    assert _matching(flt(asset="lapt-fili-0021", query="CVE-X")) == {"c1"}
    assert _matching(flt(asset="lapt-fili-0021", query="CVE-Y")) == set()


def test_asset_falls_back_to_the_title() -> None:
    """#6017 reopened: a title naming the host matches when neither key does."""
    assert _matching(exposure_findings.FindingFilter(asset="b1")) == {"b1"}
