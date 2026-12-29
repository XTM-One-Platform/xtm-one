# SPDX-License-Identifier: Apache-2.0
"""The code hosts, and those whose left-out repositories discard signals, are declared by the code connector (#6760).

Today's answers for GitHub and GitLab are pinned, then an invented source with the same declaration gets the
same treatment with no change in the shared modules.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.inventory import sync as osync
from app.services.inventory.connectors import code

INVENTED = "acme_forge"
FORK = "acme/left-pad-fork"


@pytest.fixture
def invented(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(code, "SOURCES", (*code.SOURCES, INVENTED))
    monkeypatch.setattr(code, "LABELS", {**code.LABELS, INVENTED: "Acme Forge"})
    monkeypatch.setattr(code, "LEFT_OUT_DISCARDS_SIGNALS", code.LEFT_OUT_DISCARDS_SIGNALS | {INVENTED})
    return INVENTED


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> list[Any]:
        return self._rows


class _Db:
    """Answers each statement from *answers*, in order, and keeps its SQL."""

    def __init__(self, *answers: list[Any]) -> None:
        self.answers = list(answers)
        self.sql: list[str] = []
        self.info: dict[str, Any] = {}

    async def execute(self, statement: Any) -> _Rows:
        self.sql.append(
            str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[no-untyped-call]
        )
        return _Rows(self.answers.pop(0) if self.answers else [])


def _facts(source: str) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="inside",
        subject_kind="software",
        subject_ref="left-pad",
        source_provider=source,
        evidence={"repository": FORK},
    )


def _rec(source: str, *tags: str) -> retire.RecordRead:
    return retire.RecordRead(
        record_id=source, source=source, name_key=FORK, external_key="", status="", tags=tags, asset_id="A"
    )


async def _scoped(source: str) -> tuple[gate.SignalFacts, _Db]:
    db = _Db([{}], [{store.LEFT_OUT_REPOSITORIES_KEY: {FORK: "fork"}}], [{}])
    return await store._with_repository_scope(cast(AsyncSession, db), _facts(source)), db


async def _discarded(source: str) -> tuple[Any, _Db]:
    row = SimpleNamespace(
        evidence={"repository": FORK}, decision={}, state="to_validate", updated_at=None, gate_attempted_at=None
    )
    db = _Db([{}], [row])
    count = await store.discard_left_out_repositories(
        cast(AsyncSession, db), organization_id=uuid.uuid4(), source=source, left_out={FORK: "fork"}
    )
    assert count == 1
    return row, db


def _plan(**values: Any) -> Any:
    return SimpleNamespace(**{"error": None, "left_out": {FORK: "fork"}, **values})


def _sync(source: str, section: str = "assets") -> Any:
    return SimpleNamespace(section=section, source=source)


def test_the_declarations_hold_the_sources_listed_before() -> None:
    assert code.SOURCES == ("github", "gitlab")
    assert sorted(code.LEFT_OUT_DISCARDS_SIGNALS) == ["github"]


@pytest.mark.parametrize("source", ["github", "gitlab", INVENTED])
@pytest.mark.usefixtures("invented")
def test_a_code_host_stating_the_end_retires_the_repository_a_silent_source_still_lists(source: str) -> None:
    assert FORK in retire.retired_of([FORK], [_rec(source, "archived"), _rec("openaev")], [])
    # The code host that states no end keeps it, whatever another code host says.
    assert retire.retired_of([FORK], [_rec("github", "archived"), _rec(f"{source}"), _rec("gitlab")], []) == {}


def test_a_source_that_is_no_code_host_is_no_authority() -> None:
    assert retire.retired_of([FORK], [_rec(INVENTED, "archived"), _rec("openaev")], []) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["github", INVENTED])
@pytest.mark.usefixtures("invented")
async def test_a_signal_on_a_left_out_repository_is_flagged_from_its_own_source(source: str) -> None:
    facts, db = await _scoped(source)
    assert facts.evidence[gate.REPOSITORY_FORK] is True
    assert facts.repositories_left_out == ("archived", "fork")
    assert len(db.sql) == 3 and all(f"'{source}'" in sql for sql in db.sql)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["gitlab", "manual", ""])
async def test_a_source_that_does_not_declare_it_is_never_read(source: str) -> None:
    facts, db = await _scoped(source)
    assert facts == _facts(source) and db.sql == []
    assert await store._included_for(cast(AsyncSession, db), source) == () and db.sql == []


@pytest.mark.asyncio
async def test_two_sources_of_one_session_never_share_their_answer(invented: str) -> None:
    db = _Db([{}], [{store.LEFT_OUT_REPOSITORIES_KEY: {FORK: "fork"}}], [{}], [{}], [{}])
    first = await store._with_repository_scope(cast(AsyncSession, db), _facts("github"))
    second = await store._with_repository_scope(cast(AsyncSession, db), _facts(invented))
    assert gate.REPOSITORY_FORK in first.evidence and gate.REPOSITORY_FORK not in second.evidence


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "label"), [("github", "GitHub"), (INVENTED, "Acme Forge")])
@pytest.mark.usefixtures("invented")
async def test_the_waiting_signals_of_the_source_alone_are_discarded(source: str, label: str) -> None:
    row, db = await _discarded(source)
    assert row.state == "discarded" and row.decision["reason_code"] == store.REPOSITORY_NOT_IMPORTED_CODE
    assert row.decision["reason"] == f"the repository (fork) is left out by the {label} asset sync, never imported"
    assert f"source_provider = '{source}'" in db.sql[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["github", INVENTED])
@pytest.mark.usefixtures("invented")
async def test_a_kind_the_source_now_imports_is_decided_again(source: str) -> None:
    db = _Db([{"include_forks": "true"}])
    assert await store._included_for(cast(AsyncSession, db), source) == ("fork",)
    assert f"'{source}'" in db.sql[0]


@pytest.mark.parametrize(("source", "kept"), [("github", True), (INVENTED, True), ("gitlab", False), ("intune", False)])
@pytest.mark.usefixtures("invented")
def test_a_sync_keeps_its_left_out_repositories_when_its_source_declares_it(source: str, kept: bool) -> None:
    assert osync._records_left_out(_sync(source), _plan()) is kept
    assert osync._left_out_due(_sync(source), _plan()) is kept
    assert osync._left_out_due(_sync(source), _plan(left_out={})) is False
    assert osync._records_left_out(_sync(source), _plan(error="refused")) is False
    assert osync._records_left_out(_sync(source, "software"), _plan()) is False
