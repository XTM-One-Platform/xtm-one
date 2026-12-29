# SPDX-License-Identifier: Apache-2.0

"""#6359 on PostgreSQL: the decision batch's related-signals read on ctem.one-sized data.

On ctem.one (20 Dec 2026) the batch's ranked read (``row_number() OVER (PARTITION BY subject)`` over every signal of
the batch's subjects) held the lookup retry's connection 17-21 s and no row was decided. Seeded with 200,000 signals
on hot subjects (one CVE 60,000 times, 40 others 3,500 times each), a batch of 50 rows on those subjects reads its
related signals as one ``ORDER BY id LIMIT`` descent per subject on ``ix_ctem_signals_org_subject_id``: each subject
gets the same first signals by id the ranked read gave, and the executed plan of the statement sent reads the rows
of the limits and no other.
"""

from __future__ import annotations

import time
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.organization import Organization
from app.services.ctem.scoping import scope_gate_store as store
from tests.scratch_database import ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

HOT = 60_000
WARM_SUBJECTS = 40
WARM = 3_500
#: The time given to the read: what it reads is checked, never how long a busy machine takes to read it (#6800).
READ_SECONDS = 600.0


@contextmanager
def _signal_reads_explained(db: ScratchDatabase) -> Iterator[list[dict[str, Any]]]:
    """The executed plan of each read of ``ctem_signals`` sent in the block, taken just before the read itself."""
    plans: list[dict[str, Any]] = []

    def before(conn: Any, _cur: Any, statement: str, parameters: Any, _ctx: Any, _many: Any) -> None:
        if "FROM ctem_signals" in statement and not statement.startswith("EXPLAIN"):
            explained = conn.exec_driver_sql(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {statement}", parameters)
            plans.append(explained.scalar_one()[0]["Plan"])

    event.listen(db.engine.sync_engine, "before_cursor_execute", before)
    try:
        yield plans
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", before)


def _nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for child in plan.get("Plans", []):
        yield from _nodes(child)


async def test_the_batch_reads_each_subject_as_one_bounded_index_descent() -> None:
    tables = [Base.metadata.tables["ctem_signals"]]
    async with scratch_database("related6359", tables=tables) as db:
        org = uuid.uuid4()
        async with db.sessions() as session:
            session.add(Organization(id=org, name="A", role="primary", relationship=None))
            await session.commit()
        insert = (
            "INSERT INTO ctem_signals (id, organization_id, trigger_path, lens, source_provider, subject_kind,"
            " subject_ref, observed_at, first_seen_at, last_seen_at, seen_count, evidence, dedupe_key, state,"
            " recorded_via, recorded_by, created_at, updated_at)"
            " SELECT gen_random_uuid(), :org, 'new_vulnerability', 'world', 'opencti', 'vulnerability', {ref},"
            " now(), now(), now(), 1, '{{}}', {key}, 'to_validate', 'listener', 'system', now(), now()"
            " FROM generate_series(1, :n) AS g"
        )
        async with db.engine.begin() as conn:
            await conn.execute(text(insert.format(ref="'CVE-2026-0001'", key="'hot-' || g")), {"org": org, "n": HOT})
            await conn.execute(
                text(insert.format(ref="'CVE-2026-1' || (g % :s)", key="'warm-' || g")),
                {"org": org, "n": WARM_SUBJECTS * WARM, "s": WARM_SUBJECTS},
            )
            await conn.execute(text("ANALYZE ctem_signals"))

        subjects = ["cve-2026-0001"] + [f"cve-2026-1{n}" for n in range(WARM_SUBJECTS)]
        rows = [
            SimpleNamespace(
                id=uuid.uuid4(),
                organization_id=org,
                subject_kind="vulnerability",
                subject_ref=subjects[n % len(subjects)].upper(),
                recorded_by="system",
                recorded_by_agent_id=None,
            )
            for n in range(50)
        ]
        on_subject = Counter(row.subject_ref.lower() for row in rows)
        async with db.sessions() as session, session.begin():
            before = (await session.execute(text("SHOW statement_timeout"))).scalar()
            with store.decide_reads_per_pass(rows, read_until=time.monotonic() + READ_SECONDS) as held:
                with _signal_reads_explained(db) as plans:
                    await store.prepare_related(session, held)
                assert not held.unread and not held.fallback
                assert held.related is not None
                hot = held.related[(org, "vulnerability", "cve-2026-0001")]
                # The per-row limit plus the batch's rows on the subject, the first by id, as the ranked read.
                assert len(hot) == store.RELATED_READ_LIMIT + on_subject["cve-2026-0001"]
                first = (
                    (
                        await session.execute(
                            text(
                                "SELECT id::text FROM ctem_signals WHERE organization_id = :org"
                                " AND lower(subject_ref) = 'cve-2026-0001' ORDER BY id LIMIT :n"
                            ),
                            {"org": org, "n": len(hot)},
                        )
                    )
                    .scalars()
                    .all()
                )
                assert [sid for sid, _by, _r in hot] == list(first)
            # The transaction's statement timeout is given back after the read.
            assert (await session.execute(text("SHOW statement_timeout"))).scalar() == before

        # One statement for the 41 subjects, and in it one descent of the index per subject.
        assert len(plans) == 1
        nodes = list(_nodes(plans[0]))
        assert not [node["Node Type"] for node in nodes if "Sort" in node["Node Type"]], plans[0]
        scans = [node for node in nodes if "Scan" in node["Node Type"]]
        assert [(scan["Node Type"], scan.get("Index Name")) for scan in scans] == [
            ("Index Scan", "ix_ctem_signals_org_subject_id")
        ] * len(subjects), plans[0]
        # Each descent stops at its subject's limit: no signal read past it, none read then left out.
        limits = sorted(store.RELATED_READ_LIMIT + count for count in on_subject.values())
        assert sorted(scan["Actual Rows"] for scan in scans) == limits
        assert all(scan["Actual Loops"] == 1 and not scan.get("Rows Removed by Filter") for scan in scans), plans[0]
        # A row costs its heap block, a descent a few index blocks: far under the thousands a subject holds.
        blocks = [scan["Shared Hit Blocks"] + scan["Shared Read Blocks"] for scan in scans]
        assert max(blocks) <= 2 * max(limits), blocks
