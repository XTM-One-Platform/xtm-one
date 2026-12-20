# SPDX-License-Identifier: Apache-2.0

"""#6359 on PostgreSQL: the decision batch's related-signals read on ctem.one-sized data.

On ctem.one (20 Dec 2026) the batch's ranked read (``row_number() OVER (PARTITION BY subject)`` over every signal of
the batch's subjects) held the lookup retry's connection 17-21 s and no row was decided. Seeded with 200,000 signals
on hot subjects (one CVE 60,000 times, 40 others 3,500 times each), a batch of 50 rows on those subjects reads its
related signals as one ``ORDER BY id LIMIT`` descent per subject on ``ix_ctem_signals_org_subject_id``: the plan
uses the index, each subject gets the same first signals by id the ranked read gave, and the read stays well under
the decision window.
"""

from __future__ import annotations

import logging
import time
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.organization import Organization
from app.services import ctem_scope_gate_store as store
from tests.scratch_database import scratch_database

pytestmark = pytest.mark.integration

HOT = 60_000
WARM_SUBJECTS = 40
WARM = 3_500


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

        async with db.engine.connect() as conn:
            plan = "\n".join(
                row[0]
                for row in (
                    await conn.execute(
                        text(
                            "EXPLAIN SELECT id FROM ctem_signals WHERE organization_id = :org"
                            " AND subject_kind = 'vulnerability' AND lower(subject_ref) = 'cve-2026-0001'"
                            " ORDER BY id LIMIT 101"
                        ),
                        {"org": org},
                    )
                ).all()
            )
        assert "ix_ctem_signals_org_subject_id" in plan, plan
        assert "Sort" not in plan, plan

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
        async with db.sessions() as session, session.begin():
            before = (await session.execute(text("SHOW statement_timeout"))).scalar()
            with store.decide_reads_per_pass(rows, read_until=time.monotonic() + 10.0) as held:
                started = time.monotonic()
                await store.prepare_related(session, held)
                elapsed = time.monotonic() - started
                assert not held.unread and not held.fallback
                assert held.related is not None
                hot = held.related[(org, "vulnerability", "cve-2026-0001")]
                # The per-row limit plus the batch's rows on the subject, the first by id, as the ranked read.
                on_hot = sum(1 for row in rows if row.subject_ref.lower() == "cve-2026-0001")
                assert len(hot) == store.RELATED_READ_LIMIT + on_hot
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
        # The read #6359 replaced, on the same data: rank every signal of the batch's subjects, keep the first ones.
        async with db.engine.connect() as conn:
            began = time.monotonic()
            await conn.execute(
                text(
                    "SELECT * FROM (SELECT id, row_number() OVER (PARTITION BY organization_id, subject_kind,"
                    " lower(subject_ref) ORDER BY id) AS rank FROM ctem_signals WHERE (organization_id, subject_kind,"
                    " lower(subject_ref)) IN (SELECT CAST(:org AS uuid), CAST('vulnerability' AS varchar), unnest(CAST(:subjects AS text[]))))"
                    " AS ranked WHERE rank <= :n"
                ),
                {"org": org, "subjects": subjects, "n": store.RELATED_READ_LIMIT + 2},
            )
            ranked = time.monotonic() - began
        total = HOT + WARM_SUBJECTS * WARM
        logging.getLogger(__name__).warning(
            "#6359 related read: 50 rows, %d subjects, %d signals: %.3fs (ranked read %.3fs)",
            len(subjects),
            total,
            elapsed,
            ranked,
        )
        assert elapsed < 1.0, elapsed
