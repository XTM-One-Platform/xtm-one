# SPDX-License-Identifier: Apache-2.0

"""A viewer's product credentials are resolved once per minute on a worker (#4152).

On ctem.one (build 3eab5b2) the credentials step of a case view took 1.2 to 4.5 s for one
product under pool pressure, at every source read and every access check of the same viewer.
"""

from __future__ import annotations

import pytest

from app.services.ctem.cases import cases_source as source
from app.services.ctem.core import own_session


@pytest.mark.asyncio
async def test_resolved_credentials_serve_the_next_reads_of_the_window(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    async def creds(db, user_id, provider, *, release=True):
        assert release is False
        calls.append((user_id, provider))
        return "https://opencti.example", {"Authorization": "Bearer t"}

    monkeypatch.setattr(source, "user_creds", creds)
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

    monkeypatch.setattr(source, "user_creds", creds)
    assert await source._viewer_creds(object(), "u1", "openaev") is None
    assert await source._viewer_creds(object(), "u1", "openaev") == ("https://aev.example", {"a": "b"})
    assert calls == 2

    monkeypatch.setattr(source, "_CREDS_MEMO_SECONDS", 0.0)  # every held value is past its window
    monkeypatch.setattr(source, "_CREDS_STALE_SECONDS", 0.0)  # and past its stale window
    assert await source._viewer_creds(object(), "u1", "openaev") == ("https://aev.example", {"a": "c"})
    assert calls == 3


class _Session:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *_exc):
        return False


@pytest.mark.asyncio
async def test_stale_credentials_answer_while_resolved_again_in_the_background(monkeypatch) -> None:
    """Past the fresh minute the held credentials answer at once and one background resolution
    replaces them (ctem.one, build 67318a9: 1.3 to 3.5 s of the products step otherwise)."""
    answers = [("https://opencti.example", {"t": "1"}), ("https://opencti.example", {"t": "2"})]
    calls = 0

    async def creds(db, user_id, provider, *, release=True):
        nonlocal calls
        calls += 1
        return answers.pop(0)

    monkeypatch.setattr(source, "user_creds", creds)
    monkeypatch.setattr(own_session, "open_session", _Session)
    assert await source._viewer_creds(object(), "u1", "opencti") == ("https://opencti.example", {"t": "1"})

    monkeypatch.setattr(source, "_CREDS_MEMO_SECONDS", 0.0)  # past the fresh window, within the stale one
    stale = await source._viewer_creds(object(), "u1", "opencti")
    again = await source._viewer_creds(object(), "u1", "opencti")
    assert stale == again == ("https://opencti.example", {"t": "1"})
    task = source._CREDS_REFRESHES[("u1", "opencti")]
    await task
    assert calls == 2  # one background resolution for both stale reads
    assert source._creds_memo[("u1", "opencti")][1] == ("https://opencti.example", {"t": "2"})


@pytest.mark.asyncio
async def test_a_viewer_who_lost_access_is_forgotten_by_the_background_resolution(monkeypatch) -> None:
    answers: list[tuple[str, dict[str, str]] | None] = [("https://aev.example", {"a": "b"}), None]

    async def creds(db, user_id, provider, *, release=True):
        return answers.pop(0)

    monkeypatch.setattr(source, "user_creds", creds)
    monkeypatch.setattr(own_session, "open_session", _Session)
    await source._viewer_creds(object(), "u1", "openaev")
    monkeypatch.setattr(source, "_CREDS_MEMO_SECONDS", 0.0)
    await source._viewer_creds(object(), "u1", "openaev")
    await source._CREDS_REFRESHES[("u1", "openaev")]
    assert ("u1", "openaev") not in source._creds_memo
