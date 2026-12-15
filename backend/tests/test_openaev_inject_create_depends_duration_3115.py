# SPDX-License-Identifier: Apache-2.0
"""manage_openaev_inject create always sends inject_depends_duration (xtm-one #3115).

OpenAEV's create path (InjectService.buildInject) copies a null dependsDuration
as is while the Inject column is not null, so a create body without
inject_depends_duration answers HTTP 500. 'create' now defaults it to 0, like
add_openaev_inject_to_scenario; 'update' still sends it only when given.
"""

from __future__ import annotations

import pytest
from tests.test_openaev_inject_tag_rule_targets_3101 import (_create, _OpenAEV,
                                                             _run)


@pytest.mark.asyncio
async def test_create_without_depends_duration_posts_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV([])
    await _run(monkeypatch, api, **_create())

    [create] = api.of("post", "/api/scenarios/s1/injects")
    assert create["json"]["inject_depends_duration"] == 0


@pytest.mark.asyncio
async def test_create_with_depends_duration_posts_it(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV([])
    await _run(monkeypatch, api, **_create(depends_duration=30))

    [create] = api.of("post", "/api/scenarios/s1/injects")
    assert create["json"]["inject_depends_duration"] == 30


@pytest.mark.asyncio
async def test_update_without_depends_duration_posts_none(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV([])
    await _run(monkeypatch, api, action="update", inject_id="i1", title="Renamed")

    [update] = api.of("put", "/injects/i1")
    assert update["json"]["inject_title"] == "Renamed"
    assert "inject_depends_duration" not in update["json"]
