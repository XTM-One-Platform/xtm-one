"""Slice 3b of #1752: the profile API carries profile fields only.

``GET /organization-context`` answers no asset or group row and, since #5251 S4a,
no count either: the rows are the Inventory API's. The payload size does not
depend on the asset count.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.v1 import organization_context as api
from app.services.organization import profile as oc

_ORG = uuid.uuid4()


def _profile(count: int) -> oc.OrganizationProfile:
    assets = [{"name": f"host-{i:05d}", "category": "host"} for i in range(count)]
    return oc.parse_profile(
        {"name": "Acme", "sector": "Retail", "assets_exposure": assets, "asset_groups": [{"name": "dmz"}]}
    )


def _row() -> Any:
    return SimpleNamespace(
        revision=3,
        profile={},
        organization_id=_ORG,
        source="form",
        sources=None,
        updated_at=None,
        author_user_id=None,
    )


async def _get(monkeypatch: pytest.MonkeyPatch, count: int) -> api.OrganizationContextResponse:
    async def current_profile(_db: Any, _org: Any = None) -> tuple[Any, oc.OrganizationProfile]:
        return _row(), _profile(count)

    monkeypatch.setattr(oc, "current_profile", current_profile)
    return await api.get_organization_context(db=None, _user=None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_get_answers_no_row_list_and_no_row_count(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = await _get(monkeypatch, 3)
    assert "assets_exposure" not in answer.profile
    assert "asset_groups" not in answer.profile
    dumped = answer.model_dump(mode="json")
    assert "row_counts" not in dumped and "ignored_row_fields" not in dumped
    assert answer.profile["name"] == "Acme"


@pytest.mark.asyncio
async def test_get_payload_size_does_not_grow_with_5000_assets(monkeypatch: pytest.MonkeyPatch) -> None:
    small = len(json.dumps((await _get(monkeypatch, 10)).model_dump(mode="json")))
    large = len(json.dumps((await _get(monkeypatch, 5_000)).model_dump(mode="json")))
    assert large == small


def test_a_response_never_carries_the_profile_lists() -> None:
    answer = api._response(_row(), profile=_profile(2))
    assert "assets_exposure" not in answer.profile and "asset_groups" not in answer.profile
