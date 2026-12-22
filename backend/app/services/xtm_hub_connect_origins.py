# SPDX-License-Identifier: Apache-2.0

"""The XTM Hub origin the SPA document may connect to.

The Filigran Experience card probes the Hub from the browser (a ``HEAD`` to its
``/health``, ``frontend/src/hooks/useXtmHubBrowserReachable.ts``), and that
request is governed by the page's ``connect-src``, which names the platform
itself and nothing else (``app/core/csp.py``). Once the Content-Security-Policy
is enforced, the probe would be refused and read as an unreachable Hub. So the
SPA document - and only it, through ``add_response_sources`` in the catch-all
that serves it - allows the origin of the default Hub, ``XTM_HUB_DEFAULT_URL``:
the one the card connects to when no registration names another. A registration
can name another Hub (``POST /xtm-hub/registration`` accepts any https URL): its
origin is not added here, and the card reads a probe the policy blocked as
unknown, which locks no action.

Nothing is read from the database or the request: the origin comes from the
settings alone, so it is the same for every page, every user and every replica.

In XTM One mode only: in Copilot mode no origin is named and no policy changes.
"""

from __future__ import annotations

from app.core.config import settings
from app.core.csp import origin_source


def xtm_hub_connect_origins() -> tuple[str, ...]:
    """The origins the SPA document's ``connect-src`` may name: the XTM Hub's, or none.

    Empty in Copilot mode, or when ``XTM_HUB_DEFAULT_URL``
    is not a web origin. The origin is bare (scheme, host, port): never the path.
    """
    if settings.is_copilot_like:
        return ()
    origin = origin_source(settings.xtm_hub_default_url)
    return (origin,) if origin else ()
