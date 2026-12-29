# SPDX-License-Identifier: Apache-2.0

"""A viewer's access verdict on a product is held past the credentials window (#4152).

On ctem.one (build 4a19539) the case views come from the CTEM supervision every 15 minutes, past
the 300 s window of the credentials: the three access checks paid a cold resolution at almost every
view (access 2.4 to 2.6 s). A verdict carries no token, so it is held 900 s, negatives included.
"""

from __future__ import annotations

import pytest

from app.services.ctem.cases import cases_source as source
from app.services.ctem.core import own_session


class _Session:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *_exc):
        return False


@pytest.mark.asyncio
async def test_a_product_the_viewer_cannot_read_is_not_resolved_again_within_the_window(monkeypatch) -> None:
    calls: list[str] = []

    async def creds(db, user_id, provider, *, release=True):
        calls.append(provider)
        return None

    monkeypatch.setattr(source, "user_creds", creds)
    assert await source._reads_opencrq(object(), "u1") is False
    assert await source._reads_opencrq(object(), "u1") is False
    assert calls == ["opencrq"]


@pytest.mark.asyncio
async def test_the_verdict_outlives_the_credentials_window(monkeypatch) -> None:
    calls = 0

    async def creds(db, user_id, provider, *, release=True):
        nonlocal calls
        calls += 1
        return "https://opencti.example", {"t": "1"}

    monkeypatch.setattr(source, "user_creds", creds)
    monkeypatch.setattr(own_session, "open_session", _Session)
    assert await source._reads_opencti(object(), "u1") is True
    source._creds_memo.clear()  # the credentials left their 300 s window
    assert await source._reads_opencti(object(), "u1") is True
    assert calls == 1
    assert source._ACCESS_MEMO_SECONDS + source._ACCESS_STALE_SECONDS == 900.0


@pytest.mark.asyncio
async def test_a_stale_verdict_answers_while_one_background_resolution_replaces_it(monkeypatch) -> None:
    answers: list[tuple[str, dict[str, str]] | None] = [("https://aev.example", {"a": "b"}), None]

    async def creds(db, user_id, provider, *, release=True):
        return answers.pop(0)

    monkeypatch.setattr(source, "user_creds", creds)
    monkeypatch.setattr(own_session, "open_session", _Session)
    assert await source._reads_openaev(object(), "u1") is True
    source._creds_memo.clear()
    monkeypatch.setattr(source, "_ACCESS_MEMO_SECONDS", 0.0)  # past the fresh window, within the stale one
    assert await source._reads_openaev(object(), "u1") is True  # the held verdict answers at once
    assert await source._reads_openaev(object(), "u1") is True
    await source._ACCESS_REFRESHES[("u1", "openaev")]
    assert answers == []  # one background resolution for both stale checks
    assert source._access_memo[("u1", "openaev")][1] is False  # the viewer lost access


@pytest.mark.asyncio
async def test_a_failed_resolution_keeps_no_verdict(monkeypatch) -> None:
    calls = 0

    async def creds(db, user_id, provider, *, release=True):
        nonlocal calls
        calls += 1
        raise RuntimeError("pool timeout")

    monkeypatch.setattr(source, "user_creds", creds)
    assert await source._reads_opencti(object(), "u1") is False
    assert await source._reads_opencti(object(), "u1") is False
    assert calls == 2
    assert ("u1", "opencti") not in source._access_memo


@pytest.mark.asyncio
async def test_a_verdict_past_its_whole_window_is_resolved_on_the_request_path(monkeypatch) -> None:
    calls = 0

    async def creds(db, user_id, provider, *, release=True):
        nonlocal calls
        calls += 1
        return None

    monkeypatch.setattr(source, "user_creds", creds)
    await source._reads_opencrq(object(), "u1")
    monkeypatch.setattr(source, "_ACCESS_MEMO_SECONDS", 0.0)
    monkeypatch.setattr(source, "_ACCESS_STALE_SECONDS", 0.0)
    await source._reads_opencrq(object(), "u1")
    assert calls == 2
    assert source._ACCESS_REFRESHES == {}
