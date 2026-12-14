# SPDX-License-Identifier: Apache-2.0

"""The XTM Hub origin the SPA document may connect to.

The Filigran Experience card probes the Hub from the browser (a ``HEAD`` to its
``/health``, ``frontend/src/hooks/useXtmHubBrowserReachable.ts``), and that
request is governed by the page's ``connect-src``, which names the platform
itself and nothing else (``app/core/csp.py``). Once the Content-Security-Policy
is enforced, the probe would be refused and read as an unreachable Hub. So the
SPA document - and only it, through ``add_response_sources`` in the catch-all
that serves it - allows the origin of the Hub the platform talks to:
``XTM_HUB_DEFAULT_URL``, the only address a registration is made with.

Nothing is read from the database or the request: the origin comes from the
settings alone, so it is the same for every page, every user and every replica.

Behind the ``FILIGRAN_EXPERIENCE`` flag and in XTM One mode only: with either
off, no origin is named and no policy changes. Remove the flag gate with the
flag.
"""

from __future__ import annotations

from app.core.config import settings
from app.core.csp import origin_source
from app.core.feature_flags import is_feature_enabled


def xtm_hub_connect_origins() -> tuple[str, ...]:
    """The origins the SPA document's ``connect-src`` may name: the XTM Hub's, or none.

    Empty while the flag is off, in Copilot mode, or when ``XTM_HUB_DEFAULT_URL``
    is not a web origin. The origin is bare (scheme, host, port): never the path.
    """
    if not is_feature_enabled("FILIGRAN_EXPERIENCE") or settings.is_copilot_like:
        return ()
    origin = origin_source(settings.xtm_hub_default_url)
    return (origin,) if origin else ()
