# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Work items a chat message is about, named to the agent outside its text.

A person reads a work item by its title: the Explain action of a work item
(``WorkItemAskAgent.tsx``) sends a message that names the item by title only
(#4884, design standard "never an internal id where a person reads"). The id
the agent needs to read the item travels beside the text, in
``referenced_work_item_ids``, and reaches the agent as a brief appended to the
message it reads, the way ``conversation_references`` does for @conversations:

* only an item the SENDER can read (``work_item.get_work_item``, the person's
  read rule) is named; the rest is counted, never named;
* the brief rides on the message sent to the model, never on the stored
  message nor in the system prompt, so the transcript keeps the person's words;
* outside an id, a status and a fixed sentence, it carries nothing the
  platform did not write: the item's title is already in the message.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.core.utils import safe_uuid

#: The field a send carries, in the web chat's send and the REST body.
REFERENCED_WORK_ITEMS_FIELD = "referenced_work_item_ids"
#: Work items one message may name; the rest are not read.
MAX_REFERENCED_WORK_ITEMS = 3
#: Ids read off a request before anything is resolved (a bound on a hostile list).
_MAX_PARSED_IDS = 10


def parse_referenced_work_item_ids(raw: Any) -> list[uuid.UUID]:
    """The distinct valid ids of *raw*, in order, at most `_MAX_PARSED_IDS` read."""
    if not isinstance(raw, list):
        return []
    ids: list[uuid.UUID] = []
    for value in raw[:_MAX_PARSED_IDS]:
        parsed = safe_uuid(str(value)) if isinstance(value, (str, uuid.UUID)) else None
        if parsed is not None and parsed not in ids:
            ids.append(parsed)
    return ids


async def build_work_item_brief(user_id: uuid.UUID | str | None, raw: Any) -> str | None:
    """The block naming the work items of *raw* the sender can read, or None.

    Never raises: a lookup that fails names nothing, and the message is
    answered as written.
    """
    ids = parse_referenced_work_item_ids(raw)
    if not ids or user_id is None:
        return None
    from app.services import work_item as work_item_service

    named: list[tuple[str, str]] = []
    unavailable = 0
    for wid in ids[:MAX_REFERENCED_WORK_ITEMS]:
        try:
            item = await work_item_service.get_work_item(str(wid), user_id=str(user_id))
        except Exception:
            item = None
        if not item:
            unavailable += 1
            continue
        named.append((str(item.get("id") or wid), str(item.get("status") or "unknown")))
    if not named and not unavailable:
        return None
    parts = ["[Work items this message is about]"]
    for item_id, status in named:
        parts.append(
            f"The work item the user names by its title is {item_id} (status {status}). "
            f'Read it with get_work_item(work_item_id="{item_id}") before you answer; '
            "never write this id in your answer, name the item by its title."
        )
    if unavailable:
        parts.append(f"[Note: {unavailable} work item(s) could not be read: gone, or not visible to the user.]")
    return "\n\n".join(parts)


def join_briefs(*briefs: str | None) -> str | None:
    """Several per-message briefs as the one block ``message_with_briefs`` appends."""
    kept = [b for b in briefs if b]
    return "\n\n".join(kept) if kept else None
