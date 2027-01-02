# SPDX-License-Identifier: Apache-2.0

"""#7583 on PostgreSQL: a closed package case holds the advisories it covered, where it covered them.

The world of #6685: real cases, members and inventory; the case opens through ``open_from_signal``. Each finding is
about one advisory of one package, on one entry (a scanned branch) of a repository.
"""

from __future__ import annotations

import importlib.util
import json
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text

from app.core.database import Base
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import settled_recheck as recheck
from app.services.ctem.scoping import case_relevance, decision_devices
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals.case_link import COVERED_KIND
from tests import test_ctem_settled_devices_6685_postgres as base
from tests.scratch_database import scratch_database

pytestmark = pytest.mark.integration

NOW = base.NOW
#: The world fixture of #6685, under its own name.
world = base.world

PACKAGE, KEY = "xmllib", "patch:code/xmllib"
A, B, C = "AIKIDO-2026-100001", "AIKIDO-2026-100002", "GHSA-aaaa-bbbb-cccc"
APP, SITE = "Org/app", "Org/site"
MAIN, SUPPORT = "1000001", "1000002"
CLOSES = ("not settled", "settled", "decided")


def finding(
    world: Any,
    advisory: str | None = A,
    *,
    repository: str = APP,
    entry: str = MAIN,
    branch: str = "",
    package: str = PACKAGE,
    **over: Any,
) -> CtemSignal:
    """A confirmed dependency finding, as the listener records one."""
    evidence = {
        "event": "issue.open.created",
        "cve_id": advisory,
        "cvss": None,
        "epss": None,
        "affected_package": package,
        "severity_score": 98 if advisory == B else 75,
        "code_repo_name": repository,
        "assets": [repository, entry],
        "source_entry": f"code_repo_id:{entry}",
        **({"source_branch": branch} if branch else {}),
        **over.pop("evidence", {}),
    }
    values = {
        "trigger_path": "code_flaw",
        "source_provider": "aikido",
        "source_external_id": uuid.uuid4().hex,
        "subject_kind": "code",
        "subject_ref": package,
        "subject_label": f"{advisory or 'rule'} {package} in {repository}",
        "evidence": evidence,
        **over,
    }
    signal: CtemSignal = world.signal(**values)
    signal.evidence = {k: v for k, v in signal.evidence.items() if v is not None}
    return signal


async def closed(
    world: Any,
    how: str,
    *members: CtemSignal,
    days: int = 2,
    record: dict[str, Any] | None = None,
    branches: dict[int, str] | None = None,
    mapped: str = "",
    kind: str = "",
) -> uuid.UUID:
    """A package case closed *how* on *members*; *branches* are those its score counted, by member."""
    at = NOW - timedelta(days=days)
    async with world.sessions() as session:
        case = CtemCase(
            organization_id=world.org,
            vertical="cyber",
            title=f"Patch {PACKAGE}",
            remediation_kind="patch",
            keys=[KEY],
            state="resolved",
            state_since=at,
            resolution_kind=kind or ("closed_by_decision" if how == "decided" else "not_relevant"),
        )
        session.add(case)
        await session.flush()
        for member in members:
            member.case_id, member.state = case.id, "case_opened"
            session.add(member)
        await session.flush()
        if how != "decided":
            said = {"score": 45, "bar": 50, "relevant": False, "below_bar_settled": how == "settled", **(record or {})}
            if branches:
                said["signals"] = [{"id": str(members[i].id), "branch": name} for i, name in branches.items()]
            session.add(
                CtemCaseEvent(
                    case_id=case.id,
                    actor="agent",
                    kind=case_relevance.RELEVANCE_KIND,
                    at=at,
                    evidence=json.dumps(said),
                )
            )
        if mapped:
            session.add(
                CtemCaseEvent(
                    case_id=case.id,
                    actor="agent",
                    kind=case_relevance.CVE_RECORD_KIND,
                    at=at,
                    evidence=json.dumps({"cve_ids": [mapped], "kev_cve_ids": [], "mapped": [{"cve": mapped}]}),
                )
            )
        await session.commit()
        return case.id


