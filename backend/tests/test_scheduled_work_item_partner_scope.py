"""An A2A partner's task schedules its own work, and reaches no one else's.

Without a database: the scoped run, the isolation and the revocation against
PostgreSQL are in ``test_scheduled_work_item_partner_scope_postgres.py``.
"""

from __future__ import annotations

import uuid

from sqlalchemy.dialects import postgresql

from app.a2a.partner_scope import PartnerPrincipal, partner_task_scope
from app.services import scheduled_work_items as swi

PARTNER = PartnerPrincipal(exposure_id=uuid.UUID(int=7), client_id="partner-1")


def _reach() -> str:
    clause = swi._owner_clause(uuid.UUID(int=1), None)
    return str(clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_outside_a_partner_task_the_person_reaches_every_item():
    assert "payload" not in _reach()


def test_a_partner_task_reaches_only_its_partners_items():
    with partner_task_scope(principal=PARTNER):
        sql = _reach()
    assert str(PARTNER.exposure_id) in sql and PARTNER.client_id in sql


def test_a_task_that_names_no_partner_reaches_none():
    with partner_task_scope():
        assert "false" in _reach()
