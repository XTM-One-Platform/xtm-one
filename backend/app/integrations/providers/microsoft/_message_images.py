"""Images inside a Teams message: platform files embedded where the text places them.

Graph shows an image in a chatMessage when its bytes travel with the message,
as an entry of ``hostedContents`` that the body names by its temporary id. An
agent writes a Markdown image whose address is a platform file
(``![alt](file:<id>)`` or ``![alt](/api/v1/chat/files/<id>/download)``);
:func:`embed_images` reads the file, sends its bytes as they are stored and
writes the ``<img>`` at that place. An image that cannot be embedded refuses
the message and is named: it is never posted as its alt text.

An edit replaces the body whole. The images the message already shows are
hosted by Teams under the message itself, so an edit that embeds no image
sends their tags back below its text (:func:`keep_images`); an edit that
embeds images sets all the images of the message. Graph answers an edit with
no message, so the edit is read back to say what Teams shows.
"""

from __future__ import annotations

import base64
import html as _html
import logging
from dataclasses import dataclass
from typing import Any

from app.services.teams_format import PlatformImage
from app.tools.base import FileContext

from ._common import _PROVIDER, _resolve_platform_file
from ._teams import _HOSTED_CONTENT_RE

logger = logging.getLogger(__name__)

#: The image types a Teams message shows inline from its ``hostedContents``.
INLINE_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif"})
#: The bytes of images one message carries inline at most.
MAX_INLINE_IMAGE_BYTES = 4 * 1024 * 1024

#: What a message tool's description says about images.
IMAGE_HINT = (
    " To show an image in the message, write ![description](file:FILE_ID) where it goes, FILE_ID being a PNG, "
    "JPEG or GIF file of this conversation."
)
#: The same for an edit, which sends the whole message.
EDIT_IMAGE_HINT = (
    IMAGE_HINT + " An edit that embeds no image keeps the images already shown, below the text; an edit that "
    "embeds one replaces them all."
)

#: The attributes of an ``<img>`` Teams hosts that an edit sends back.
_KEPT_ATTRIBUTES = ("src", "alt", "width", "height", "style")


def hosted_image(data: bytes, media_type: str, index: int) -> dict[str, str]:
    """The ``hostedContents`` entry of an image shown in the body, its temporary id *index*."""
    return {
        "@microsoft.graph.temporaryId": str(index),
        "contentBytes": base64.b64encode(data).decode("ascii"),
        "contentType": media_type,
    }


def inline_image_tag(entry: dict[str, str], alt_text: str = "") -> str:
    """The body tag that shows the hosted content *entry* where it stands."""
    alt = f' alt="{_html.escape(alt_text)}"' if alt_text else ""
    return f'<img src="../hostedContents/{entry["@microsoft.graph.temporaryId"]}/$value"{alt}>'


def _named(image: PlatformImage) -> str:
    return f"image '{image.alt_text}' (file {image.file_id})" if image.alt_text else f"image (file {image.file_id})"


async def _read_image(image: PlatformImage, file_context: FileContext | None) -> tuple[bytes, str, str | None]:
    """The bytes and media type of *image*, or why it cannot be embedded."""
    from app.services.builtin_tools.image_assets import sniff_raster_type

    try:
        resolved, err = await _resolve_platform_file(image.file_id, file_context)
    except Exception as exc:
        logger.warning("An image of a Teams message could not be read (file %s)", image.file_id, exc_info=True)
        return b"", "", f"it could not be read ({exc})"
    if err or resolved is None:
        return b"", "", str(err).removeprefix("Error: ").rstrip(".")
    data, _name, declared = resolved
    media_type = sniff_raster_type(data) or ""
    if media_type not in INLINE_IMAGE_TYPES:
        return b"", "", f"it is {media_type or declared or 'no image'}, and Teams shows PNG, JPEG and GIF"
    return data, media_type, None


