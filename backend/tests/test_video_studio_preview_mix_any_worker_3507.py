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

"""#3507: a mix made on another worker is ready on the one that plans, so a plan never says `making` for it."""

from __future__ import annotations

import asyncio

from app.services.video_studio import preview, preview_soundtrack


def test_a_mix_another_worker_made_is_fetched_before_the_plan_answers(monkeypatch) -> None:
    fetched: list[str] = []

    async def _served(digest: str):
        fetched.append(digest)
        return None

    monkeypatch.setattr(preview_soundtrack, "state", lambda digest: preview_soundtrack.MAKING)
    monkeypatch.setattr(preview_soundtrack, "making", lambda digest: False)
    monkeypatch.setattr(preview_soundtrack, "served", _served)

    asyncio.run(preview._fetch_made("d" * 64))
    assert fetched == ["d" * 64]


def test_nothing_is_fetched_for_a_mix_here_being_made_here_or_failed(monkeypatch) -> None:
    fetched: list[str] = []

    async def _served(digest: str):
        fetched.append(digest)
        return None

    monkeypatch.setattr(preview_soundtrack, "served", _served)
    for state, making in (
        (preview_soundtrack.READY, False),
        (preview_soundtrack.FAILED, False),
        (preview_soundtrack.MAKING, True),
    ):
        monkeypatch.setattr(preview_soundtrack, "state", lambda digest, s=state: s)
        monkeypatch.setattr(preview_soundtrack, "making", lambda digest, m=making: m)
        asyncio.run(preview._fetch_made("e" * 64))
    assert fetched == []


def test_making_says_whether_this_worker_mixes_it_now(monkeypatch) -> None:
    monkeypatch.setattr(preview_soundtrack, "_MAKING", {"f" * 64: object()})
    assert preview_soundtrack.making("f" * 64)
    assert not preview_soundtrack.making("0" * 64)
