# SPDX-License-Identifier: Apache-2.0

"""The reads of many cases sent together, so a pass costs a few statements a batch and none a case (#7486).

A pass that decides its cases one at a time waits for the database once per read of each case. Far from the database,
that wait is the whole pass. Here the decisions of a batch of cases advance together, each on its own code, unchanged:

- Every decision reads through a :class:`Reads`, which stands for the session. When all of them wait for a read, the
  statements of one shape go out as one (``UNION ALL``, one arm per statement), and a statement several cases ask is
  sent once. Statements are sent one after the other, never two at a time on the connection.
- A :class:`Reads` never writes. A decision that would write, lock a row or change what it read stops there, and
  :func:`idle` says so: the caller decides that case again on its own, on a fresh read, as if no batch existed.
- What the batch read lives in a session of its own, in a savepoint, both dropped at the end. The caller's session
  never meets an object of the batch, so its next read of a case is never an older one.
- A statement that fails sends its batch again in two halves, down to the one case that cannot be read. That one is
  left to the caller too.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, cast

from sqlalchemy import Select, func, literal_column, select, union_all
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine.result import IteratorResult, Result, SimpleResultMetaData
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import _anonymous_label
from sqlalchemy.sql.selectable import CTE

from app.services.ctem.core import deadline as ctem_deadline

logger = logging.getLogger(__name__)

#: Most values one statement binds: PostgreSQL refuses more than 32,767.
MAX_BINDS = 20_000
#: How long the reads asked wait for the decisions that ask none: one may wait for another's read (a cache that lets
#: one caller load), or compute in a thread.
QUIET_SECONDS = 0.02
#: Most cases, and members they hold, of one batch: what it reads is in memory until its last case is decided.
CASES = 50
MEMBERS = 2000
#: The column that tells which statement of a group a row answers.
_ARM = "batch_arm"

Work = Callable[[AsyncSession], Awaitable[Any]]


class NotReadOnlyError(Exception):
    """A decision asked a :class:`Reads` for more than a read."""


@dataclass(eq=False)
class _Read:
    """One statement a decision waits for."""

    statement: Any
    turn: Reads
    answer: asyncio.Future[tuple[Sequence[str], list[Any]]]


class Reads:
    """What one decision of a batch reads through, in the place of its session."""

    def __init__(self, batch: _Batch) -> None:
        self._batch = batch
        #: Whether the decision asked for more than a read, or did not end.
        self.stopped = False
        self._held: list[Any] = []

    def _stop(self, what: str) -> NotReadOnlyError:
        # Kept, not only raised: a decision may catch what its reads raise.
        self.stopped = True
        return NotReadOnlyError(what)

    def __getattr__(self, name: str) -> Any:
        raise self._stop(name)

    @property
    def info(self) -> dict[Any, Any]:
        """What a reader keeps for the time of a session (the acceptances in force): shared by the batch alone."""
        return self._batch.session.info

    def copy(self, held: Any) -> Any:
        """The object *held* of the caller's session, as an object of the batch: no statement."""
        own = self._batch.session.sync_session.merge(held, load=False)
        self._held.append(own)
        return own

    def changed(self) -> bool:
        """Whether the decision changed an object it read."""
        return any(sa_inspect(held).modified for held in self._held)

    async def execute(self, statement: Any, params: Any = None, **_options: Any) -> Result[Any]:
        if params or not isinstance(statement, Select) or statement._for_update_arg is not None:
            raise self._stop("a statement that is not a plain read")
        names, rows = await self._batch.read(self, statement)
        if len(names) == 1 and rows and hasattr(type(rows[0][0]), "__mapper__"):
            self._held.extend(row[0] for row in rows)
        return IteratorResult(SimpleResultMetaData(names), iter(rows))

    async def scalars(self, statement: Any, params: Any = None, **options: Any) -> Any:
        return (await self.execute(statement, params, **options)).scalars()

    async def scalar(self, statement: Any, params: Any = None, **options: Any) -> Any:
        return (await self.execute(statement, params, **options)).scalar()

    async def get(self, entity: Any, ident: Any, **options: Any) -> Any:
        if options.get("with_for_update"):
            raise self._stop("a lock")
        (key,) = sa_inspect(entity).primary_key
        return (await self.execute(select(entity).where(key == ident))).scalar_one_or_none()

    async def flush(self, *_: Any) -> None:
        """Nothing to send: a decision that adds or changes something stops."""

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        """The batch holds the one savepoint."""
        yield


