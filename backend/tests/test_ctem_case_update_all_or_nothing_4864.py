# SPDX-License-Identifier: Apache-2.0
"""A refused package check leaves nothing of the ``update_ctem_case`` call (#4864).

``update_ctem_case`` with ``note`` and ``threat_package`` answered "Refused ...
Nothing was changed." when the package check refused, yet the note was kept:
the OpenCTI credential lookup of ``grouping_placement`` released the pool
connection by committing the caller's transaction, the note with it. The
placement reads now keep the caller's transaction open:

1. a refused package leaves no note (and no other row of the call);
2. an accepted package writes exactly one note and one ``threat_package`` row;
3. four attempts, three refused then one accepted, leave exactly one note;
4. ``grouping_placement`` and the approved-draft read never commit the session.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, cast

import pytest

from app.integrations.providers.opencti import _common as opencti_common
from app.integrations.providers.opencti import package_reads
from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.validation import threat_package_live as package_live
from tests.test_ctem_case_tools import _Db, env  # noqa: F401  (fixture)

GROUPING = "8a3e2f10-4c5d-4b6e-9f70-1a2b3c4d5e6f"
BASE = "https://cti.example.test"
GROUPING_URL = f"{BASE}/dashboard/analyses/groupings/{GROUPING}"
PACKAGE = {"grouping_id": GROUPING, "name": "CVE-2026-1234", "url": GROUPING_URL}


class _TxDb(_Db):
    """A session with a transaction: ``add`` stages, ``commit`` keeps, closing without a commit drops."""

    def __init__(self) -> None:
        super().__init__()
        self.kept: list[Any] = []
        self.pending: list[Any] = []

    @property  # type: ignore[override]
    def added(self) -> list[Any]:
        return [*self.kept, *self.pending]

    @added.setter
    def added(self, _rows: list[Any]) -> None:
        self.pending = []

    def add(self, row: Any) -> None:
        self.pending.append(row)

    async def commit(self) -> None:
        self.commits += 1
        self.kept.extend(self.pending)
        self.pending = []

    def in_transaction(self) -> bool:
        return bool(self.pending)

    def rollback_on_close(self) -> None:
        self.pending = []

    def kept_of(self, kind: str) -> list[CtemCaseEvent]:
        return [r for r in self.kept if isinstance(r, CtemCaseEvent) and r.kind == kind]


def _opencti(monkeypatch: pytest.MonkeyPatch, world: dict[str, bool]) -> list[bool]:
    """OpenCTI as the user reads it; the credential lookup commits the session unless told not to.

    ``world["live"]`` says whether the Grouping is in the live graph (no open draft holds it).
    """
    releases: list[bool] = []

    async def creds(db: Any, user_id: str, provider: str, *, release: bool = True) -> Any:
        releases.append(release)
        if release:
            # What release_db_connection_before_loop does with an open transaction.
            await db.commit()
        return BASE, {"Authorization": "Bearer user-jwt"}

    async def graphql(client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_: Any) -> Any:
        if "draftWorkspaces" in query:
            return {"draftWorkspaces": {"edges": []}}, None
        return {"grouping": {"id": variables["id"]} if world["live"] else None}, None

    monkeypatch.setattr(package_live, "user_creds", creds)
    monkeypatch.setattr(opencti_common, "_graphql", graphql)
    monkeypatch.setattr(package_reads, "attach_probe", lambda headers, base_url: headers)
    return releases


@pytest.fixture
def tx(env: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    """The tool's session is transactional: what is not committed is dropped when the call ends."""
    env.db = _TxDb()

    @asynccontextmanager
    async def _session() -> Any:
        try:
            yield env.db
        finally:
            env.db.rollback_on_close()

    monkeypatch.setattr("app.core.database.async_session", _session)
    return env


async def _write(seen: Any, note: str) -> str:
    return await seen.call("update_ctem_case", case_id=str(seen.case.id), note=note, threat_package=dict(PACKAGE))


async def test_a_refused_package_leaves_no_note(tx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Acceptance 1: the Grouping is neither live nor in an open draft, the call is refused whole."""
    releases = _opencti(monkeypatch, {"live": False})
    answer = await _write(tx, "Threat package recorded on the Grouping page.")
    assert answer.startswith("Refused") and "Nothing was changed" in answer
    assert tx.db.commits == 0 and tx.db.kept == []
    assert releases and not any(releases), "the placement read never releases the caller's write"


async def test_an_accepted_package_writes_one_note_and_one_package(tx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Acceptance 2."""
    _opencti(monkeypatch, {"live": True})
    answer = await _write(tx, "Threat package recorded on the Grouping page.")
    assert not answer.startswith("Refused"), answer
    assert tx.db.commits == 1
    assert len(tx.db.kept_of("note")) == 1 and len(tx.db.kept_of("threat_package")) == 1


async def test_three_refusals_then_an_acceptance_leave_one_note(tx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Acceptance 3: the retries a refusal invites never multiply the note."""
    world = {"live": False}
    _opencti(monkeypatch, world)
    for _ in range(3):
        assert "Nothing was changed" in await _write(tx, "Threat package recorded on the Grouping page.")
    world["live"] = True
    assert not (await _write(tx, "Threat package recorded on the Grouping page.")).startswith("Refused")
    assert len(tx.db.kept_of("note")) == 1 and len(tx.db.kept_of("threat_package")) == 1


async def test_grouping_placement_leaves_the_session_transaction_open(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _TxDb()
    db.add(CtemCaseEvent(kind="note", reason="staged by the caller"))
    releases = _opencti(monkeypatch, {"live": True})
    placement = await package_live.grouping_placement(cast(Any, db), "u-1", GROUPING)
    assert placement.where == package_live.LIVE
    assert releases == [False] and db.commits == 0 and db.in_transaction()


async def test_the_approved_draft_read_leaves_the_session_transaction_open(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _TxDb()
    db.add(CtemCaseEvent(kind="note", reason="staged by the caller"))
    releases = _opencti(monkeypatch, {"live": True})
    other = "1b2c3d4e-5f60-4718-8293-a4b5c6d7e8f9"
    await package_live._validated_from_approved_draft(
        cast(Any, db), "u-1", {**PACKAGE}, f"package:{other}@c47347ef-2b3c-4d5e-8f60-718293a4b5c6", None
    )
    assert releases == [False] and db.commits == 0 and db.in_transaction()
