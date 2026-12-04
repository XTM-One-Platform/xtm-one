"""A branch without classic protection is read quietly (#3767).

``read_required_contexts`` runs on every CI read; a branch protected only by a
ruleset answers 404 on ``.../protection/required_status_checks`` (and a token
without the admin read 403), which was logged as a warning on every call in
production. Both reads now name those statuses as expected, and the failed
response they get back adds nothing.
"""

from typing import Any

import httpx
import pytest

from app.integrations.providers.github import _common, checks


@pytest.mark.asyncio
async def test_protection_reads_expect_403_and_404(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, object]] = []

    async def request(
        _client: Any, _method: str, url: str, _provider: str, _action: str, **kwargs: Any
    ) -> tuple[httpx.Response, str | None]:
        seen.append((url, kwargs.get("expected_statuses")))
        if "/rules/branches/" in url:
            rule = {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "ci"}]}}
            return httpx.Response(200, json=[rule]), None
        return httpx.Response(404, json={"message": "Branch not protected"}), "Error: 404 Branch not protected"

    monkeypatch.setattr(_common, "safe_request", request)
    required = await checks.read_required_contexts(None, {}, "o", "r", "main")
    assert required == frozenset({"ci"})
    assert len(seen) == 2
    assert all(expected == {403, 404} for _, expected in seen)
