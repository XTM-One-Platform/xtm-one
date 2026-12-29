# SPDX-License-Identifier: Apache-2.0

"""The Tenable API: its two bulk exports and how one is followed to its end, for every reader of them (#7208).

An export is started, its status asked until it ended, then its chunks are read. The agent tools, the inventory source
and the findings reader ask different exports, wait differently and say a failure in their own words.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from app.integrations.http import safe_request

LABEL = "Tenable"
VULNERABILITY_EXPORT = "/vulns/export"
ASSET_EXPORT = "/assets/export"
#: The states an export does not leave.
_ENDED = frozenset({"FINISHED", "ERROR", "CANCELLED"})


def status_path(export: str, export_uuid: str) -> str:
    return f"{export}/{export_uuid}/status"


def chunk_path(export: str, export_uuid: str, chunk: Any) -> str:
    return f"{export}/{export_uuid}/chunks/{chunk}"


def state_of(status: Mapping[str, Any]) -> str:
    """The state of an export, in capitals."""
    return str(status.get("status") or "").upper()


async def call(
    http: Any,
    api: str,
    headers: Mapping[str, str],
    method: str,
    path: str,
    *,
    action: str,
    unread: str,
    refused: Callable[[int], str] | None = None,
    **kwargs: Any,
) -> tuple[Any, str]:
    """The JSON body of one call, or why it failed (*unread* when nothing says why, *refused* of a refused status)."""
    if refused is not None:
        kwargs["expected_statuses"] = {401, 403}
    resp, err = await safe_request(http, method, f"{api}{path}", LABEL, action, headers=headers, **kwargs)
    if refused is not None and resp is not None and resp.status_code in (401, 403):
        return None, refused(resp.status_code)
    if err or resp is None:
        return None, err or unread
    return resp.json(), ""


async def ended_status(
    read_status: Callable[[], Awaitable[tuple[Any, str]]],
    *,
    polls: int,
    pause: float,
    sleep: Callable[[float], Awaitable[Any]],
    on_wait: Callable[[], Awaitable[None]] | None = None,
) -> tuple[dict[str, Any], str]:
    """The status of an export once it ended, the last one read after *polls*; or the error of a status unread."""
    status: dict[str, Any] = {}
    for _poll in range(polls):
        body, err = await read_status()
        if err:
            return {}, err
        status = body or {}
        if state_of(status) in _ENDED:
            break
        if on_wait is not None:
            await on_wait()
        await sleep(pause)
    return status, ""
