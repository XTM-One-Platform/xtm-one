# SPDX-License-Identifier: Apache-2.0

"""``GET /ctem-signals/counts`` and the ``lens`` count dimension: the home exposure funnel's read."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import HTTPException

from app.api.v1 import ctem_signals as route
from app.models.ctem_signal import CtemSignal
from app.services import ctem_signals


def test_lens_is_a_count_dimension_on_the_signal_lens() -> None:
    assert "lens" in ctem_signals.COUNT_DIMENSIONS


async def test_the_counts_route_answers_the_service_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    org = uuid.uuid4()
    seen: dict[str, Any] = {}

    async def _org(_db: Any) -> uuid.UUID:
        return org

    async def _reader(_db: Any, _user: Any) -> str | None:
        return None

    async def _count(_db: Any, **kwargs: Any) -> tuple[int, list[dict[str, Any]]]:
        seen.update(kwargs)
        return 5, [{"lens": "outside", "state": "new", "count": 3}, {"lens": "inside", "state": "confirmed", "count": 2}]

    monkeypatch.setattr(route, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(route, "_organization_id", _org)
    monkeypatch.setattr(route, "_reader", _reader)
    monkeypatch.setattr(route.signals, "count_signals", _count)
    answer = await route.count_ctem_signals(group_by=["lens", "state", "lens"], db=None, user=None)  # type: ignore[arg-type]
    assert answer == {
        "total": 5,
        "group_by": ["lens", "state"],
        "rows": [{"lens": "outside", "state": "new", "count": 3}, {"lens": "inside", "state": "confirmed", "count": 2}],
    }
    assert seen["organization_id"] == org and seen["recorded_by"] is None
    assert seen["group_by"] == ["lens", "state", "lens"]


async def test_an_unknown_dimension_answers_422(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _org(_db: Any) -> uuid.UUID:
        return uuid.uuid4()

    async def _reader(_db: Any, _user: Any) -> str | None:
        return None

    monkeypatch.setattr(route, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(route, "_organization_id", _org)
    monkeypatch.setattr(route, "_reader", _reader)
    with pytest.raises(HTTPException) as caught:
        await route.count_ctem_signals(group_by=["colour"], db=None, user=None)  # type: ignore[arg-type]
    assert caught.value.status_code == 422


def test_the_lens_dimension_reads_the_signal_lens_column() -> None:
    # The column the dimension groups on is the model's own lens (inside, outside, world).
    assert CtemSignal.lens.key == "lens"
