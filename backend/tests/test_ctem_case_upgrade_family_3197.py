"""One upgrade case per repository and package when dependency alerts name different fixed versions (#3197).

A CTEM platform showed two open cases ``Upgrade @graphql-tools/utils to 12.0.1 in <repo>`` and
``... to 12.0.2 in <repo>``, each with its own SLA: the signal case loop keyed on the exact fixed
version and joined only that version. ``open_from_signal`` now joins the open upgrade case of the
same ``upgrade:<repository>/<package>@`` prefix (and ``upgrade:-/<package>@`` for a source naming
the package and its fix), keeps every key, moves the target to the highest comparable version and
keeps the earliest SLA.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_open, opening_budget
from app.services.ctem.scoping import fix_resolution, open_cases, opening_pause, pending_events

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ctem_signal import CtemSignal

NOW = datetime(2026, 11, 30, 11, 0, tzinfo=UTC)
ORG = uuid.uuid4()
REPO = "acme/web"
PACKAGE = "@graphql-tools/utils"


def _signal(fixed: str, *, repository: str | None = REPO, package: str = PACKAGE, sla: int = 72) -> CtemSignal:
    evidence: dict[str, Any] = {"affected_package": package, "fixed_version": fixed}
    if repository:
        evidence["repository"] = repository
    return cast(
        "CtemSignal",
        SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=ORG,
            trigger_path="code_flaw",
            source_provider="github",
            lens="inside",
            subject_kind="code",
            subject_ref=f"{package} alert",
            subject_label=f"{package} alert",
            evidence=evidence,
            state="confirmed",
            case_id=None,
            updated_at=None,
            decision={"outcome": "case", "state": "confirmed", "severity": "P2", "sla_hours": sla, "scope": {}},
        ),
    )


class _Session:
    """Keeps the cases it is given and the rows added, and answers the open ones for every lookup."""

    def __init__(self) -> None:
        self.added: list[object] = []

    @property
    def cases(self) -> list[CtemCase]:
        return [r for r in self.added if isinstance(r, CtemCase)]

    def add(self, row: object) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None

    async def get(self, _model: object, case_id: object, **_options: object) -> CtemCase | None:
        return next((c for c in self.cases if c.id == case_id), None)

    def begin_nested(self) -> contextlib.AbstractAsyncContextManager[None]:
        """A savepoint that keeps nothing apart: the fake has no transaction."""
        return contextlib.nullcontext()

    async def execute(self, _statement: object, *_a: object, **_k: object) -> SimpleNamespace:
        cases = list(self.cases)
        return SimpleNamespace(scalars=lambda: iter(cases))


def _db(session: _Session) -> AsyncSession:
    return cast("AsyncSession", session)


@pytest.fixture(autouse=True)
def _opening_on(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    locks: list[str] = []

    async def is_on(_db: object, _vertical: str) -> bool:
        return True

    async def take(_vertical: str) -> bool:
        return True

    async def lock(_db: object, _org: object, _vertical: str, key: str) -> None:
        locks.append(key)

    async def route(*_a: object, **_k: object) -> object:
        from app.services.ctem.cases.case_owner import Route

        return Route()  # nobody to route to (#5271: a real empty route)

    async def not_resolved(*_a: object, **_k: object) -> bool:
        return False

    from app.services.ctem.cases import case_owner as ctem_case_owner

    monkeypatch.setattr(opening_pause, "is_on", is_on)
    monkeypatch.setattr(opening_budget, "take_opening_token", take)
    monkeypatch.setattr(open_cases, "hold_key_lock", lock)
    monkeypatch.setattr(case_open, "_resolved_on_inventory", not_resolved)
    monkeypatch.setattr(ctem_case_owner, "route_for_signal", route)
    return locks


async def _open(session: _Session, signal: CtemSignal, at: datetime = NOW) -> CtemCase | None:
    return await case_open.open_from_signal(_db(session), signal, events=pending_events.PendingEvents(), now=at)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [("12.0.1", "12.0.2"), ("12.0.2", "12.0.1")])
async def test_two_fixed_versions_of_one_package_in_one_repository_open_one_case(order: tuple[str, str]) -> None:
    session = _Session()
    first = await _open(session, _signal(order[0], sla=72))
    second = await _open(session, _signal(order[1], sla=24), NOW + timedelta(seconds=1))
    assert first is not None and second is first
    assert len(session.cases) == 1
    assert set(first.keys) == {f"upgrade:{REPO}/{PACKAGE}@12.0.1", f"upgrade:{REPO}/{PACKAGE}@12.0.2"}
    assert first.fixed_version == "12.0.2"
    assert first.title == f"Upgrade {PACKAGE} to 12.0.2 in {REPO}"
    # One SLA: the earliest one wins.
    assert first.sla_due_at == NOW + timedelta(seconds=1) + timedelta(hours=24)


@pytest.mark.asyncio
async def test_a_raised_target_is_recorded_and_never_lowered() -> None:
    session = _Session()
    case = await _open(session, _signal("12.0.1"))
    await _open(session, _signal("12.0.2"))
    await _open(session, _signal("12.0.0"))
    assert case is not None and case.fixed_version == "12.0.2"
    moves = [r for r in session.added if isinstance(r, CtemCaseEvent) and r.kind == "retargeted"]
    assert [(m.from_value, m.to_value) for m in moves] == [("12.0.1", f"upgrade:{REPO}/{PACKAGE}@12.0.2")]


@pytest.mark.asyncio
async def test_one_package_in_two_repositories_keeps_two_cases() -> None:
    session = _Session()
    a = await _open(session, _signal("12.0.1", repository="acme/web"))
    b = await _open(session, _signal("12.0.2", repository="acme/api"))
    assert a is not None and b is not None and a is not b


@pytest.mark.asyncio
async def test_two_packages_in_one_repository_keep_two_cases() -> None:
    session = _Session()
    a = await _open(session, _signal("12.0.1", package="@graphql-tools/utils"))
    b = await _open(session, _signal("12.0.2", package="@graphql-tools/schema"))
    assert a is not None and b is not None and a is not b


@pytest.mark.asyncio
async def test_identical_fixed_versions_still_group_on_the_exact_key() -> None:
    session = _Session()
    a = await _open(session, _signal("0.23.5", package="rustls"))
    b = await _open(session, _signal("0.23.5", package="rustls"))
    assert a is not None and b is a
    assert a.keys == [f"upgrade:{REPO}/rustls@0.23.5"]
    assert not any(isinstance(r, CtemCaseEvent) and r.kind == "retargeted" for r in session.added)


@pytest.mark.asyncio
async def test_a_non_comparable_pair_joins_and_keeps_the_first_readable_version() -> None:
    session = _Session()
    case = await _open(session, _signal("12.0.1"))
    joined = await _open(session, _signal("unknown-fix"))
    assert case is not None and joined is case
    assert case.fixed_version == "12.0.1"
    assert f"upgrade:{REPO}/{PACKAGE}@unknown-fix" in case.keys


@pytest.mark.asyncio
async def test_a_source_naming_the_package_and_its_fix_joins_the_same_way() -> None:
    session = _Session()
    a = await _open(session, _signal("4.17.20", repository=None, package="lodash"))
    b = await _open(session, _signal("4.17.21", repository=None, package="lodash"))
    assert a is not None and b is a
    assert a.fixed_version == "4.17.21"
    assert a.title == "Upgrade lodash to 4.17.21"


@pytest.mark.asyncio
async def test_a_later_alert_joins_the_oldest_of_duplicate_open_cases() -> None:
    session = _Session()
    newer = await _open(session, _signal("12.0.2"))
    older = await _open(session, _signal("12.0.1", repository="acme/api"))
    assert newer is not None and older is not None and newer is not older
    # A duplicate opened before #3197: same family, created earlier, returned after the newer one.
    older.keys = [f"upgrade:{REPO}/{PACKAGE}@12.0.1"]
    older.created_at = NOW - timedelta(days=1)
    joined = await _open(session, _signal("12.0.3"), NOW + timedelta(seconds=1))
    assert joined is older
    assert f"upgrade:{REPO}/{PACKAGE}@12.0.3" in older.keys
    assert f"upgrade:{REPO}/{PACKAGE}@12.0.3" not in newer.keys


@pytest.mark.asyncio
async def test_two_versions_of_one_family_meet_on_one_lock(_opening_on: list[str]) -> None:
    session = _Session()
    await _open(session, _signal("12.0.1"))
    await _open(session, _signal("12.0.2"))
    family = f"upgrade:{REPO}/{PACKAGE}@"
    assert _opening_on.count(family) == 2
    assert _opening_on.index(family) < _opening_on.index(f"{family}12.0.1")


def test_only_a_dependency_upgrade_carries_a_family() -> None:
    assert fix_resolution.fix_of(_signal("12.0.1")).family == f"upgrade:{REPO}/{PACKAGE}@"
    assert fix_resolution.fix_of(_signal("1.0", repository=None, package="lodash")).family == "upgrade:-/lodash@"
    cve = SimpleNamespace(**{**vars(_signal("1")), "trigger_path": "new_vulnerability", "evidence": {}})
    assert fix_resolution.fix_of(cast("CtemSignal", cve)).family == ""
