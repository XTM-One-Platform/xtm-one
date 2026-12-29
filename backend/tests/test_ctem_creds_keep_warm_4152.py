# SPDX-License-Identifier: Apache-2.0

"""A recently read viewer's credentials stay resolved on the worker (#4152).

On ctem.one (build e9f0b6c) the CTEM supervision read the case view every 900 s, longer than the
300 s credentials window, so each sample resolved both products' credentials on the request path
(creds opencti 392 ms + openaev 769 ms of a 3.1 s products step). The worker now re-resolves them
in the background shortly before they leave the window while the viewer keeps reading.
"""

from __future__ import annotations

import asyncio

import pytest

from app.services.ctem.cases import cases_source as source
from app.services.ctem.core import own_session


class _Session:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *_exc):
        return False


def _short_windows(monkeypatch, *, keep_warm: float) -> None:
    monkeypatch.setattr(source, "_CREDS_MEMO_SECONDS", 1.0)
    monkeypatch.setattr(source, "_CREDS_STALE_SECONDS", 1.0)
    monkeypatch.setattr(source, "_CREDS_WARM_LEAD_SECONDS", 1.0)  # due 1 s after each resolution
    monkeypatch.setattr(source, "_CREDS_KEEP_WARM_SECONDS", keep_warm)
    monkeypatch.setattr(own_session, "open_session", _Session)


@pytest.mark.asyncio
async def test_a_read_viewer_is_resolved_again_before_the_window_ends(monkeypatch) -> None:
    calls = 0

    async def creds(db, user_id, provider, *, release=True):
        nonlocal calls
        calls += 1
        return "https://opencti.example", {"t": str(calls)}

    monkeypatch.setattr(source, "user_creds", creds)
    _short_windows(monkeypatch, keep_warm=60.0)
    assert await source._viewer_creds(object(), "u1", "opencti") == ("https://opencti.example", {"t": "1"})
    warmer = source._CREDS_WARMERS[("u1", "opencti")]
    await asyncio.sleep(1.3)
    assert calls == 2  # resolved in the background, no read asked for it
    held = source._creds_memo[("u1", "opencti")][1]
    assert held == ("https://opencti.example", {"t": "2"})
    # The next read is served from the held value without a request-path resolution.
    assert await source._viewer_creds(object(), "u1", "opencti") == held
    assert calls == 2
    assert source._CREDS_WARMERS[("u1", "opencti")] is warmer  # one warmer per key
    warmer.cancel()


@pytest.mark.asyncio
async def test_a_viewer_who_stopped_reading_is_no_longer_kept_warm(monkeypatch) -> None:
    calls = 0

    async def creds(db, user_id, provider, *, release=True):
        nonlocal calls
        calls += 1
        return "https://aev.example", {"a": "b"}

    monkeypatch.setattr(source, "user_creds", creds)
    _short_windows(monkeypatch, keep_warm=0.5)
    await source._viewer_creds(object(), "u1", "openaev")
    warmer = source._CREDS_WARMERS[("u1", "openaev")]
    await asyncio.wait_for(warmer, timeout=3)
    assert calls == 1  # last read more than the keep-warm window ago: nothing resolved
    assert ("u1", "openaev") not in source._CREDS_WARMERS


@pytest.mark.asyncio
async def test_a_viewer_who_lost_access_stops_the_warmer(monkeypatch) -> None:
    answers: list[tuple[str, dict[str, str]] | None] = [("https://aev.example", {"a": "b"}), None]

    async def creds(db, user_id, provider, *, release=True):
        return answers.pop(0)

    monkeypatch.setattr(source, "user_creds", creds)
    _short_windows(monkeypatch, keep_warm=60.0)
    await source._viewer_creds(object(), "u1", "openaev")
    await asyncio.wait_for(source._CREDS_WARMERS[("u1", "openaev")], timeout=3)
    assert ("u1", "openaev") not in source._creds_memo
    assert ("u1", "openaev") not in source._CREDS_WARMERS


@pytest.mark.asyncio
async def test_a_product_the_viewer_cannot_read_starts_no_warmer(monkeypatch) -> None:
    async def creds(db, user_id, provider, *, release=True):
        return None

    monkeypatch.setattr(source, "user_creds", creds)
    assert await source._viewer_creds(object(), "u1", "opencrq") is None
    assert ("u1", "opencrq") not in source._CREDS_WARMERS
