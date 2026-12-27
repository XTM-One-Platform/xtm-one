# SPDX-License-Identifier: Apache-2.0

"""The Office add-in's task pane, served at ``/office/``: its static files and its page policy.

``main.py`` calls :func:`mount_office_addin` before the frontend catch-all route, which would answer
``/office/`` otherwise.
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI

from app.core.csp import GOOGLE_FONTS_SOURCES, PagePolicy, register_page_policy

logger = logging.getLogger(__name__)

_BACKEND_DIR = Path(__file__).resolve().parents[2]
#: Where the built task pane is, the first that exists: the Docker image (copied by the Dockerfile),
#: then a local checkout after ``npm run build``.
DIST_DIRS: tuple[Path, ...] = (
    _BACKEND_DIR / "office_addin_dist",
    _BACKEND_DIR.parent / "apps" / "microsoft-office" / "dist",
)

#: The task pane loads Office.js from Microsoft's CDNs (which reports telemetry
#: to Microsoft) and its fonts from Google Fonts, is framed by Office on the web
#: and the new Outlook and opened top-level by the desktop hosts - none of which
#: CI can exercise, so its policy is only ever reported, never enforced.
PAGE_POLICY = PagePolicy(
    sources={
        "script-src": ("https://appsforoffice.microsoft.com", "https://ajax.aspnetcdn.com"),
        "connect-src": (
            "https://*.office.events.data.microsoft.com",
            "https://browser.pipe.aria.microsoft.com",
        ),
        **GOOGLE_FONTS_SOURCES,
    },
    frame_ancestors="any",
    always_report_only=True,
)


def mount_office_addin(application: FastAPI) -> None:
    """Register the page policy of ``/office`` and, when a build is there, serve it."""
    register_page_policy("/office", PAGE_POLICY, include_subpaths=True)
    dist = next((path for path in DIST_DIRS if path.is_dir()), None)
    if dist is None:
        return
    from starlette.staticfiles import StaticFiles

    application.mount("/office", StaticFiles(directory=str(dist), html=True), name="office-addin")
    logger.info("Office Add-in mounted at /office/ from %s", dist)
