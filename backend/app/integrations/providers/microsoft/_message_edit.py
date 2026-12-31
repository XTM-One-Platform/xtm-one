"""The edit of a Teams message, the same for a chat and a channel.

Graph replaces a chatMessage whole on ``PATCH``, so the message is read first and
what it shows is sent back with the new text: its images (:mod:`._message_images`)
and its file cards (:mod:`._kept_files`). When that read fails, the edit would drop
them without anyone knowing, so it is not sent. One failure is let through, with a
warning: a 403. An account can hold the permission to edit a channel message
(``ChannelMessage.ReadWrite``) and not the one to read it
(``ChannelMessage.Read.All``), and its edits have to keep working.
"""

from __future__ import annotations

from typing import Any

from app.core.failures import FailureKind, failure, kind_of
from app.integrations.http import TRANSIENT_RETRY_STATUSES, AutoRefreshClient

from ._cards import card_sent_note
from ._common import _PROVIDER, MicrosoftContext
from ._kept_files import file_attachments, keep_file_attachments, kept_files_note
from ._mentions import Mention, refused_note, sent_note
from ._message_images import keep_images, kept_images_note

#: The read failures the same edit meets again: the message does not exist, the credential is not accepted.
_LASTING = frozenset({FailureKind.REFUSED, FailureKind.CREDENTIAL_REFUSED})


async def edit_message(
    ctx: MicrosoftContext,
    client: AutoRefreshClient,
    url: str,
    payload: dict[str, Any],
    mentions: list[Mention],
    *,
    message_id: str,
    what: str,
) -> str:
    """Replace the message at *url* (*what*: "chat message" or "channel message") with *payload*.

    Returns the tool's answer: what was sent and kept, or why nothing was changed.
    """
    current, read_err = await ctx.request(
        client,
        "get",
        url,
        _PROVIDER,
        f"read {what}",
        expected_statuses={403},
        retry_statuses=TRANSIENT_RETRY_STATUSES,
    )
    if read_err:
        may_not_read = current is not None and current.status_code == 403
        kind = kind_of(read_err)
        if not may_not_read or kind is FailureKind.THROTTLED:
            again = "" if kind in _LASTING else " Try the edit again."
            return failure(
                f"{read_err} The message could not be read before the edit, which could have removed the images and "
                f"files it shows, so the edit was not sent: nothing was changed.{again}",
                read_err,
            )
    before = current.json() if current is not None and not read_err else None
    images = keep_images(payload, before)
    files = file_attachments(before)
    keep_file_attachments(payload, files)
    resp, err = await ctx.request(client, "patch", url, _PROVIDER, f"update {what}", json=payload)
    if err:
        carried = f" The edit carried {images} image(s) and was not accepted." if images else ""
        return failure(err + refused_note(mentions) + carried, err)
    # Graph answers an edit with 204 No Content: there is no message to read.
    msg = resp.json() if resp is not None and resp.status_code != 204 else {}
    edited_at = msg.get("lastModifiedDateTime")
    return (
        f"{what.capitalize()} updated. Message ID: {msg.get('id', message_id)}."
        + (f" Last edited: {edited_at}." if edited_at else "")
        + sent_note(mentions)
        + card_sent_note(payload)
        + await kept_images_note(client, ctx.request, url, images)
        + kept_files_note(files, read_err)
    )
