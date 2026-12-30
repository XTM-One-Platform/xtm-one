"""#7273: an agent lists the dead-lettered signal deliveries and their last error, not only their count.

``get_ctem_pass_outcomes(inbox="dead_letters")`` answers ``signal_inbox.dead_letters`` for an
administrator; every other ``inbox`` reading says how many deliveries it leaves out. The error is the
text of a failure, so what an agent reads of it carries no credential and nothing of the delivery.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.core import pass_records
from app.services.ctem.reporting import signal_inbox_metrics as metrics
from app.services.ctem.signals import signal_inbox as inbox

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


def _row(number: int, *, dead: bool = True, error: str | None = "recording took over 5s") -> SimpleNamespace:
    return SimpleNamespace(
        id=f"row-{number}",
        provider="opencti",
        integration_id="integration-1",
        event_key="update",
        attempts=10,
        created_at=NOW - timedelta(hours=number + 2),
        dead_lettered_at=NOW - timedelta(hours=number) if dead else None,
        last_error=error,
        payload={"name": "delivery content"},
    )


class _Table:
    """The intake session over inbox rows: each read answers the rows its WHERE, ORDER BY and LIMIT take."""

    def __init__(self, rows: list[SimpleNamespace], *, count_fails: bool = False) -> None:
        self.rows = rows
        self.count_fails = count_fails
        self.statements: list[str] = []

    async def execute(self, statement: Any) -> Any:
        compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
        sql = str(compiled)
        self.statements.append(sql)
        dead = "dead_lettered_at IS NOT NULL" in sql
        assert dead or "dead_lettered_at IS NULL" in sql
        chosen = [r for r in self.rows if (r.dead_lettered_at is not None) == dead]
        if dead and "LIMIT" in sql:
            assert "ORDER BY ctem_signal_inbox.dead_lettered_at DESC" in sql
            bound = next(v for k, v in compiled.params.items() if k.startswith("param"))
            newest = sorted(chosen, key=lambda r: r.dead_lettered_at, reverse=True)[:bound]
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: newest))
        if dead:
            if self.count_fails:
                raise RuntimeError("database down")
            return SimpleNamespace(scalar_one=lambda: len(chosen))
        if "GROUP BY" in sql:
            times = [r.created_at for r in chosen]
            groups = [("opencti", len(chosen), min(times), max(times))] if chosen else []
            return SimpleNamespace(all=lambda: groups)
        if "ORDER BY" in sql:
            head = [(r.id, r.provider, r.integration_id, r.event_key, r.attempts, r.created_at) for r in chosen]
            return SimpleNamespace(all=lambda: head)
        oldest = min((r.created_at for r in chosen), default=None)
        return SimpleNamespace(one=lambda: (len(chosen), oldest))

    async def __aenter__(self) -> _Table:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


class _Session:
    def __init__(self, *, admin: bool) -> None:
        self.admin = admin

    async def get(self, *_a: Any) -> Any:
        return SimpleNamespace(is_admin=self.admin)

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture
def ask(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Call the tool over a table of inbox rows, as an administrator unless said otherwise."""
    from app.core import database
    from app.services import organizations
    from app.services.builtin_tools import ctem_admin

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    async def _nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def _history(*_a: Any, **_k: Any) -> tuple[list[Any], bool]:
        return [], False

    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(pass_records, "read", _nothing)
    monkeypatch.setattr(pass_records, "history", _history)
    monkeypatch.setattr(metrics, "accepted_per_minute", _nothing)

    async def _ask(table: _Table, *, admin: bool = True, **arguments: Any) -> str:
        monkeypatch.setattr(database, "async_session", lambda: _Session(admin=admin))
        monkeypatch.setattr(database, "intake_session", lambda: table)
        _defs, executor = ctem_admin.build_ctem_admin_tools(user_id=str(uuid.uuid4()))
        handler = executor.handler(ctem_admin.PASS_OUTCOMES_TOOL)
        assert handler is not None
        return str(await handler(**arguments))

    return _ask


async def test_the_dead_letters_are_listed_with_their_error_and_no_payload(ask: Any) -> None:
    raw = await ask(_Table([_row(1)]), inbox="dead_letters")
    answer = json.loads(raw)
    assert answer["count"] == 1
    assert answer["rows"] == [
        {
            "id": "row-1",
            "provider": "opencti",
            "integration_id": "integration-1",
            "event_key": "update",
            "resource_type": None,
            "resource_id": None,
            "attempts": 10,
            "accepted_at": str(NOW - timedelta(hours=3)),
            "dead_lettered_at": str(NOW - timedelta(hours=1)),
            "last_error": "recording took over 5s",
        }
    ]
    assert "delivery content" not in raw and "administrator" in answer["note"]


async def test_an_openaev_dead_letter_names_the_object_it_is_about(ask: Any) -> None:
    """#7373: which scenario a dead-lettered score drop is about, and nothing else of the delivery."""
    row = _row(1)
    row.provider = "openaev"
    row.payload = {
        "_openaev_event": {"resource_type": "SCENARIO", "resource_id": "scenario-1", "message": "delivery content"}
    }
    raw = await ask(_Table([row]), inbox="dead_letters")
    (listed,) = json.loads(raw)["rows"]
    assert (listed["resource_type"], listed["resource_id"]) == ("SCENARIO", "scenario-1")
    assert "delivery content" not in raw


