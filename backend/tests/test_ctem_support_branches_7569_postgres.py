# SPDX-License-Identifier: Apache-2.0

"""#7569 on PostgreSQL: a patch case closed as fixed on the default branch of a repository alone.

The scoping proved two support branches affected, the inventory read the fix on the default branch, and the recompute
resolved the case as soon as its fixed version was known.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset import OrganizationAssetSoftware, OrganizationAssetSource
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import case_asset_table, member_close
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.cases import cases_store as store
from tests.test_ctem_unaffected_close_hold_6661_postgres import (
    NOW,
    READ_BEFORE,
    READ_SINCE,
    _asset,
    _case,
    _database,
    _notes,
    _org,
    _scope,
    _settle,
)

pytestmark = pytest.mark.integration

REPOSITORY = "acme/portal"
FIX = "4.17.21"
SUPPORT = ["lts/1", "lts/2"]


@pytest.fixture
async def session() -> AsyncIterator[Any]:
    async with _database() as sessions, sessions() as opened:
        yield opened


async def _flaw(session: Any, *, read_at: Any = READ_SINCE) -> CtemCase:
    """A patch case on one repository whose default branch the inventory read on the fix at *read_at*."""
    org = await _org(session)
    fields: dict[str, Any] = {
        "category": "source_code",
        "subcategory": "code_repository",
        "tags": ["owner:acme", "default-branch:main"],
    }
    await _asset(session, org, REPOSITORY, ("", "lodash", FIX), at=read_at, **fields)
    return await _case(
        session, org, REPOSITORY, product_label="lodash", fixed_versions={"lodash": FIX}, keys=[uuid.uuid4().hex]
    )


async def _recomputed(session: Any, case: CtemCase, *, now: Any = NOW) -> str:
    await session.commit()
    await store.apply_recompute(session, organization_id=case.organization_id, vertical="cyber", issues=[], now=now)
    await session.commit()
    await session.refresh(case)
    return str(case.state)


async def _synced(session: Any, at: Any) -> None:
    await session.execute(update(OrganizationAssetSoftware).values(last_seen_at=at))
    await session.execute(update(OrganizationAssetSource).values(last_seen_at=at))


@pytest.mark.parametrize("read_at", [READ_BEFORE, READ_SINCE], ids=["read-before", "read-since"])
async def test_support_branches_keep_the_case_open_whatever_the_default_branch_reads(
    session: Any, read_at: Any
) -> None:
    case = await _flaw(session, read_at=read_at)
    _scope(session, case, "proven affected", branches=SUPPORT)
    await session.flush()
    running = await versions.for_case(session, case, with_devices=True)
    assert versions.all_on_fixed(running)
    found = await versions.patch_case_unverified(session, case, running)
    assert found is not None and found["assets"] == [
        {"name": REPOSITORY, "reason": versions.UNVERIFIED_BRANCH_NOT_READ, "branches": SUPPORT}
    ]
    assert await versions.fixed_in_inventory(session, case) is False
    assert await _recomputed(session, case) == "waiting_decision"

    later = NOW + timedelta(days=1)
    await _synced(session, later)
    assert await _recomputed(session, case, now=later + timedelta(hours=1)) == "waiting_decision"


async def test_the_pass_that_reads_no_open_finding_holds_on_the_branches_too(session: Any) -> None:
    case = await _flaw(session)
    _scope(session, case, "proven affected", branches=SUPPORT)
    assert await _settle(session, case) is False
    assert await _settle(session, case) is False
    assert await _notes(session, case) == [f"{close.HELD}: {close.HELD_BRANCHES}: lts/1, lts/2"]


async def _closing(session: Any, case: CtemCase) -> dict[str, Any]:
    await session.commit()
    affected = await case_asset_table.affected_for_case(
        session, case, {"issues": [{"assets": [REPOSITORY], "open": True}]}
    )
    closing: dict[str, Any] = (await case_asset_table.read(session, case, affected))["asset_table"]["closing"]
    return closing


async def test_the_case_page_names_the_branches_and_what_settles_them(session: Any) -> None:
    case = await _flaw(session)
    _scope(session, case, "proven affected", branches=SUPPORT)
    closing = await _closing(session, case)
    assert closing["closable"] is False and closing["branches_not_read"] == SUPPORT
    assert f"{case_asset_table.BRANCHES_BLOCKER} (lts/1, lts/2)" in closing["text"]
    assert closing["decision"] == case_asset_table.BRANCHES_DECISION
    case.state = "resolved"
    assert (await _closing(session, case))["branches_not_read"] == []


async def test_branches_that_cannot_be_read_never_let_the_case_page_say_it_closes(
    session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _flaw(session)
    _scope(session, case, "proven affected", branches=["main"])

    async def unread(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("no inventory")

    monkeypatch.setattr(versions, "branches_not_read", unread)
    closing = await _closing(session, case)
    assert closing["closable"] is False and closing["branches_unread"] is True
    assert closing["text"].endswith(f"{case_asset_table.BRANCHES_UNREAD_BLOCKER}: the case stays open.")


async def test_the_case_page_of_the_default_branch_alone_says_the_case_closes(session: Any) -> None:
    case = await _flaw(session)
    _scope(session, case, "proven affected", branches=["main"])
    closing = await _closing(session, case)
    assert closing["closable"] is True and "closes at its next check" in closing["text"]


async def test_the_default_branch_alone_read_on_the_fix_since_closes_the_case(session: Any) -> None:
    case = await _flaw(session)
    _scope(session, case, "proven affected", branches=["main"])
    assert await _recomputed(session, case) == "resolved"
    assert case.resolution_kind == "fixed"


@pytest.mark.parametrize("verdict", [None, "unproven"])
async def test_no_branch_and_no_proof_closes_as_before(session: Any, verdict: str | None) -> None:
    case = await _flaw(session, read_at=READ_BEFORE)
    if verdict:
        _scope(session, case, verdict)
    assert await _recomputed(session, case) == "resolved"


async def test_a_read_older_than_the_proof_waits_for_a_newer_one(session: Any) -> None:
    case = await _flaw(session, read_at=READ_BEFORE)
    _scope(session, case, "proven affected")
    assert await _recomputed(session, case) == "waiting_decision"
    await _synced(session, READ_SINCE)
    assert await _recomputed(session, case) == "resolved"


async def test_a_member_list_that_cannot_be_read_holds_a_proven_case(
    session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _flaw(session)
    _scope(session, case, "proven affected")

    async def unread(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("no inventory")

    monkeypatch.setattr(close, "read_case_rows", unread)
    assert await _recomputed(session, case) == "waiting_decision"


async def test_the_source_closing_every_finding_closes_the_support_branch_case(session: Any) -> None:
    case = await _flaw(session)
    _scope(session, case, "proven affected", branches=SUPPORT)
    signal = (await session.execute(select(CtemSignal))).scalar_one()
    signal.source_provider, signal.source_external_id = "aikido", "1"
    await session.commit()
    closed = await member_close.close_signal_members(
        session, organization_id=case.organization_id, provider="aikido", external_id="1", now=NOW
    )
    assert closed == 1 and case.state == "resolved"
    assert await versions.fixed_in_inventory(session, case) is True
