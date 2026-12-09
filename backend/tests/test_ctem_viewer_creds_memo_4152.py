# SPDX-License-Identifier: Apache-2.0

"""A viewer's product credentials are resolved once per minute on a worker (#4152).

On ctem.one (build 3eab5b2) the credentials step of a case view took 1.2 to 4.5 s for one
product under pool pressure, at every source read and every access check of the same viewer.
"""

from __future__ import annotations

import pytest

from app.services import ctem_cases_source as source


@pytest.mark.asyncio
async def test_resolved_credentials_serve_the_next_reads_of_the_window(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    async def creds(db, user_id, provider, *, release=True):
        assert release is False
        calls.append((user_id, provider))
        return "https://opencti.example", {"Authorization": "Bearer t"}

    monkeypatch.setattr(source, "_user_creds", creds)
    first = await source._viewer_creds(object(), "u1", "opencti")
    second = await source._viewer_creds(object(), "u1", "opencti")
    assert first == second == ("https://opencti.example", {"Authorization": "Bearer t"})
    assert calls == [("u1", "opencti")]
    second[1]["x-probe"] = "1"  # a caller's header change never reaches the next read
    assert await source._viewer_creds(object(), "u1", "opencti") == first

    await source._viewer_creds(object(), "u1", "openaev")
    await source._viewer_creds(object(), "u2", "opencti")
    assert calls == [("u1", "opencti"), ("u1", "openaev"), ("u2", "opencti")]


@pytest.mark.asyncio
async def test_expired_or_missing_credentials_are_asked_again(monkeypatch) -> None:
    answers: list[tuple[str, dict[str, str]] | None] = [None, ("https://aev.example", {"a": "b"})]
    calls = 0

    async def creds(db, user_id, provider, *, release=True):
        nonlocal calls
        calls += 1
        return answers.pop(0) if answers else ("https://aev.example", {"a": "c"})

    monkeypatch.setattr(source, "_user_creds", creds)
    assert await source._viewer_creds(object(), "u1", "openaev") is None
    assert await source._viewer_creds(object(), "u1", "openaev") == ("https://aev.example", {"a": "b"})
    assert calls == 2

    monkeypatch.setattr(source, "_CREDS_MEMO_SECONDS", 0.0)  # every held value is past its window
    assert await source._viewer_creds(object(), "u1", "openaev") == ("https://aev.example", {"a": "c"})
    assert calls == 3
