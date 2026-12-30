# SPDX-License-Identifier: Apache-2.0
"""A refused scoping note names the verdicts accepted, and a verdict in bold is read (#7076), on fakes.

``update_case`` refuses ``relevance`` and ``exposure_read`` beside a note that states no scoping verdict. The
refusal did not say which verdicts exist, so an agent closing a case as not relevant tried values until one
passed and recorded ``proven not affected`` on facts nobody had read.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.agents import builtin_agents
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import scoping_verdicts
from app.services.ctem.scoping import case_relevance

NOW = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
_RELEVANCE = {"score": 12, "bar": 50, "relevant": False, "below_bar_settled": True}
_EXPOSURE_READ = {"unreadable": [{"name": "Mail tables", "reason": "not collected"}]}


class _Db:
    """``update_case`` with no history: what it adds is kept."""

    def __init__(self) -> None:
        self.added: list[Any] = []

    async def scalars(self, _query: Any) -> list[Any]:
        return []

    async def scalar(self, _query: Any) -> None:
        return None

    async def execute(self, _query: Any) -> Any:
        return SimpleNamespace(scalars=lambda: [])

    def add(self, row: Any) -> None:
        self.added.append(row)


def _case() -> Any:
    return SimpleNamespace(
        id=uuid.UUID("00000000-0000-4000-8000-000000007076"),
        organization_id=None,
        state="analyzing",
        owner_user_id=None,
        due_at=None,
        sla_breached_at=None,
        sla_provisional=False,
        validation_plan=False,
        validations=[],
        resolution_kind=None,
        accepted_reason=None,
        accepted_until=None,
        state_since=None,
    )


async def _update(db: _Db, case: Any, **kw: Any) -> Any:
    return await store.update_case(cast(Any, db), case, actor="agent-1", actor_kind="agent", now=NOW, **kw)


@pytest.mark.parametrize(
    ("field", "record"), [("relevance", _RELEVANCE), ("exposure_read", _EXPOSURE_READ)], ids=["relevance", "exposure"]
)
@pytest.mark.parametrize("note", ["Verdict scoping: not relevant (score 12, bar 50).", "Closed, below the bar.", None])
async def test_the_refusal_names_every_verdict_and_writes_nothing(field: str, record: Any, note: str | None) -> None:
    db, case = _Db(), _case()
    before = dict(vars(case))
    with pytest.raises(rules.CaseRuleError) as refused:
        await _update(db, case, note=note, **{field: record})
    said = str(refused.value)
    assert said.startswith(f"{field} goes with the note that states the scoping verdict")
    for verdict in ("proven affected", "proven not affected", "unproven"):
        assert f'"Verdict scoping: {verdict}"' in said
    assert "Not relevant is said by relevance.relevant" in said
    assert db.added == [] and vars(case) == before


@pytest.mark.parametrize(
    ("note", "verdict"),
    [
        # Bold around the verdict, around the label, around the label alone: all read since #7076.
        ("Verdict scoping: **unproven**", "unproven"),
        ("**Verdict scoping:** unproven", "unproven"),
        ("**Verdict scoping**: proven not affected. Read at its source.", "proven not affected"),
        ("Verdict scoping: **`proven affected`**", "proven affected"),
        # Read before #7076, unchanged.
        ("**Verdict scoping: unproven**", "unproven"),
        ("Verdict scoping: unproven, not relevant (42 of 50)", "unproven"),
        ("**Verdict scoping:** unproven. Earlier note: Verdict scoping: proven affected.", "proven affected"),
        # Never a verdict.
        ("Verdict scoping: not relevant (score 12, bar 50).", None),
        ("**Verdict scoping: not relevant**", None),
        ("**Verdict scoping:** not relevant, exposure unproven", None),
        ("**Verdict validation:** unproven", None),
    ],
)
def test_a_verdict_in_bold_is_read(note: str, verdict: str | None) -> None:
    assert scoping_verdicts.scoping_verdict(note) == verdict


async def test_an_unproven_note_settled_below_the_bar_closes_as_not_relevant() -> None:
    db, case = _Db(), _case()
    await _update(
        db,
        case,
        state="resolved",
        resolution_kind="not_relevant",
        evidence="Not relevant: score 12 against a bar of 50.",
        note="**Verdict scoping:** unproven. Where the image runs was not read; settled below the bar.",
        relevance=dict(_RELEVANCE),
    )
    assert (case.state, case.resolution_kind) == ("resolved", "not_relevant")
    assert case_relevance.RELEVANCE_KIND in [getattr(row, "kind", None) for row in db.added]


def test_the_persona_says_the_verdict_of_a_not_relevant_close_with_a_fact_unread() -> None:
    seeds = Path(builtin_agents.__file__).parent / "seed_data" / "agent_persona"
    persona = (seeds / "ctem-threat-response-orchestrator.md").read_text(encoding="utf-8")
    relevance = next(line for line in persona.splitlines() if line.startswith("1. **Relevance.**"))
    assert (
        "A not-relevant close with a fact left unread, settled below the bar or decided by a person, "
        "is written `Verdict scoping: unproven`"
    ) in relevance
