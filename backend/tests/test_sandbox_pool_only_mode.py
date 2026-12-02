"""Pool-only mode: OPENSANDBOX_DIRECT_FALLBACK_ENABLED=false keeps every Pool-bound create on its Pool.

The #9503 fallback drops the poolRef once when the Pool has no pod to give or
its create times out (HTTP 504), and the direct pod comes from the server's own
template: it escapes the Pool's poolMax, placement and tolerations. With the
setting false no key leaves its Pool (as toolchain-* keys never do); keys with
no Pool binding are unaffected (#3448).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.config import settings
from app.services import _sandbox_selector as ss
from app.services import sandbox_pool_reaper as reaper

POOL = "customer-python-sandbox-pool"


@pytest.fixture(autouse=True)
def _pooled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ss, "_CREATE_TIMEOUT_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(ss, "_EGRESS_SIDECAR_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(settings, "opensandbox_k8s_pool_names", {"python": POOL})
    monkeypatch.setattr(
        settings,
        "opensandbox_images",
        {**settings.opensandbox_images, "python": "img/py:1", "nodejs": "img/js:1"},
    )


@pytest.fixture
def pool_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "opensandbox_direct_fallback_enabled", False)


def _timeout() -> Exception:
    from opensandbox.exceptions.sandbox import SandboxApiException

    return SandboxApiException("Create sandbox failed: HTTP 504", status_code=504)


def _kwargs(**extra: Any) -> dict[str, Any]:
    return {
        "image_key": "python",
        "timeout_seconds": 60,
        "kind_label": "code-interpreter",
        "usage_type": "code_interpreter",
        "user_id": None,
        "egress_allow_list": [],
        "resource": {"cpu": "1", "memory": "1Gi"},
        **extra,
    }


def test_the_setting_defaults_to_the_fallback_enabled() -> None:
    from app.core.config import Settings

    assert Settings.model_fields["opensandbox_direct_fallback_enabled"].default is True


@pytest.mark.usefixtures("pool_only")
async def test_pool_only_and_an_empty_pool_fails_without_a_direct_create() -> None:
    with (
        patch.object(reaper, "pool_starved", new=AsyncMock(return_value=True)) as starved,
        patch.object(reaper, "request_reap", new=AsyncMock()),
        patch("opensandbox.Sandbox") as mocksandbox,
        patch("app.services.sandbox_call_logging.log_sandbox_create_failure", new=AsyncMock()),
    ):
        # The empty Pool cannot give a pod before the server's timeout: every attempt answers 504.
        mocksandbox.create = AsyncMock(side_effect=_timeout())
        with pytest.raises(ss.SandboxUnavailableError) as raised:
            await ss._create_opensandbox(**_kwargs())
    starved.assert_not_awaited()
    calls = [call.kwargs["extensions"] for call in mocksandbox.create.await_args_list]
    assert calls and all(call == {"poolRef": POOL} for call in calls)
    message = str(raised.value)
    assert POOL in message
    assert "OPENSANDBOX_DIRECT_FALLBACK_ENABLED=false" in message
    assert "no sandbox was started" in message


@pytest.mark.usefixtures("pool_only")
async def test_pool_only_and_a_claim_timeout_retries_on_the_pool_never_direct() -> None:
    sandbox = MagicMock()
    with (
        patch.object(ss, "POOL_FALLBACKS") as fallbacks,
        patch.object(reaper, "pool_starved", new=AsyncMock(return_value=False)),
        patch.object(reaper, "request_reap", new=AsyncMock()),
        patch("opensandbox.Sandbox") as mocksandbox,
        patch("app.services.sandbox_call_logging.log_sandbox_create_failure", new=AsyncMock()),
    ):
        mocksandbox.create = AsyncMock(side_effect=[_timeout(), sandbox])
        assert await ss._create_opensandbox(**_kwargs()) is sandbox
    calls = [call.kwargs["extensions"] for call in mocksandbox.create.await_args_list]
    assert calls == [{"poolRef": POOL}, {"poolRef": POOL}]
    fallbacks.labels.assert_not_called()


@pytest.mark.usefixtures("pool_only")
async def test_pool_only_and_a_persistent_claim_timeout_fails_without_a_direct_create() -> None:
    with (
        patch.object(reaper, "pool_starved", new=AsyncMock(return_value=False)),
        patch.object(reaper, "request_reap", new=AsyncMock()),
        patch("opensandbox.Sandbox") as mocksandbox,
        patch("app.services.sandbox_call_logging.log_sandbox_create_failure", new=AsyncMock()),
    ):
        mocksandbox.create = AsyncMock(side_effect=_timeout())
        with pytest.raises(ss.SandboxUnavailableError):
            await ss._create_opensandbox(**_kwargs())
    calls = [call.kwargs["extensions"] for call in mocksandbox.create.await_args_list]
    assert calls and all(call == {"poolRef": POOL} for call in calls)


async def test_fallback_enabled_still_goes_direct_on_an_empty_pool() -> None:
    sandbox = MagicMock()
    with (
        patch.object(reaper, "pool_starved", new=AsyncMock(return_value=True)),
        patch.object(reaper, "request_reap", new=AsyncMock()),
        patch("opensandbox.Sandbox") as mocksandbox,
    ):
        mocksandbox.create = AsyncMock(return_value=sandbox)
        assert await ss._create_opensandbox(**_kwargs()) is sandbox
    assert mocksandbox.create.await_count == 1
    assert mocksandbox.create.await_args.kwargs["extensions"] is None


async def test_fallback_enabled_still_goes_direct_once_after_a_claim_timeout() -> None:
    sandbox = MagicMock()
    with (
        patch.object(reaper, "pool_starved", new=AsyncMock(return_value=False)),
        patch.object(reaper, "request_reap", new=AsyncMock()),
        patch("opensandbox.Sandbox") as mocksandbox,
        patch("app.services.sandbox_call_logging.log_sandbox_create_failure", new=AsyncMock()),
    ):
        mocksandbox.create = AsyncMock(side_effect=[_timeout(), sandbox])
        assert await ss._create_opensandbox(**_kwargs()) is sandbox
    calls = [call.kwargs["extensions"] for call in mocksandbox.create.await_args_list]
    assert calls == [{"poolRef": POOL}, None]


@pytest.mark.usefixtures("pool_only")
async def test_pool_only_leaves_a_key_with_no_pool_binding_unaffected() -> None:
    sandbox = MagicMock()
    with (
        patch.object(reaper, "pool_starved", new=AsyncMock(return_value=True)) as starved,
        patch("opensandbox.Sandbox") as mocksandbox,
    ):
        mocksandbox.create = AsyncMock(return_value=sandbox)
        assert await ss._create_opensandbox(**_kwargs(image_key="nodejs")) is sandbox
    starved.assert_not_awaited()
    assert mocksandbox.create.await_count == 1
    assert mocksandbox.create.await_args.kwargs["extensions"] is None
