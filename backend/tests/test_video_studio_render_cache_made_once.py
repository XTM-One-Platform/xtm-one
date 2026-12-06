# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""A render-cache value made past a check's budget is kept once, never made again by every check (#3767)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest

from app.services.video_studio import render_cache


@pytest.fixture(autouse=True)
def _nothing_being_made() -> Iterator[None]:
    render_cache._MAKING.clear()
    yield
    render_cache._MAKING.clear()


async def test_a_value_made_past_the_wait_is_kept_and_made_once() -> None:
    kept: dict[str, object] = {}
    made: list[int] = []
    gate = asyncio.Event()

    async def make() -> int:
        made.append(1)
        await gate.wait()
        kept["value"] = 42
        return 42

    # The waiter gives up; the making runs on.
    assert await render_cache.made_once("loudness", "d1", make, timeout=0.01) is None
    # A second check while it is still being made joins it instead of starting another.
    assert await render_cache.made_once("loudness", "d1", make, timeout=0.01) is None
    gate.set()
    await asyncio.sleep(0)
    for _ in range(5):
        await asyncio.sleep(0)
    assert made == [1] and kept == {"value": 42}
    assert render_cache._MAKING == {}


async def test_a_value_made_in_time_is_answered_and_an_error_is_raised() -> None:
    async def make() -> str:
        return "text"

    assert await render_cache.made_once("frame-text", "d2", make, timeout=1.0) == "text"

    async def broken() -> str:
        raise RuntimeError("no model")

    with pytest.raises(RuntimeError):
        await render_cache.made_once("frame-text", "d3", broken, timeout=1.0)
    assert render_cache._MAKING == {}


async def test_past_the_cap_nothing_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(render_cache, "MAX_MAKING", 1)
    gate = asyncio.Event()
    started: list[str] = []

    async def make(name: str) -> str:
        started.append(name)
        await gate.wait()
        return name

    assert await render_cache.made_once("beds", "a", lambda: make("a"), timeout=0.01) is None
    assert await render_cache.made_once("beds", "b", lambda: make("b"), timeout=0.01) is None
    gate.set()
    for _ in range(5):
        await asyncio.sleep(0)
    assert started == ["a"]