@dataclass(eq=False)
class _Batch:
    """The decisions of one batch and the reads they wait for."""

    session: AsyncSession
    waiting: list[_Read] = field(default_factory=list)
    #: The turns still deciding.
    active: set[Reads] = field(default_factory=set)
    moved: asyncio.Event = field(default_factory=asyncio.Event)
    #: What each statement answered: another case that asks the same is answered from here.
    known: dict[Any, tuple[Sequence[str], list[Any]]] = field(default_factory=dict)
    ended: bool = False

    async def read(self, turn: Reads, statement: Any) -> tuple[Sequence[str], list[Any]]:
        if self.ended:
            raise asyncio.CancelledError
        read = _Read(statement, turn, asyncio.get_running_loop().create_future())
        self.waiting.append(read)
        self.moved.set()
        return await read.answer

    async def decide(self, turn: Reads, work: Work) -> None:
        try:
            await work(cast("AsyncSession", turn))
        except Exception:  # the caller decides the case again, and says why it fails
            turn.stopped = True
        finally:
            self.active.discard(turn)
            self.moved.set()

    async def run(self, works: Sequence[Work]) -> list[bool]:
        """Per work, whether it ended with nothing to write. Raises when a statement failed."""
        turns = [Reads(self) for _ in works]
        self.active.update(turns)
        tasks = [asyncio.create_task(self.decide(t, w)) for t, w in zip(turns, works, strict=True)]
        try:
            while self.active:
                self.moved.clear()
                if not self.active <= {read.turn for read in self.waiting}:
                    try:
                        async with asyncio.timeout(QUIET_SECONDS if self.waiting else None):
                            await self.moved.wait()
                        continue
                    except TimeoutError:
                        pass
                asked, self.waiting = self.waiting, []
                await self._answer(asked)
        finally:
            # A statement failed: cancelled, never given the error, which may be of another case. A caller outside the
            # batch that waits for a read one of them shares (``stored_product_keys``) then reads for itself.
            self.ended = True
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return [not turn.stopped and not turn.changed() for turn in turns]

    async def _answer(self, asked: list[_Read]) -> None:
        shapes: dict[Any, dict[Any, list[_Read]]] = {}
        for read in asked:
            shape, values = _identity(read.statement)
            shapes.setdefault(shape, {}).setdefault((shape, values), []).append(read)
        for same in shapes.values():
            await self._send([key for key in same if key not in self.known], same)
            for key, reads in same.items():
                for read in reads:
                    if not read.answer.done():
                        read.answer.set_result(self.known[key])

    async def _send(self, keys: list[Any], reads: dict[Any, list[_Read]]) -> None:
        """Read the statements of *keys*, all of one shape, in as few statements as their values allow."""
        page: list[Any] = []
        bound = 0
        for key in keys:
            size = sum(len(v) if isinstance(v, tuple) else 1 for v in key[1])
            if page and bound + size > MAX_BINDS:
                await self._send_page(page, reads)
                page, bound = [], 0
            page.append(key)
            bound += size
        if page:
            await self._send_page(page, reads)

    async def _send_page(self, keys: list[Any], reads: dict[Any, list[_Read]]) -> None:
        statements = [reads[key][0].statement for key in keys]
        if len(statements) > 1 and (names := _joinable(statements[0])) is not None:
            for key, rows in zip(keys, await _together(self.session, statements), strict=True):
                self.known[key] = (names, rows)
            return
        for key, statement in zip(keys, statements, strict=True):
            result = await self.session.execute(statement)
            self.known[key] = (tuple(result.keys()), list(result.all()))