async def signal_events(world: Any, case: uuid.UUID) -> int:
    count: int = await world.count(CtemCaseEvent, CtemCaseEvent.case_id == case, CtemCaseEvent.kind == "signal")
    return count


async def notes(world: Any, case: uuid.UUID) -> list[str]:
    async with world.sessions() as session:
        query = select(CtemCaseEvent.reason).where(CtemCaseEvent.case_id == case, CtemCaseEvent.kind == "note")
        return [str(reason) for reason in (await session.execute(query)).scalars()]


# ── the table of the issue ──────────────────────────────────────────────


@pytest.mark.parametrize("how", CLOSES)
@pytest.mark.parametrize(
    ("new", "opens"),
    [
        ({}, {"not settled": False, "settled": False, "decided": False}),
        ({"advisory": B}, {"not settled": True, "settled": True, "decided": True}),
        ({"entry": SUPPORT, "branch": "support/1.x"}, {"not settled": False, "settled": False, "decided": False}),
        ({"repository": SITE, "entry": "2000001"}, {"not settled": True, "settled": False, "decided": True}),
    ],
    ids=["the same finding", "another advisory", "another branch, covered", "another repository"],
)
async def test_the_reproduction_table(world: Any, how: str, new: dict[str, Any], opens: dict[str, bool]) -> None:
    case = await closed(world, how, finding(world), record={"branches": ["main", "support/1.x"]})
    signal = finding(world, **new)
    opened = await world.open(signal)
    assert (opened is not None) is opens[how]
    assert await signal_events(world, case) == (0 if opens[how] else 1)
    async with world.sessions() as session:
        kept = await session.get(CtemCase, case)
        assert kept is not None and kept.state == "resolved"


# ── the flaw ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("how", CLOSES)
async def test_the_new_case_says_which_close_did_not_cover_its_advisory(world: Any, how: str) -> None:
    case = await closed(world, how, finding(world))
    opened = await world.open(finding(world, B))
    assert opened is not None
    [said] = await notes(world, opened.id)
    assert B in said and str(case) in said


@pytest.mark.parametrize("how", CLOSES)
async def test_an_advisory_named_by_its_source_and_by_the_cve_the_case_mapped_is_one_flaw(world: Any, how: str) -> None:
    await closed(world, how, finding(world), mapped="CVE-2026-7001")
    assert await world.open(finding(world, "CVE-2026-7001")) is None
    assert await world.open(finding(world, "CVE-2026-7002")) is not None


@pytest.mark.parametrize("how", CLOSES)
async def test_a_finding_that_names_no_advisory_is_held_as_before(world: Any, how: str) -> None:
    await closed(world, how, finding(world, None))
    signal = finding(world, None)
    assert await world.open(signal) is None and signal.state == "watchlist"


async def test_an_earlier_close_still_answers_for_its_own_advisory(world: Any) -> None:
    """One close per advisory: the newest close of the package says nothing of the others."""
    first = await closed(world, "settled", finding(world), days=9)
    second = await closed(world, "decided", finding(world, B), days=3)
    assert await world.open(finding(world)) is None
    assert await world.open(finding(world, B)) is None
    assert (await signal_events(world, first), await signal_events(world, second)) == (1, 1)
    assert await world.open(finding(world, C)) is not None


async def test_a_package_fixed_since_opens_again(world: Any) -> None:
    await closed(world, "settled", finding(world), days=9)
    await closed(world, "decided", finding(world, B), days=3, kind="fixed")
    assert await world.open(finding(world)) is not None


@pytest.mark.parametrize("split", [False, True], ids=["one case", "two cases"])
async def test_a_finding_naming_two_flaws_needs_one_close_of_both(world: Any, split: bool) -> None:
    cves = ["CVE-2026-7001", "CVE-2026-7002"]
    if split:
        for cve in cves:
            await closed(world, "settled", finding(world, cve))
    else:
        await closed(world, "settled", *(finding(world, cve) for cve in cves))
    both = finding(world, None, evidence={"cves": cves})
    assert (await world.open(both) is not None) is split


# ── the repository and the branch ───────────────────────────────────────


