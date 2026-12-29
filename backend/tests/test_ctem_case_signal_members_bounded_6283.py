"""The case signal members are read with bounded, primary-key statements (#6283).

On ctem.one (about 270,000 ``ctem_signals`` rows) the case list view build read every column of
every case-attached signal in ONE statement joined on ``external_id = CAST(ctem_signals.id AS
VARCHAR)``: the cast kept the planner from probing the primary key, the statement hit the
statement timeout and the list served a stale view (``rebuild_failing``). Now:

- the member ids are read from ``ctem_case_issues`` first, then the signals by primary key,
  ``id = ANY(:uuid[])``, in batches of ``SIGNAL_MEMBER_BATCH``;
- no statement casts ``ctem_signals.id``, none selects ``ctem_signals`` without an id batch bound;
- only the columns the member builder reads are selected.

The first tests use a recording fake session (no DB); the last runs on PostgreSQL.
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import Table
from sqlalchemy.dialects import postgresql

from app.services.ctem.cases import cases_source as source

ORG = uuid.uuid4()
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
#: The PostgreSQL dialect the statements are compiled with (untyped in SQLAlchemy's stubs).
_POSTGRES: Any = postgresql.dialect


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalars(self) -> list[Any]:
        return list(self._rows)


def _row(signal_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(
        id=signal_id,
        trigger_path="new_exposure",
        subject_kind="asset",
        subject_ref=f"host-{signal_id.hex[:6]}",
        subject_label=f"Exposure on host-{signal_id.hex[:6]}",
        first_seen_at=NOW,
        evidence={},
        decision={},
    )


class _RecordingSession:
    """Answers the member read from *members* and each signal batch from its bound ids."""

    def __init__(self, members: list[str]) -> None:
        self.members = members
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def get(self, _model: Any, _id: Any) -> Any:
        return SimpleNamespace(role="admin", is_admin=True)

    async def execute(self, statement: Any) -> _Result:
        compiled = statement.compile(dialect=_POSTGRES())
        sql = str(compiled)
        params = dict(compiled.params)
        self.statements.append((sql, params))
        if "FROM ctem_signals" in sql:
            return _Result([_row(i) for i in params["signal_ids"]])
        if "FROM ctem_case_issues" in sql and "ctem_case_events" not in sql:
            wanted = params.get("member_ids")
            return _Result([m for m in self.members if wanted is None or m in wanted])
        return _Result([])


async def _read(members: list[str], ids: list[str] | None = None) -> tuple[list[Any], _RecordingSession]:
    session = _RecordingSession(members)
    found = await source._signal_members(session, organization_id=ORG, user_id=str(uuid.uuid4()), ids=ids)  # type: ignore[arg-type]
    return found, session


def _signal_statements(session: _RecordingSession) -> list[tuple[str, dict[str, Any]]]:
    return [(sql, params) for sql, params in session.statements if "ctem_signals" in sql]


async def test_the_signals_are_read_by_primary_key_in_bounded_batches() -> None:
    n = source.SIGNAL_MEMBER_BATCH * 2 + 7
    members = [str(uuid.uuid4()) for _ in range(n)]
    found, session = await _read(members)
    assert {i.external_id for i in found} == set(members)
    reads = _signal_statements(session)
    assert len(reads) == math.ceil(n / source.SIGNAL_MEMBER_BATCH)
    for sql, params in reads:
        assert "ctem_signals.id = ANY (" in sql
        assert len(params["signal_ids"]) <= source.SIGNAL_MEMBER_BATCH
        assert "JOIN" not in sql


async def test_no_statement_casts_the_signal_id_or_reads_the_whole_row() -> None:
    _, session = await _read([str(uuid.uuid4()) for _ in range(5)])
    for sql, _params in session.statements:
        assert "CAST(ctem_signals.id" not in sql
    for sql, _params in _signal_statements(session):
        for unread in ("dedupe_key", "observed_at", "recorded_by_run_id", "updated_at", "seen_count"):
            assert f"ctem_signals.{unread}" not in sql


async def test_a_member_id_that_is_not_a_uuid_is_skipped() -> None:
    good = str(uuid.uuid4())
    found, session = await _read([good, "not-a-uuid", ""])
    assert [i.external_id for i in found] == [good]
    assert all(len(p["signal_ids"]) == 1 for _sql, p in _signal_statements(session))


async def test_one_case_read_binds_its_ids_as_one_array() -> None:
    wanted = [str(uuid.uuid4()) for _ in range(3)]
    found, session = await _read([*wanted, str(uuid.uuid4())], ids=wanted)
    assert {i.external_id for i in found} == set(wanted)
    member_read = next(p for sql, p in session.statements if "FROM ctem_case_issues" in sql)
    assert sorted(member_read["member_ids"]) == sorted(wanted)


async def test_no_id_reads_nothing() -> None:
    found, session = await _read([str(uuid.uuid4())], ids=[])
    assert found == [] and _signal_statements(session) == []


async def test_without_a_right_only_the_viewers_own_signals_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.core import access as ctem_access

    async def group_right(_db: Any, _user_id: object) -> str | None:
        return None

    monkeypatch.setattr(ctem_access, "group_right", group_right)
    session = _RecordingSession([str(uuid.uuid4())])

    async def get(_model: Any, _id: Any) -> Any:
        return SimpleNamespace(role="user", is_admin=False)

    session.get = get  # type: ignore[method-assign]
    await source._signal_members(session, organization_id=ORG, user_id=str(uuid.uuid4()))  # type: ignore[arg-type]
    assert all("ctem_signals.recorded_by =" in sql for sql, _p in _signal_statements(session))


def test_the_member_read_has_an_index_on_source_and_external_id() -> None:
    from app.models.ctem_case import CtemCaseIssue

    table = cast(Table, CtemCaseIssue.__table__)
    index = next(i for i in table.indexes if i.name == "ix_ctem_case_issues_source_external")
    assert [c.name for c in index.columns] == ["source", "external_id"]


@pytest.mark.integration
async def test_the_view_read_returns_exactly_the_case_members_under_a_low_statement_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N signals, M of them on cases (one of another organization, one non-UUID member id), small batches."""
    from sqlalchemy import String, select, text
    from sqlalchemy import cast as sql_cast

    import app.models  # noqa: F401 - registers every mapper on Base.metadata
    from app.models.ctem_case import CtemCase, CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.models.organization import Organization
    from app.models.user import User
    from tests.scratch_database import ALL_TABLES, scratch_database

    monkeypatch.setattr(source, "SIGNAL_MEMBER_BATCH", 7)
    async with (
        scratch_database("ctemsigmembers", tables=ALL_TABLES, extensions=("vector",)) as scratch,
        scratch.sessions() as session,
    ):
        org, other = (
            Organization(id=uuid.uuid4(), name="Org", role="primary"),
            Organization(id=uuid.uuid4(), name="B", relationship="partner"),
        )
        admin = User(
            id=uuid.uuid4(),
            email=f"ctem-{uuid.uuid4().hex[:8]}@test.local",
            full_name="Admin",
            hashed_password="x",
            role="admin",
        )
        session.add_all([org, other, admin])
        await session.flush()
        case = CtemCase(organization_id=org.id, vertical="cyber", title="Exposures", remediation_kind="mitigate")
        foreign_case = CtemCase(organization_id=other.id, vertical="cyber", title="B", remediation_kind="mitigate")
        session.add_all([case, foreign_case])
        await session.flush()

        def signal(org_id: uuid.UUID, i: int) -> CtemSignal:
            return CtemSignal(
                organization_id=org_id,
                trigger_path="new_exposure",
                lens="outside",
                source_provider="manual",
                subject_kind="asset",
                subject_ref=f"host-{i}",
                subject_label=f"Exposure {i}",
                evidence={"link": f"https://x/{i}"},
                decision={},
                dedupe_key=f"k-{org_id.hex[:6]}-{i}",
                recorded_via="api",
                recorded_by="system",
            )

        signals = [signal(org.id, i) for i in range(60)]
        foreign = signal(other.id, 999)
        session.add_all([*signals, foreign])
        await session.flush()
        attached = signals[::3]  # 20 members, three batches of 7
        session.add_all(
            [CtemCaseIssue(case_id=case.id, source="signal", external_id=str(s.id), open=True) for s in attached]
        )
        session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id="legacy-not-a-uuid", open=True))
        session.add(CtemCaseIssue(case_id=foreign_case.id, source="signal", external_id=str(foreign.id), open=True))
        await session.commit()

        # Today's answer, by the former statement, is the reference.
        former = (
            (
                await session.execute(
                    select(CtemSignal.id)
                    .join(
                        CtemCaseIssue,
                        (CtemCaseIssue.source == "signal")
                        & (CtemCaseIssue.external_id == sql_cast(CtemSignal.id, String)),
                    )
                    .where(CtemSignal.organization_id == org.id)
                )
            )
            .scalars()
            .all()
        )
        await session.execute(text("SET statement_timeout = '2s'"))
        found = await source._signal_members(session, organization_id=org.id, user_id=str(admin.id))
        assert {i.external_id for i in found} == {str(s) for s in former} == {str(s.id) for s in attached}
        by_id = {i.external_id: i for i in found}
        for s in attached:
            member = by_id[str(s.id)]
            assert member.name == s.subject_label and member.first_seen_at == s.first_seen_at
            assert member.assets == (s.subject_ref,)
        one = await source._signal_members(
            session, organization_id=org.id, user_id=str(admin.id), ids=[str(attached[0].id), str(foreign.id)]
        )
        assert [i.external_id for i in one] == [str(attached[0].id)]