def _identity(statement: Any) -> tuple[Any, tuple[Any, ...]]:
    """The shape of a statement and the values it binds; a statement that cannot be compared is alone in its shape."""
    cache_key = statement._generate_cache_key()
    if cache_key is None:
        return id(statement), ()
    values = tuple(_frozen(bind.effective_value) for bind in cache_key.bindparams)
    try:
        hash(values)
    except TypeError:
        return id(statement), ()
    return cache_key.key, values


def _frozen(value: Any) -> Any:
    return tuple(value) if isinstance(value, (list, set, frozenset)) else value


def _joinable(statement: Any) -> tuple[str, ...] | None:
    """The names of the columns of *statement*, or of its one entity; ``None`` when it goes alone (pure)."""
    listed = statement.column_descriptions
    entities = [d for d in listed if _is_entity(d["expr"])]
    if statement._with_options or (entities and len(listed) > 1) or any(d.get("aliased") for d in entities):
        return None
    # The name of a WITH is taken once in a statement, where each arm would bring its own: only an unnamed one is joined.
    if any(isinstance(p, CTE) and not isinstance(p.name, _anonymous_label) for p in visitors.iterate(statement)):
        return None
    return tuple(str(d["name"] or f"column_{n}") for n, d in enumerate(listed))


def _is_entity(expression: Any) -> bool:
    return isinstance(expression, type) and hasattr(expression, "__mapper__")


async def _together(session: AsyncSession, statements: Sequence[Any]) -> list[list[Any]]:
    """The rows of each of *statements*, which have one shape, from one statement."""
    arms = []
    for n, statement in enumerate(statements):
        # A subquery each: its own ORDER BY, LIMIT, DISTINCT and WITH stay its own.
        arm = statement.subquery()
        arms.append(select(literal_column(str(n)).label(_ARM), *arm.c))
    every = union_all(*arms)
    entity = statements[0].column_descriptions[0]["expr"]
    query: Any = every
    if _is_entity(entity):
        rows = every.subquery()
        query = select(rows.c[_ARM], aliased(entity, rows, adapt_on_names=True))
    out: list[list[Any]] = [[] for _ in statements]
    # Never kept compiled: the text grows with the arms, and hundreds of them would fill the engine's cache.
    for row in (await session.execute(query, execution_options={"compiled_cache": None})).all():
        out[row[0]].append(tuple(row)[1:])
    return out


async def idle(db: AsyncSession, works: Sequence[Work], *, deadline: float | None = None) -> list[bool]:
    """Per work of *works*, whether it ended with nothing to write, all of them on reads sent together.

    ``False`` says nothing of the case but that it is to be decided on its own: it has something to write, it could
    not be read here, or *deadline* passed first. Pending changes are flushed; nothing is written.
    """
    if len(works) < 2:
        return [False] * len(works)
    await db.flush()
    try:
        connection = await db.connection()
        async with AsyncSession(
            bind=connection, join_transaction_mode="create_savepoint", autoflush=False, expire_on_commit=False
        ) as own:
            return await _Batch(own).run(works)
    except Exception as error:
        logger.info("CTEM batched reads of %d case(s) failed, read again in halves: %s", len(works), str(error)[:300])
    if ctem_deadline.past_deadline(deadline):
        return [False] * len(works)
    half = len(works) // 2
    return [*await idle(db, works[:half], deadline=deadline), *await idle(db, works[half:], deadline=deadline)]


async def next_batch(db: AsyncSession, ids: Sequence[uuid.UUID]) -> list[uuid.UUID]:
    """The first of the cases *ids*, in order, whose reads go together: :data:`CASES` and :data:`MEMBERS` at most.

    A case larger than that is a batch of its own, which its caller reads as before.
    """
    from app.models.ctem_case import CtemCaseIssue

    ahead = list(ids[:CASES])
    counted = select(CtemCaseIssue.case_id, func.count()).where(CtemCaseIssue.case_id.in_(ahead))
    sizes = {case_id: n for case_id, n in (await db.execute(counted.group_by(CtemCaseIssue.case_id))).all()}
    members = 0
    for n, case_id in enumerate(ahead):
        members += sizes.get(case_id, 0)
        if n and members > MEMBERS:
            return ahead[:n]
    return ahead


__all__ = ["NotReadOnlyError", "Reads", "idle", "next_batch"]
