"""The render's checks stage beats while its steps report no frame (issue #3452)."""

from __future__ import annotations

import asyncio

import pytest

from app.services.video_studio import render


@pytest.mark.asyncio
async def test_beating_calls_the_beat_while_the_body_runs() -> None:
    beats: list[int] = []
    third_beat = asyncio.Event()

    def beat() -> None:
        beats.append(1)
        if len(beats) >= 3:
            third_beat.set()

    async with render.beating(beat, every=0.01):
        # Waits on the third beat, not on a fixed sleep: a starved loop on a loaded shard only delays it.
        await asyncio.wait_for(third_beat.wait(), timeout=10)
    assert len(beats) >= 3
    count = len(beats)
    await asyncio.sleep(0.05)
    assert len(beats) == count  # stopped with the body


@pytest.mark.asyncio
async def test_beating_without_a_beat_runs_the_body() -> None:
    ran = []
    async with render.beating(None, every=0.01):
        ran.append(True)
    assert ran == [True]


@pytest.mark.asyncio
async def test_beating_stops_when_the_body_raises() -> None:
    beats: list[int] = []
    with pytest.raises(RuntimeError):
        async with render.beating(lambda: beats.append(1), every=0.01):
            await asyncio.sleep(0.03)
            raise RuntimeError("step failed")
    count = len(beats)
    await asyncio.sleep(0.05)
    assert len(beats) == count
