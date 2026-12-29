# SPDX-License-Identifier: Apache-2.0

"""#6858 on PostgreSQL: a finding its source fixed, ignored or deleted ends with its case, and comes back with it."""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select

from app.integrations.finding_states import HeldFinding, StateRead
from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding, ExposureIntake
from app.models.integration import Integration
from app.models.user import User
from app.services import exposure_finding_issues as issues
from app.services import exposure_finding_states as states
from app.services import exposure_findings as ef
from app.services.ctem.cases import acceptance_close, case_publish
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.cases import cases as rules
from app.services.ctem.risks import accepted_risk_fixed as risk_fixed
from app.services.ctem.scoping.acceptance_fill import fill_cases
from app.services.exposure_distribution_opencrq import evidence_body
from tests import test_ctem_held_close_6580_postgres as cases
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW, CVE, REPO = cases.NOW, cases.CVE, "acme/portal"
MINE, OTHER = str(uuid.uuid4()), str(uuid.uuid4())


class _World:
    def __init__(self, sessions: Any) -> None:
        self.sessions, self.org = sessions, uuid.uuid4()
        self.case_id = uuid.UUID(int=0)
        self.engine: Any = None

    async def case(self, *issues: str, state: str = "analyzing") -> None:
        async with self.sessions() as session:
            case = await cases._case(session, *(cases._signal(self.org, i, ghsa=CVE) for i in issues), state=state)
            self.case_id = case.id
            await session.commit()

    async def finding(
        self, issue: str, *, asset: str = REPO, integration: str = MINE, provider: str = "aikido"
    ) -> None:
        async with self.sessions() as session:
            row = ef.FindingRow(asset, CVE, "code_flaw", external_id=issue, severity="high", trigger_path="code_flaw")
            done = await ef.record(
                session,
                organization_id=self.org,
                provider=provider,
                source_kind="listener",
                integration_id=integration,
                rows={asset: [row]},
                close_gone=False,
                now=NOW - timedelta(days=40),
            )
            assert not done.errors, done.error
            await session.commit()

    async def check(self, answers: dict[str, str], *, error: str = "", integration: str = MINE) -> dict[str, Any]:
        """One run on *integration*, whose source answers *answers*."""

        async def reader(asked: str, held: Sequence[HeldFinding], *, after: str, limit: int) -> StateRead:
            assert asked == integration and limit == states.MAX_READS
            return StateRead({f.id: answers[f.id] for f in held if f.id in answers}, error=error)

        return await states.check(self.org, "aikido", integration, reader, session_factory=self.sessions)

    async def state(self, asset: str = REPO, integration: str = MINE) -> str:
        return (await self.row(asset, integration)).state

    async def row(self, asset: str = REPO, integration: str = MINE) -> ExposureFinding:
        async with self.sessions() as session:
            found = await session.execute(
                select(ExposureFinding).where(
                    ExposureFinding.asset_key == asset, ExposureFinding.integration_id == integration
                )
            )
            row: ExposureFinding = found.scalar_one()
            return row

    async def read(self) -> tuple[CtemCase, list[bool]]:
        async with self.sessions() as session:
            case = await session.get(CtemCase, self.case_id)
            members = await session.execute(select(CtemCaseIssue.open).where(CtemCaseIssue.case_id == self.case_id))
            return case, sorted(members.scalars())

    async def events(self, kind: str) -> int:
        async with self.sessions() as session:
            found = select(func.count()).select_from(CtemCaseEvent).where(CtemCaseEvent.kind == kind)
            return int(await session.scalar(found) or 0)


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    async def published(_pending: Any) -> None:
        return None

    monkeypatch.setattr(case_publish, "publish_pending", published)
    async with scratch_database("findingstates", tables=ALL_TABLES, extensions=("vector",)) as db:
        world = _World(db.sessions)
        world.engine = db.engine
        async with db.sessions() as session:
            session.add(Integration(id=uuid.UUID(MINE), provider="aikido", name="Aikido", is_company_managed=True))
            await session.commit()
        yield world


@pytest.mark.parametrize(("became", "kind"), [("ignored", rules.CLOSED_AT_SOURCE_KIND), ("fixed", "fixed")])
async def test_an_issue_that_ended_with_no_delivery_ends_its_finding_and_its_case(
    world: _World, became: str, kind: str
) -> None:
    await world.case("1")
    await world.finding("1")
    run = await world.check({"1": became})
    assert (run[became], run["reopened"], run["failed"]) == (1, 0, 0)
    case, members = await world.read()
    assert (await world.state(), case.state, case.resolution_kind, members) == (became, "resolved", kind, [False])
    # Only a fix is a validation the case passed.
    assert len(case.validations or []) == (1 if became == "fixed" else 0)

    row = await world.row()
    shown = ef.to_dict(row)
    assert bool(shown["fixed_at"]) is (became == "fixed") and shown["ended_at"]
    asset = {"kind": "repository", "name": REPO}
    assert (evidence_body(shown, asset) or {})["status"] == "fixed", "a destination withdraws both"

    # Nothing changed at the source: nothing is written again.
    assert (await world.check({"1": became}))[became] == 0
    assert await world.events("issue_closed") == 1