async def test_a_branch_the_score_covered_is_held_by_name(world: Any) -> None:
    member = finding(world)
    await closed(world, "not settled", member, branches={0: "main"}, record={"branches": ["Support/1.x"]})
    signal = finding(world, entry=SUPPORT, branch="support/1.x")
    assert await world.open(signal) is None
    assert base._code(signal) == "not_relevant_same_devices"
    assert "branch support/1.x" in base._decision(signal)["reason"]


@pytest.mark.parametrize(("branch", "said"), [("support/2.x", "support/2.x"), ("", "could not be read")])
async def test_a_branch_not_covered_or_not_read_opens_and_says_why(world: Any, branch: str, said: str) -> None:
    await closed(world, "not settled", finding(world), branches={0: "main"}, record={"branches": ["support/1.x"]})
    opened = await world.open(finding(world, entry=SUPPORT, branch=branch))
    assert opened is not None
    [note] = await notes(world, opened.id)
    assert said in note


async def test_a_covered_branch_stays_held_when_a_new_sighting_could_not_read_it(world: Any) -> None:
    await closed(world, "not settled", finding(world), record={"branches": ["support/1.x"]})
    signal = finding(world, entry=SUPPORT, branch="support/1.x")
    signal.evidence = ctem_signals.merge_evidence(signal.evidence, finding(world, entry=SUPPORT).evidence)
    assert await world.open(signal) is None


async def test_the_branch_of_another_repository_covers_nothing(world: Any) -> None:
    """With several repositories on the case, only the branch counted on a signal is known to be of its repository."""
    members = [finding(world), finding(world, repository=SITE, entry="2000001")]
    await closed(world, "not settled", *members, branches={0: "main", 1: "release"}, record={"branches": ["next"]})
    for branch in ("release", "next"):
        assert await world.open(finding(world, entry=SUPPORT, branch=branch)) is not None
        async with world.sessions() as session:
            for case in (await session.execute(select(CtemCase).where(CtemCase.state == "new"))).scalars():
                case.state, case.resolution_kind = "resolved", "merged"
                case.state_since = NOW - timedelta(days=30)
            await session.commit()
    assert await world.open(finding(world, entry="2000009", repository=SITE, branch="release")) is None


async def test_the_close_that_covered_the_branch_holds_it(world: Any) -> None:
    older = await closed(world, "not settled", finding(world), days=9, record={"branches": ["support/1.x"]})
    newer = await closed(world, "not settled", finding(world), days=2, record={"branches": ["main"]})
    signal = finding(world, entry=SUPPORT, branch="support/1.x")
    assert await world.open(signal) is None
    assert (await signal_events(world, older), await signal_events(world, newer)) == (1, 0)
    assert str(older) in base._decision(signal)["reason"] and str(newer) not in base._decision(signal)["reason"]


@pytest.mark.parametrize(("branch", "opens"), [("support/1.x", False), ("support/2.x", True)])
async def test_a_known_exploited_flaw_on_a_settled_score_opens_on_a_branch_not_covered(
    world: Any, branch: str, opens: bool
) -> None:
    """The rule of #6685 for a device: an affected version proven where no close covered is new."""
    facts = {"kev": True, "installed_version": "1.2.0"}
    await closed(world, "settled", finding(world, evidence=facts), record={"branches": ["support/1.x"]})
    signal = finding(world, entry=SUPPORT, branch=branch, evidence=facts)
    assert (await world.open(signal) is not None) is opens


async def test_the_inventory_not_read_decides_nothing(world: Any) -> None:
    for how in ("not settled", "decided"):
        await closed(world, how, finding(world))
        world.unreadable = True
        signal = finding(world, repository=SITE, entry="2000001")
        assert await world.open(signal) is None and signal.state == "confirmed"
        world.unreadable = False


# ── the holds decided before ────────────────────────────────────────────


async def _held(world: Any, case: uuid.UUID, code: str, *signals: CtemSignal) -> None:
    async with world.sessions() as session:
        for signal in signals:
            signal.state = "watchlist"
            signal.decision = {
                "outcome": "watchlist",
                "state": "watchlist",
                "reason_code": code,
                "reason_params": {"case_id": str(case)},
                "hold_rule": "devices",
            }
            session.add(signal)
        await session.commit()


