# SPDX-License-Identifier: Apache-2.0

"""One TLS context per process for the LLM SDK clients (#6276).

Each Anthropic and OpenAI SDK client builds its own ``httpx`` transport, and each transport
built its own :class:`ssl.SSLContext` (``ssl.create_default_context`` then
``load_verify_locations`` over the whole CA bundle): CPU work on the event loop at every
provider build. The provider cache rebuilds every provider every two minutes and every
assignment run builds the providers it routes to, so on a worker at its CPU limit these loads
showed in the blocked stacks of the loop watchdog.

The context is built once per process from the same settings ``httpx`` reads
(:func:`httpx.create_ssl_context`: ``SSL_CERT_FILE``, ``SSL_CERT_DIR``, else certifi) and shared
by every client; an :class:`ssl.SSLContext` is safe to share across connections and threads.
:func:`warm_ssl_context` builds it off the loop at startup.
"""

from __future__ import annotations

import asyncio
import ssl
import threading
from typing import Any

import httpx

_context: ssl.SSLContext | None = None
_lock = threading.Lock()


def shared_ssl_context() -> ssl.SSLContext:
    """The process's TLS context for the LLM SDK clients, built on first use."""
    global _context
    if _context is None:
        with _lock:
            if _context is None:
                _context = httpx.create_ssl_context()
    return _context


async def warm_ssl_context() -> None:
    """Build :func:`shared_ssl_context` in a thread, so no provider build loads the CA bundle on the loop."""
    if _context is None:
        await asyncio.to_thread(shared_ssl_context)


def anthropic_http_client(**kwargs: Any) -> httpx.AsyncClient:
    """The Anthropic SDK's own default client (keep-alive socket options, limits), on the shared context."""
    import anthropic

    kwargs.setdefault("verify", shared_ssl_context())
    return anthropic.DefaultAsyncHttpxClient(**kwargs)


def openai_http_client(**kwargs: Any) -> httpx.AsyncClient:
    """The OpenAI SDK's own default client, on the shared context."""
    import openai

    kwargs.setdefault("verify", shared_ssl_context())
    return openai.DefaultAsyncHttpxClient(**kwargs)
