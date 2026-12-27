# SPDX-License-Identifier: Apache-2.0

"""What a provider declares about the requests it takes, read by the generic code (invariant 18).

Two declarations, each a class attribute of the provider's adapter
(``BaseLLMProvider``): :class:`NativeFiles`, the attachments it takes as they
are (``file_resolver``), and :class:`RelayForm`, what a request written in the
OpenAI format keeps to reach it through another server (the AI Gateway, a
compatible endpoint). A generic module asks for the declaration, never for the
provider's name.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.llm.model_limits import _normalize_family_key

if TYPE_CHECKING:
    from app.tools.base import ToolDefinition

IMAGES = "image/"
PDF = "application/pdf"


@dataclass(frozen=True, slots=True)
class NativeFiles:
    """The attachments a provider takes as structured content blocks; any other goes as extracted text."""

    #: MIME types; one ending in ``/`` matches the whole family.
    kinds: frozenset[str] = frozenset()
    #: The most PDF pages one REQUEST may carry. A PDF over it is a poison pill:
    #: it lives in the message history, so every later request of the
    #: conversation fails with the same 400, and several smaller PDFs add up to
    #: it, which is why ``file_resolver.resolve_payload_files`` spends it as one
    #: budget over every document block, newest first. ``None``: no cap known.
    pdf_pages: int | None = None
    #: The most raw PDF bytes one request may carry, spent like the page cap.
    pdf_bytes: int | None = None
    #: The page cap is low enough that a PDF whose pages cannot be counted goes
    #: as text rather than native and unchecked.
    uncounted_pdf_as_text: bool = False


@dataclass(frozen=True, slots=True)
class RelayForm:
    """What a request in the OpenAI format keeps when this provider is the one that serves it.

    Servers of the format pass what they do not know through, so the provider's
    own refusals and extensions apply. The defaults are a provider that takes
    the format as it is written.
    """

    #: The prefix of the provider's own model family (``_normalize_family_key``),
    #: which says who serves a model whatever route names it. Empty: none.
    model_family: str = ""
    #: That name is enough on ANY server of the format, not on the AI Gateway alone.
    known_by_name: bool = False
    #: The tools as ``(name, description, parameters)`` the provider accepts.
    wire_tools: Callable[[list[ToolDefinition]], list[tuple[str, str, dict[str, Any] | None]]] | None = None
    #: The provider reads the marks a relayed request carries beside its fields:
    #: ``eager_input_streaming`` and ``defer_loading`` on a tool, ``cache_control``.
    request_marks: bool = False
    #: A tool's result is matched to its call by the tool's name.
    names_tool_results: bool = False
    #: The AI Gateway turns a PDF ``file`` part into the provider's own document
    #: form; the provider's :class:`NativeFiles` caps then apply.
    native_pdf: bool = False
    #: An image edit takes a mask.
    image_mask: bool = True
    #: Speech is spoken by the provider's ``prebuilt_voices``, passed through by name.
    prebuilt_voices: bool = False


def relay_form(provider: str | None) -> RelayForm:
    """What *provider* declares; the plain format for one the platform has no adapter for."""
    from app.llm.router import PROVIDER_MAP

    adapter = PROVIDER_MAP.get(provider or "")
    return adapter.relay_form if adapter else RelayForm()


def provider_of_family(model: str | None) -> str | None:
    """The provider whose own model family names *model*, whatever route it is asked through."""
    from app.llm.router import PROVIDER_MAP

    if model is None:
        return None
    key = _normalize_family_key(model)
    for name, adapter in PROVIDER_MAP.items():
        family = adapter.relay_form.model_family
        if family and key.startswith(family):
            return name
    return None


def provider_known_by_name(model: str | None) -> str | None:
    """:func:`provider_of_family`, when that name is enough on any server of the OpenAI format."""
    provider = provider_of_family(model)
    return provider if relay_form(provider).known_by_name else None