@pytest.mark.parametrize("became", ["ignored", "fixed"])
async def test_an_issue_open_again_reopens_its_finding_and_its_case(world: _World, became: str) -> None:
    await world.case("1")
    await world.finding("1")
    await world.check({"1": became})
    assert (await world.check({"1": "open"}))["reopened"] == 1
    case, members = await world.read()
    row = await world.row()
    assert (row.state, row.fixed_at, row.ended_issues, members) == ("open", None, None, [True])
    assert case.state != "resolved" and case.resolution_kind is None
    assert (await world.check({"1": "open"}))["reopened"] == 0

    await world.check({"1": "fixed"})
    case, _members = await world.read()
    assert (await world.state(), case.state, case.resolution_kind) == ("fixed", "resolved", "fixed"), "fixed for good"


async def test_a_person_s_close_is_not_undone(world: _World) -> None:
    await world.case("1")
    await world.finding("1")
    async with world.sessions() as session:
        case = await session.get(CtemCase, world.case_id)
        case.state, case.resolution_kind = "resolved", "false_positive"
        await session.commit()
    await world.check({"1": "ignored"})
    await world.check({"1": "open"})
    case, _members = await world.read()
    assert (case.state, case.resolution_kind) == ("resolved", "false_positive")


async def test_an_unread_state_changes_nothing_whatever_its_age(world: _World) -> None:
    await world.case("1")
    await world.finding("1")
    run = await world.check({}, error="Error: HTTP 401")
    assert (run["read"], run["unknown"], run["error"]) == (0, 1, "HTTP 401")

    async def broken(*_a: Any, **_kw: Any) -> StateRead:
        raise RuntimeError("down")

    run = await states.check(world.org, "aikido", MINE, broken, session_factory=world.sessions)
    assert run["error"] == "RuntimeError"
    case, members = await world.read()
    assert (await world.state(), case.state, members) == ("open", "analyzing", [True])
    async with world.sessions() as session:
        kept = (await session.execute(select(ExposureIntake.state))).scalar_one()
        assert kept[states.RUN_KEY]["error"] == "RuntimeError" and "last_run" not in kept


async def test_a_state_ends_only_the_findings_of_the_integration_that_was_read(world: _World) -> None:
    await world.case("9")
    await world.finding("1")
    await world.finding("1", integration=OTHER)
    await world.finding("1", asset="host-1", provider="openaev")
    await world.check({"1": "deleted"})
    assert (await world.state(), await world.state(integration=OTHER), await world.state("host-1")) == (
        "deleted",
        "open",
        "open",
    )


async def test_a_finding_several_issues_stand_behind_ends_with_the_last_one(world: _World) -> None:
    await world.case("9")
    await world.finding("1")
    await world.finding("2")
    await world.check({"1": "ignored", "2": "open"})
    row = await world.row()
    assert (row.state, row.external_id, row.other_issues, row.ended_issues) == ("open", "2", None, {"1": "ignored"})
    await world.check({"2": "fixed"})
    row = await world.row()
    assert (row.state, row.ended_issues) == ("ignored", {"1": "ignored", "2": "fixed"}), "one of them was not fixed"

    # Each comes back to the row it left, beside the other.
    await world.check({"1": "open"})
    row = await world.row()
    assert (row.state, row.external_id, row.ended_issues) == ("open", "1", {"2": "fixed"})
    await world.check({"1": "open", "2": "open"})
    row = await world.row()
    assert (row.state, set(row.other_issues or {}) | {row.external_id}, row.ended_issues) == ("open", {"1", "2"}, None)


async def test_an_issue_open_again_finds_its_finding_by_index(world: _World) -> None:
    await world.case("9")
    async with world.engine.begin() as conn:
        await conn.execute(
            sa.text(
                "INSERT INTO exposure_findings (id, organization_id, source_provider, source_kind, integration_id,"
                " asset_key, finding_key, kind, state, identity_keys, asset_quality, external_id, ended_issues,"
                " first_seen_at, last_seen_at, created_at, updated_at)"
                " SELECT gen_random_uuid(), :org, 'aikido', 'listener', :integration, 'repo-' || d,"
                " 'CVE-2026-' || (10000 + f), 'vulnerability', 'open', '[]', 'weak', d || ':a:' || f,"
                " CASE WHEN f = 1 THEN jsonb_build_object(d || ':b:' || f, 'ignored') END,"
                " :now, :now, :now, :now FROM generate_series(1, 1000) AS d, generate_series(1, 40) AS f"
            ),
            {"org": world.org, "integration": MINE, "now": NOW},
        )
    async with world.engine.connect() as conn:
        await (await conn.execution_options(isolation_level="AUTOCOMMIT")).execute(sa.text("ANALYZE exposure_findings"))
    sent: list[tuple[str, Any]] = []

    def seen(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool) -> None:
        if statement.startswith("SELECT") and "ended_issues ?" in statement:
            sent.append((statement, parameters))

    sa.event.listen(world.engine.sync_engine, "before_cursor_execute", seen)
    async with world.sessions() as session:
        count = await issues.reopen_issues(
            session, organization_id=world.org, provider="aikido", issue_id="5:b:1", integration_id=MINE, now=NOW
        )
        assert count == 1
        [(statement, parameters)] = sent
        conn = await session.connection()
        plan = "\n".join(r[0] for r in (await conn.exec_driver_sql(f"EXPLAIN {statement}", parameters)).all())
    assert "Seq Scan" not in plan and "ix_exposure_findings_ended_issues" in plan, plan