async def test_only_the_holds_on_an_advisory_never_covered_are_decided_again(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """300 held findings on 60 packages: the 12 whose advisory their case never covered go back, each once."""
    sent: list[uuid.UUID] = []

    async def decide(_db: Any, rows: list[Any], **_k: Any) -> dict[str, int]:
        for row in rows:
            sent.append(row.id)
            await base._confirm(_db, row)
        return {"confirmed": len(rows)}

    monkeypatch.setattr(store, "_decide_again", decide)
    codes = ("settled_not_relevant", "not_relevant_same_devices", "decided_no_new_fact")
    hows = ("settled", "not settled", "decided")
    wrong: set[uuid.UUID] = set()
    for n in range(60):
        package, which = f"package-{n}", n % 3
        case = await closed(world, hows[which], finding(world, package=package))
        async with world.sessions() as session:
            row = await session.get(CtemCase, case)
            assert row is not None
            row.keys = [f"patch:code/{package}"]
            await session.commit()
        repeats = [finding(world, package=package, entry=str(3000000 + i)) for i in range(4)]
        last = finding(world, B if n % 5 == 0 else None if n % 5 == 1 else A, package=package)
        await _held(world, case, codes[which], *repeats, last)
        if n % 5 == 0:
            wrong.add(last.id)
    assert len(wrong) == 12
    after, runs = 0.0, 0
    while await world.recheck(after=after):
        after, runs = after + 600, runs + 1
        assert runs < 10
    assert sorted(sent) == sorted(wrong)
    async with world.sessions() as session:
        left = list((await session.execute(select(CtemSignal).where(CtemSignal.state == "watchlist"))).scalars())
        assert len(left) == 288 and {row.decision["hold_rule"] for row in left if row.decision} == {"flaws"}
        statement = recheck.flaw_holds_select(NOW + timedelta(seconds=after), 500)
        assert list((await session.execute(statement)).scalars()) == []


async def test_a_member_recorded_before_the_fix_keeps_its_advisory(world: Any) -> None:
    """A member that left its closed case is known by a record; one written before names no advisory."""
    member = finding(world)
    case = await closed(world, "settled", member)
    async with world.sessions() as session:
        row = await session.get(CtemSignal, member.id)
        assert row is not None
        await decision_devices.note_covered(session, row, row.evidence, at=NOW, leaves=True)
        row.case_id, row.state = None, "discarded"
        await session.flush()
        event = (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.kind == COVERED_KIND))).scalar_one()
        record = json.loads(event.evidence or "")
        assert record.pop("advisories") == [A]
        event.evidence = json.dumps(record)
        await session.commit()
    assert await world.open(finding(world)) is None
    assert await signal_events(world, case) == 1
    assert await world.open(finding(world, B)) is not None


async def test_the_revision_builds_the_index_the_model_declares() -> None:
    name = "f7583flawhold1_ctem_signals_flaw_hold_index.py"
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / name
    spec = importlib.util.spec_from_file_location("f7583flawhold1", path)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    def run(sync_conn: Any, step: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with scratch_database("flaws7583mig", tables=[Base.metadata.tables["ctem_signals"]]) as db:

        async def after(step: Any = None) -> str | None:
            async with db.engine.connect() as conn:
                if step is not None:
                    await conn.run_sync(run, step)
                definition = text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_ctem_signals_flaw_hold'")
                found: str | None = await conn.scalar(definition)
                return found

        declared = await after()
        assert declared is not None and "hold_rule" in declared
        assert await after(revision.downgrade) is None
        assert await after(revision.upgrade) == declared
        assert await after(revision.upgrade) == declared  # idempotent
        statement = recheck.flaw_holds_select(NOW, 50)
        sql = str(statement.compile(db.engine, compile_kwargs={"literal_binds": True}))
        async with db.sessions() as session:
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            plan = "\n".join((await session.execute(text(f"EXPLAIN {sql}".replace(":", "\\:")))).scalars())
        assert "ix_ctem_signals_flaw_hold" in plan


async def test_a_hold_decided_now_is_not_read_again(world: Any) -> None:
    await closed(world, "settled", finding(world))
    assert await world.open(finding(world)) is None
    assert await world.recheck(after=600) == {}
