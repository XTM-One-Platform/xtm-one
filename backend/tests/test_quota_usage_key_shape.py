"""The per-user usage counter is read and written under one key shape (#5257).

The pre-agent-attribution 4-segment key was folded away long before its
35-day TTL ran out; nothing reads or folds it any more.
"""

from __future__ import annotations

import pytest

from app.services import quota as quota_module


@pytest.mark.asyncio
async def test_user_count_reads_the_all_key_alone(monkeypatch):
    read: list[str] = []

    async def _fake_get_count(_redis, key):
        read.append(key)
        return 7

    monkeypatch.setattr(quota_module, "_get_count", _fake_get_count)

    count = await quota_module._get_user_count(object(), "u1", "agentic", None, "2026-12")

    assert count == 7
    assert read == [quota_module._usage_key("u1", "agentic", None, "2026-12")]
    assert read[0].endswith(":_all")


def test_no_legacy_usage_key_helper_left():
    assert not hasattr(quota_module, "_legacy_usage_key")
    assert not hasattr(quota_module, "_merge_legacy_usage_key")