async def test_a_case_with_an_ignored_finding_is_never_resolved_as_fixed(world: _World) -> None:
    await world.case("1", "2")
    await world.finding("1")
    await world.finding("2", asset="acme/other")
    await world.check({"1": "ignored", "2": "open"})
    assert (await world.read())[0].state == "analyzing"
    await world.check({"2": "fixed"})
    case, members = await world.read()
    assert (case.state, case.resolution_kind, members) == (
        "resolved",
        rules.CLOSED_AT_SOURCE_KIND,
        [False, False],
    )


async def test_an_ignored_finding_does_not_end_an_accepted_risk(world: _World) -> None:
    await world.case("1")
    await world.finding("1")
    async with world.sessions() as session:
        owner = User(email="owner@example.com", full_name="Owner")
        session.add(owner)
        await session.flush()
        case = await session.get(CtemCase, world.case_id)
        case.remediation_kind, case.keys = "patch", [f"patch:vulnerability/{CVE.lower()}"]
        case.state, case.state_since = "accepted_risk", NOW - timedelta(days=2)
        case.accepted_until, case.accepted_reason = NOW + timedelta(days=90), "compensating control"
        case.owner_user_id = owner.id
        await fill_cases(session, now=NOW)
        await session.commit()
    await world.check({"1": "ignored"})
    async with world.sessions() as session:
        assert await acceptance_close.close_fixed_acceptances(session, now=NOW + timedelta(days=1)) == 0
        signals = list((await session.execute(select(CtemSignal))).scalars())
        assert set((await risk_fixed.source_states(session, signals)).values()) == {"ended"}
        entry = (await session.execute(select(CtemAcceptedRisk))).scalar_one()
        assert entry.ended_at is None
    assert (await world.read())[0].state == "accepted_risk"


async def test_every_declared_reader_is_asked_for_its_own_integrations(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.case("9")
    await world.finding("1")
    await world.finding("2", integration="oauth_default")
    await world.finding("3", integration=OTHER)
    asked: list[tuple[str, list[str]]] = []

    async def reader(integration_id: str, held: Sequence[HeldFinding], **_kw: Any) -> StateRead:
        asked.append((integration_id, [f.id for f in held]))
        return StateRead()

    monkeypatch.setattr(states, "_reader", lambda _declared: reader)
    assert await states.check_all(world.org, session_factory=world.sessions) == 1
    assert asked == [(MINE, ["1"])], "the provider-level route and a deleted integration have no credential"


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        (("ignored",), ("no_data", "aikido ignored the finding, no fix is proven")),
        (("deleted",), ("no_data", "aikido deleted the finding, no fix is proven")),
        (("ignored", "open"), ("exposed", "aikido reports it open")),
        (("ignored", "fixed"), ("no_data", "aikido ignored the finding, no fix is proven")),
    ],
)
async def test_the_asset_table_reads_neither_exposed_nor_fixed(
    world: _World, sources: tuple[str, ...], expected: tuple[str, str]
) -> None:
    await world.case("1")
    findings = [
        {"id": str(n), "source_provider": "aikido", "asset_key": REPO, "state": state, "finding_key": CVE}
        for n, state in enumerate(sources)
    ]
    row = table.fold(affected=None, findings=findings)["rows"][0]
    assert (row["state"], row["state_reason"]) == expected


async def test_the_migration_lets_a_finding_end_unfixed_and_goes_back(world: _World) -> None:
    path = Path(__file__).parents[1] / "alembic/versions/e6858ended01_add_exposure_finding_ended_states.py"
    spec = importlib.util.spec_from_file_location("e6858ended01", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def run(conn: sa.Connection, step: str) -> None:
        context = MigrationContext.configure(conn)
        with Operations.context(context), context.begin_transaction():
            getattr(module, step)()

    await world.case("9")
    await world.finding("1")
    await world.check({"1": "ignored"})
    kept = sa.text("SELECT state FROM exposure_findings")
    for step, expected in (("downgrade", "fixed"), ("upgrade", "fixed"), ("upgrade", "fixed")):
        # A connection of its own per step: the migration context owns the transaction, as env.py runs it.
        async with world.engine.connect() as conn:
            await conn.run_sync(run, step)
        async with world.engine.connect() as conn:
            assert (await conn.execute(kept)).scalar_one() == expected, step
            indexes = await conn.run_sync(lambda c: {i["name"] for i in sa.inspect(c).get_indexes("exposure_findings")})
            assert ("ix_exposure_findings_ended_issues" in indexes) is (step == "upgrade"), step
    await world.check({"1": "open"})
    await world.check({"1": "deleted"})
    assert await world.state() == "deleted"