async def embed_images(
    payload: dict[str, Any], images: list[PlatformImage], file_context: FileContext | None
) -> str | None:
    """Host *images* with the message *payload*, each in the place of its token.

    Returns an error, and nothing is to be sent, when one cannot be embedded.
    """
    if not images:
        return None
    hosted: list[dict[str, str]] = []
    content = str(payload["body"].get("content") or "")
    total = 0
    for index, image in enumerate(images, start=1):
        data, media_type, reason = await _read_image(image, file_context)
        if reason is None:
            total += len(data)
            if total > MAX_INLINE_IMAGE_BYTES:
                reason = (
                    f"the images up to this one are {total / 1024 / 1024:.1f} MB, and a Teams message holds "
                    f"{MAX_INLINE_IMAGE_BYTES // 1024 // 1024} MB of images; send it as a file instead"
                )
        if reason is None and image.token not in content:
            reason = "it sits where Teams shows no image"
        if reason is not None:
            return f"Error: {_named(image)} cannot be embedded: {reason}. Nothing was posted."
        entry = hosted_image(data, media_type, index)
        content = content.replace(image.token, inline_image_tag(entry, image.alt_text))
        hosted.append(entry)
    payload["body"]["content"] = content
    payload["hostedContents"] = hosted
    return None


def _shown_images(message: Any) -> list[str] | None:
    """The ``<img>`` tags of the images Teams hosts for *message*; ``None`` without a body to read."""
    from bs4 import BeautifulSoup

    body = message.get("body") if isinstance(message, dict) else None
    content = body.get("content") if isinstance(body, dict) else None
    if not isinstance(content, str):
        return None
    tags: list[str] = []
    for tag in BeautifulSoup(content, "html.parser").find_all("img"):
        if not _HOSTED_CONTENT_RE.match(str(tag.get("src") or "")):
            continue
        attributes = [f'{name}="{_html.escape(str(tag.get(name)))}"' for name in _KEPT_ATTRIBUTES if tag.get(name)]
        tags.append(" ".join(["<img", *attributes]) + ">")
    return tags


def images_note(payload: dict[str, Any] | None, message: Any, read_back_tool: str) -> str:
    """What a post adds about the images it embeds, as the message Graph returned shows them."""
    sent = len((payload or {}).get("hostedContents") or ())
    if not sent:
        return ""
    shown = _shown_images(message)
    if shown is None:
        return f" Images sent: {sent}; Teams did not return them, read the message back with {read_back_tool} to check."
    if len(shown) < sent:
        return f" Warning: Teams kept {len(shown)} of the {sent} image(s) of the message."
    return f" Images embedded: {sent}."


@dataclass(frozen=True)
class EditedImages:
    """The images an edit sends: embedded by it, or kept from the message it edits."""

    embedded: int = 0
    kept: int = 0
    replaced: int = 0

    def refused_note(self) -> str:
        """What a refused edit adds when it carried images."""
        count = self.embedded or self.kept
        return f" The edit carried {count} image(s) and was not accepted." if count else ""

    async def note(self, client: Any, request: Any, url: str) -> str:
        """What the edit adds about its images: the message at *url* is read back, only when it sent some."""
        sent = self.embedded or self.kept
        if not sent:
            return ""
        resp, err = await request(client, "get", url, _PROVIDER, "read the edited message back")
        shown = None if err or resp is None else _shown_images(resp.json())
        if shown is None:
            return f" Images sent: {sent}; the message could not be read back to check them."
        if len(shown) < sent:
            return (
                f" Warning: read back after the edit, the message shows {len(shown)} of the {sent} image(s) sent: "
                "Teams did not keep the others."
            )
        if self.kept:
            return f" Images kept: {self.kept}."
        replaced = f" They replace the {self.replaced} image(s) it showed." if self.replaced else ""
        return f" Images embedded: {self.embedded}.{replaced}"


def keep_images(payload: dict[str, Any] | None, message: Any) -> EditedImages:
    """Send the images *message* shows back with the edit *payload*, unless it embeds its own."""
    if payload is None:
        return EditedImages()
    shown = _shown_images(message) or []
    if embedded := len(payload.get("hostedContents") or ()):
        return EditedImages(embedded=embedded, replaced=len(shown))
    if shown:
        body = payload["body"]
        body["content"] = str(body.get("content") or "") + "".join(f"<p>{tag}</p>" for tag in shown)
    return EditedImages(kept=len(shown))