async def test_the_limit_bounds_the_rows_and_the_count_stays_the_total(ask: Any) -> None:
    table = _Table([_row(n) for n in range(60)])
    two = json.loads(await ask(table, inbox="dead_letters", limit=2))
    assert two["count"] == 60 and [r["id"] for r in two["rows"]] == ["row-0", "row-1"]
    assert len(json.loads(await ask(table, inbox="dead_letters"))["rows"]) == 50
    assert len(json.loads(await ask(table, inbox="dead_letters", limit="many"))["rows"]) == 50
    many = _Table([_row(n) for n in range(inbox.DEAD_LETTER_LIST_MAX + 5)])
    assert len(json.loads(await ask(many, inbox="dead_letters", limit=10_000))["rows"]) == inbox.DEAD_LETTER_LIST_MAX


@pytest.mark.parametrize("value", ["dead_letters", "provider", "provider,dead_letters", "payload"])
async def test_a_person_who_is_no_administrator_reads_nothing(ask: Any, value: str) -> None:
    table = _Table([_row(1)])
    answer = await ask(table, admin=False, inbox=value)
    assert answer.startswith("Refused: this CTEM tool is for an administrator")
    assert table.statements == []


async def test_the_queue_leaves_dead_letters_out_and_says_how_many(ask: Any) -> None:
    answer = json.loads(await ask(_Table([_row(1)]), inbox="provider"))
    assert answer["total"] == 0 and answer["rows"] == [] and answer["head"] == []
    assert answer["dead_lettered"] == 1 and "dead_letters" in answer["dead_lettered_note"]

    mixed = json.loads(await ask(_Table([_row(1), _row(2, dead=False)]), inbox="provider"))
    assert mixed["total"] == 1 and mixed["dead_lettered"] == 1


async def test_a_queue_with_no_dead_letter_says_zero_without_a_note(ask: Any) -> None:
    answer = json.loads(await ask(_Table([_row(1, dead=False)]), inbox="provider"))
    assert answer["dead_lettered"] == 0 and "dead_lettered_note" not in answer


async def test_an_unread_count_is_unknown_never_zero(ask: Any) -> None:
    answer = json.loads(await ask(_Table([_row(1)], count_fails=True), inbox="provider"))
    assert answer["total"] == 0 and answer["dead_lettered"] is None
    assert "unknown, not 0" in answer["dead_lettered_note"]


async def test_an_unread_list_is_an_error_never_an_empty_list(ask: Any) -> None:
    answer = await ask(_Table([_row(1)], count_fails=True), inbox="dead_letters")
    assert answer.startswith("Error: the signal inbox could not be read")


@pytest.mark.parametrize("value", ["provider,dead_letters", "dead_letters, age", ["dead_letters", "payload"]])
async def test_dead_letters_mixed_with_a_dimension_is_refused(ask: Any, value: Any) -> None:
    table = _Table([_row(1)])
    answer = await ask(table, inbox=value)
    assert answer.startswith("Refused: dead_letters is read alone") and table.statements == []


async def test_an_unknown_value_is_refused_naming_dead_letters(ask: Any) -> None:
    table = _Table([_row(1)])
    answer = await ask(table, inbox="payload")
    assert answer.startswith("Refused: group_by takes one or more of: provider") and "dead_letters" in answer
    assert table.statements == []


async def test_the_tool_answers_the_readable_error_only(ask: Any) -> None:
    stored = "refused\n[SQL: INSERT INTO x]\n[parameters: ('delivery content',)]"
    raw = await ask(_Table([_row(1, error=stored)]), inbox="dead_letters")
    assert json.loads(raw)["rows"][0]["last_error"] == "refused" and "delivery content" not in raw


@pytest.mark.parametrize(
    ("stored", "read"),
    [
        (None, None),
        ("  ", None),
        ("recording took over 5s", "recording took over 5s"),
        ("QueuePool limit reached, can't connect", "QueuePool limit reached, can't connect"),
        # A database error: the driver's detail, the statement and its parameters follow the first line.
        (
            "(sqlalchemy.exc.IntegrityError) <class 'asyncpg.exceptions.NotNullViolationError'>: null value in "
            'column "title" of relation "ctem_signals"\nDETAIL:  Failing row contains (acme-host).\n[SQL: INSERT]',
            "(sqlalchemy.exc.IntegrityError) <class 'asyncpg.exceptions.NotNullViolationError'>: null value in "
            'column "title" of relation "ctem_signals"',
        ),
        ("invalid input for query argument $2: 'acme-host' (expected int)", None),
        ('invalid input syntax for type uuid: "acme-host"', None),
        ("bad value: {'name': 'acme-host', \"it's\": \"acme-host\"}", None),
        # Cut inside a value: the quote never closes.
        ("unexpected 'acme-host and the rest of the delive", None),
        ("1 validation error for Event\nname\n  Input should be a string [input_value='acme-host']", None),
        ("401 for https://user:acme-host@example.org/hook?key=acme-host", None),
        ("connect failed password=acme-host", None),
        ("connect failed (client_secret: acme-host)", None),
        ("refused: Authorization: Bearer acme-host-0123456789", None),
        ("refused ghp_acmehost0123456789acmehost", None),
    ],
)
def test_the_readable_error_says_why_and_never_what_the_delivery_held(stored: str | None, read: str | None) -> None:
    answer = inbox.readable_error(stored)
    if stored is None or not stored.strip() or read is not None:
        assert answer == read
        return
    assert answer and "acme" not in answer
    assert answer.split()[0] == stored.split()[0]


def test_the_readable_error_is_bounded_after_the_masking() -> None:
    long = inbox.readable_error("x " * 250)
    assert long is not None and len(long) == inbox.READABLE_ERROR_MAX and long.endswith("...")
    # A credential across the bound is masked whole, never cut into an unmasked half.
    across = inbox.readable_error("y " * 90 + "ghp_" + "a1" * 20)
    assert across is not None and "ghp_" not in across
