# SPDX-License-Identifier: Apache-2.0

"""What every notification receiver shares: whether an unverified sender is refused, and how it is said.

The receivers of ``api/v1/integration_notifications.py`` and ``api/v1/webhooks.py`` serve
assignments of every user, so the sender is proven before anything is read or run. How one
platform proves itself is its own module: ``slack_notification_auth.py``,
``graph_notification_auth.py``, and the signature checks of ``webhooks.py``.
"""

from __future__ import annotations

import logging
import time
import uuid

from app.core.log_once import fingerprint, log_once_soon
from app.core.security_options import security_option

logger = logging.getLogger(__name__)

# One line per condition per process in this window: an endpoint hit on every
# message must not drown the log, and one line is enough to surface the gap.
_LOG_INTERVAL_SECONDS = 900.0
_log_state: dict[str, tuple[float, int]] = {}


def log_rate_limited(key: str, level: int, message: str, *args: object) -> None:
    """Log *message* at most once per window for *key*, counting what was held back."""
    now = time.monotonic()
    last = _log_state.get(key)
    if last is not None and now - last[0] < _LOG_INTERVAL_SECONDS:
        _log_state[key] = (last[0], last[1] + 1)
        return
    _log_state[key] = (now, 0)
    if last is not None and last[1]:
        message += " (%d more since the last one)"
        args = (*args, last[1])
    logger.log(level, message, *args)


def log_across_processes(key: str, level: int, message: str, *args: object) -> None:
    """:func:`log_rate_limited` for the whole platform: one line per window across every process.

    For a delivery accepted as before senders were checked: it arrives with every
    legitimate event of a standing configuration, so each worker, recycle and
    replica would otherwise say it again. A *key* that ends with the
    configuration it describes is said again as soon as that changes.
    """
    log_once_soon(logger, level, f"integration_notification:{key}", message, *args, interval=_LOG_INTERVAL_SECONDS)


VERIFICATION_OPTION = "integration_notifications_require_verification"


def verification_required() -> bool:
    """Whether the notification endpoints refuse what they cannot verify.

    ``INTEGRATION_NOTIFICATIONS_REQUIRE_VERIFICATION`` when the variable is set,
    else the "Require verified integration notifications" option of Settings >
    Security, else ``False``: what an install received before senders were checked
    keeps arriving.
    """
    return bool(security_option(VERIFICATION_OPTION))


def admin_app_scoping_required() -> bool:
    """Whether admin-app deliveries are narrowed to the admin app's integrations.

    The provider webhook route and the LinkedIn notification endpoint belong to the
    admin's OAuth app; the verification option limits what they deliver to
    assignments reaching an integration on that app the agent owner may use
    #(4385). Off by default: a delivery reaches what it reached before.
    """
    return verification_required()


def warn_unscoped_admin_app_delivery(provider: str, count: int, reason: str) -> None:
    """Say (rate-limited, no payload) that a delivery reached assignments the strict rule would not."""
    if count <= 0:
        return
    log_across_processes(
        f"admin-app-unscoped:{provider}",
        logging.WARNING,
        "%s delivery reached %d assignment(s) %s, as before deliveries were limited to "
        "the admin app's integrations. Set INTEGRATION_NOTIFICATIONS_REQUIRE_VERIFICATION"
        "=true to limit them.",
        provider,
        count,
        reason,
    )


PROVIDER_WEBHOOK_PATH = "/api/hooks/providers/{provider}"

# Longer than any routing snapshot is kept: past it, no process still holds one from before the change.
_OAUTH_DEFAULT_MARK_SECONDS = 3600


def _oauth_default_mark_key(provider: str) -> str:
    return f"webhook:oauth_default_mark:{provider}"


async def mark_oauth_default_changed(provider: str) -> None:
    """Tell every process that *provider*'s OAuth default was saved or deleted; call it after the commit.

    The provider webhook keeps a routing snapshot per process, and serves the provider only while it
    has an OAuth default. Without Redis the snapshots end on their own lifetime.
    """
    try:
        from app.core.redis import redis_client

        redis = await redis_client()
        await redis.set(_oauth_default_mark_key(provider), uuid.uuid4().hex, ex=_OAUTH_DEFAULT_MARK_SECONDS)
    except Exception:
        logger.warning("The change of the %s OAuth default was not shared with the other processes", provider)


async def oauth_default_mark(provider: str) -> str | None:
    """The mark of the last change of *provider*'s OAuth default, ``None`` when none is known."""
    try:
        from app.core.redis import redis_client

        mark = await (await redis_client()).get(_oauth_default_mark_key(provider))
    except Exception:
        return None
    return mark if isinstance(mark, str) else None


# Why the admin app's provider webhook accepts a delivery it cannot verify.
NO_WEBHOOK_SECRET = "no webhook secret on its OAuth default"  # noqa: S105
NO_CLIENT_SECRET = "no client secret on its OAuth default"  # noqa: S105


def warn_unverified_provider_delivery(provider: str, reason: str, count: int) -> None:
    """Say (rate-limited, no payload) that the provider webhook ran assignments on a delivery it cannot verify."""
    if count <= 0:
        return
    log_across_processes(
        f"provider-unverified:{provider}:{fingerprint(reason)}",
        logging.WARNING,
        "Provider webhook %s: a delivery the platform cannot verify (%s) triggered %d assignment(s), "
        "as before signatures were checked; anyone who can reach %s can forge one. "
        "The Security Audit (Settings > Access and security) says how to verify them.",
        provider,
        reason,
        count,
        PROVIDER_WEBHOOK_PATH.format(provider=provider),
    )
