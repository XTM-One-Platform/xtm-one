# SPDX-License-Identifier: Apache-2.0

"""#5577: an outbound OpenCRQ assets run withdraws the supporting assets it pushed in slices of at most 200 ids.

OpenCRQ caps ``supportingAssets.withdrawPushedAssets`` at 200 ``sourceAssetIds``; one call with every removed id
failed with ``too_big``, the ids stayed stored and every later run failed again.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencrq import _common
from app.services import exposure_distribution_opencrq as ev
from app.services.inventory import opencrq_primary_assets
from app.services.inventory import outbound_opencrq as crq
from app.services.organization import profile as org_context
from tests.opencrq_stub import stub_trpc


def _stored(count: int) -> dict[str, str]:
    return {f"a{i:04d}": f"sa-{i:04d}" for i in range(count)}


def _patch(monkeypatch: pytest.MonkeyPatch, fail_on: int | None = None) -> list[tuple[str, Any]]:
    """Every I/O of the run faked: OpenCRQ holds the stored ids, XTM One holds no asset (all are withdrawn)."""
    calls: list[tuple[str, Any]] = []
    held: list[dict[str, Any]] = []

    async def connection(_db: Any, _user: str) -> tuple[str, dict[str, str]]:
        return "https://crq.example", {}

    async def served(_base: str, _headers: Any) -> tuple[bool, bool, frozenset[str], frozenset[str]]:
        return True, True, frozenset(), frozenset()

    async def serves(_base: str, _headers: Any, _procedure: str) -> bool:
        return False

    async def tenant(_base: str, _headers: Any, _tenant: str) -> tuple[str, None]:
        return "t1", None

    async def read(_base: str, _headers: Any, _tenant: str) -> tuple[list[dict[str, Any]], None]:
        return held, None

    async def current(_db: Any) -> None:
        return None

    async def trpc(_base: str, _headers: Any, procedure: str, _label: str, **kwargs: Any) -> tuple[Any, Any]:
        calls.append((procedure, kwargs.get("input")))
        withdrawals = [c for c in calls if c[0] == crq.WITHDRAW_PROCEDURE]
        if procedure == crq.WITHDRAW_PROCEDURE and fail_on is not None and len(withdrawals) == fail_on:
            return None, "OpenCRQ rejected the request: too_big"
        return {}, None

    monkeypatch.setattr(opencrq_primary_assets, "_opencrq_connection", connection)
    monkeypatch.setattr(crq, "served_features", served)
    monkeypatch.setattr(crq, "_serves", serves)
    monkeypatch.setattr(crq, "_read_supporting_assets", read)
    monkeypatch.setattr(_common, "_resolve_tenant", tenant)
    stub_trpc(monkeypatch, trpc)
    monkeypatch.setattr(org_context, "current_version", current)
    calls.clear()
    held.extend({"id": f"sa-{i:04d}"} for i in range(400))
    return calls


def _withdrawals(calls: list[tuple[str, Any]]) -> list[list[str]]:
    return [body["sourceAssetIds"] for procedure, body in calls if procedure == crq.WITHDRAW_PROCEDURE]


async def _run(ids: dict[str, str]) -> tuple[Any, dict[str, str]]:
    sync = SimpleNamespace(filters={})
    return await crq.run_opencrq_assets_outbound(None, sync, ids, user_id=uuid.uuid4(), apply=True)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_242_removals_are_withdrawn_in_two_calls_and_leave_the_stored_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch(monkeypatch)
    plan, ids = await _run(_stored(242))

    batches = _withdrawals(calls)
    assert [len(b) for b in batches] == [200, 42]
    assert all(len(b) <= crq.PUSH_BATCH for b in batches)
    assert sorted(i for b in batches for i in b) == sorted(_stored(242))
    assert ids == {} and plan.error == ""
    assert plan.withdrawn == 242 and plan.summary()["withdrawn"] == 242


@pytest.mark.asyncio
async def test_a_failed_second_slice_keeps_only_its_ids_and_sets_the_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch(monkeypatch, fail_on=2)
    stored = _stored(242)
    plan, ids = await _run(stored)

    second = _withdrawals(calls)[1]
    assert len(second) == 42
    assert ids == {k: stored[k] for k in second}
    assert "too_big" in plan.error
    assert plan.withdrawn == 200


@pytest.mark.asyncio
async def test_200_removals_or_fewer_are_one_call(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch(monkeypatch)
    plan, ids = await _run(_stored(200))

    assert [len(b) for b in _withdrawals(calls)] == [200]
    assert ids == {} and plan.withdrawn == 200


@pytest.mark.asyncio
async def test_a_failed_asset_withdrawal_no_longer_skips_the_evidence_withdrawal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch(monkeypatch, fail_on=1)
    stored = _stored(3)
    evidence = {f"{ev.EVIDENCE_PREFIX}github:f1": "a0000"}
    plan, ids = await _run({**stored, **evidence})

    assert [c[0] for c in calls if c[0] == ev.EVIDENCE_WITHDRAW_PROCEDURE] == [ev.EVIDENCE_WITHDRAW_PROCEDURE]
    assert ids == stored  # the asset ids stay for the next run; the evidence key left
    assert plan.error and plan.evidence is not None and plan.evidence["withdraw"] == 1
