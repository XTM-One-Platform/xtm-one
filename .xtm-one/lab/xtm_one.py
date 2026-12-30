"""The link of a product's PR-head lab to the XTM One of the same pod (#7362).

``LAB_XTM_ONE = "live"`` in a service's ``env``, with ``depends_on = ["lab"]``, connects the product a PR-head script
builds to the xtm-one lab started beside it, through the product's own registration. The three scripts share this
module, so the switch means the same thing in each:

1. The product gets XTM One's address (:data:`URL`) and the lab's registration token (:data:`TOKEN`) and keeps its
   preview address as its own: that is the issuer of its users' tokens.
2. PostgreSQL, Redis and S3 stay the ``lab`` service's (:func:`stores_dir`): one pod, one network, one set of stores.
3. The product boots once the lab has seeded (:func:`wait_seeded`). XTM One holds one registration per product, and
   the lab's seed writes a placeholder one on ``.invalid`` for each: written after the product registered, it replaced
   the real one, and every chat call answered "Invalid token" until the product's next heartbeat, 5 minutes later.
4. The preview serves the product's public keys (:func:`serve_keys`), where XTM One reads them.
5. ``lab up`` is logged once the product's chat route answers for the signed-in administrator (:func:`wait_chat`).

Without the switch nothing here changes a lab.
"""

from __future__ import annotations

import http.client
import http.server
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lab  # noqa: E402 - .xtm-one/lab/lab.py: the ports, the stores and the process helpers

SWITCH = "LAB_XTM_ONE"
STATES = ("off", "live")
#: The lab's backend itself, not its Vite server: a streamed answer crosses one proxy less.
URL = f"http://127.0.0.1:{lab.API_PORT}"
TOKEN = lab.LAB_REGISTRATION_TOKEN
KEYS_PATH = "/xtm/auth/jwks"
SEEDED_URL = f"http://127.0.0.1:{lab.LLM_PORT}{lab.LAB_UP_PATH}"
#: The lab's own start budget (``[service.lab]`` timeout) twice over.
SEEDED_WAIT_SECONDS = 600.0
#: A registration that failed at boot is sent again 5 minutes later: one more heartbeat, plus margin.
CHAT_WAIT_SECONDS = 600.0
CHAT_POLL_SECONDS = 3.0
_BODY_CHARS = 300


def connected() -> bool:
    """Whether the lab connects its product to the XTM One of the same pod (``LAB_XTM_ONE=live``)."""
    return lab.lab_switch(SWITCH, STATES) == "live"


def stores_dir() -> Path:
    """The directory of the PostgreSQL client tools; the stores are started here only when no ``lab`` owns them.

    ``/tmp`` is each container's own: an image without the stores of the pins gets them unpacked, never started.
    """
    if not connected():
        lab.start_stores()
    if lab.stores.installed(lab.stores.STORES_DIR):
        return lab.stores.STORES_DIR
    dest = lab.CACHE / "stores"
    if not lab.stores.installed(dest):
        lab.stores.install(dest)
    return dest


def wait_seeded() -> None:
    """Hold the product's boot until the lab logged ``lab up``, so that its registration is the last one written."""
    if connected():
        lab.wait_http(SEEDED_URL, SEEDED_WAIT_SECONDS, "xtm-one lab (seeded)")


def serve_keys(handler: http.server.BaseHTTPRequestHandler, backend_port: int) -> bool:
    """Answer the product's public keys on its preview port, from its backend; ``False`` when *handler* asks another
    path or the lab is not connected."""
    if handler.path.split("?", 1)[0] != KEYS_PATH or not connected():
        return False
    upstream = http.client.HTTPConnection("127.0.0.1", backend_port, timeout=30)
    try:
        upstream.request("GET", KEYS_PATH)
        lab.relay_response(handler, upstream.getresponse())
    finally:
        upstream.close()
    return True


def _answer(url: str, headers: Mapping[str, str]) -> tuple[int, str]:
    """The status and the start of the body *url* answers, ``0`` and the error when nothing answered."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=dict(headers)), timeout=60) as response:
            return response.status, response.read()[:_BODY_CHARS].decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()[:_BODY_CHARS].decode("utf-8", "replace")
    except OSError as exc:
        return 0, f"{type(exc).__name__}: {exc}"


def wait_chat(
    product: str,
    url: str,
    headers: Mapping[str, str],
    *,
    timeout: float = CHAT_WAIT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Wait until the chat route *url* of *product* answers 200: XTM One then trusts the tokens the product signs.

    *url* is a route the product answers by calling XTM One as the signed-in user, on its own backend. Past *timeout*,
    or when a process of the lab ended, the start ends with the last answer.
    """
    if not connected():
        return
    started = time.monotonic()
    reported = started - 15
    while True:
        status, body = _answer(url, headers)
        waited = time.monotonic() - started
        if status == 200:
            lab.log(f"{product}: XTM One answers its chat route ({waited:.0f}s)")
            return
        last = f"{status or 'no answer'} {' '.join(body.split())}".strip()
        for child in lab.CHILDREN:
            if child.poll() is not None:
                raise SystemExit(
                    f"{product}: {child.args[0]} exited with {child.returncode} while waiting for XTM One on {url}; "
                    f"last answer: {last}"
                )
        if waited >= timeout:
            raise SystemExit(f"{product}: XTM One did not answer {url} within {timeout:.0f}s; last answer: {last}")
        if time.monotonic() - reported >= 15:
            reported = time.monotonic()
            lab.log(f"{product}: waiting for XTM One on {url}: {last}")
        sleep(CHAT_POLL_SECONDS)
