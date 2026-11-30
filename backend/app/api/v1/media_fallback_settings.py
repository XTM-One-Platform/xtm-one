# SPDX-License-Identifier: Apache-2.0

"""Settings > AI and models > Media: the fallback model of image, speech and music generation (#3020).

Read into the General Assistant config response (:func:`media_fallback_fields`)
and written by its update (:func:`apply_media_fallbacks`). A fallback is saved
only when it is a model of that capability on a configured provider, and never
the kind's default model: anything else is refused with a 422 whose detail is
``{code, kind, field, message, model?, provider?}`` (:data:`REFUSAL_CODES`), so
Settings words the refusal in the reader's language under the field it names.
``""`` clears a field; a field left out is kept.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, TypedDict

from fastapi import HTTPException

from app.core.utils import format_exception_message
from app.llm.media_fallback import IMAGE, KINDS, MUSIC, SPEECH

#: The provider method that lists the models of each capability.
_LISTING = {
    IMAGE: "list_image_models",
    SPEECH: "list_speech_models",
    MUSIC: "list_music_models",
}
_LABEL = {IMAGE: "image", SPEECH: "speech", MUSIC: "music"}

#: The refusal codes of a fallback save; the frontend maps each to one catalog phrase.
REFUSAL_CODES = (
    "fallback_provider_invalid",
    "fallback_provider_required",
    "fallback_provider_missing",
    "fallback_list_failed",
    "fallback_is_default",
    "fallback_not_listed",
)


def _refused(code: str, kind: str, message: str, **params: str) -> HTTPException:
    """A 422 naming the refused field by code, with an English message for API callers."""
    if code not in REFUSAL_CODES:
        raise ValueError(f"unknown media fallback refusal code {code!r}")
    detail: dict[str, str] = {"code": code, "kind": kind, "field": f"{kind}_fallback_model", "message": message}
    detail.update(params)
    return HTTPException(status_code=422, detail=detail)


class MediaFallbackFields(TypedDict):
    """The fallback fields of the config response, typed so a ``**`` spread type-checks."""

    image_fallback_provider_id: str | None
    image_fallback_model: str | None
    speech_fallback_provider_id: str | None
    speech_fallback_model: str | None
    speech_fallback_voice: str | None
    music_fallback_provider_id: str | None
    music_fallback_model: str | None


def _text(ps: Any, field: str) -> str | None:
    value = getattr(ps, field, None) if ps else None
    return str(value) if value else None


def media_fallback_fields(ps: Any) -> MediaFallbackFields:
    """The fallback fields of the config response, ``None`` when unset (or with no settings row)."""
    return MediaFallbackFields(
        image_fallback_provider_id=_text(ps, "image_fallback_provider_id"),
        image_fallback_model=_text(ps, "image_fallback_model"),
        speech_fallback_provider_id=_text(ps, "speech_fallback_provider_id"),
        speech_fallback_model=_text(ps, "speech_fallback_model"),
        speech_fallback_voice=_text(ps, "speech_fallback_voice"),
        music_fallback_provider_id=_text(ps, "music_fallback_provider_id"),
        music_fallback_model=_text(ps, "music_fallback_model"),
    )


def _parsed_id(raw: str | None, kind: str) -> uuid.UUID | None:
    if not raw:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise _refused(
            "fallback_provider_invalid", kind, f"{kind}_fallback_provider_id is not a provider id."
        ) from None


async def _listed_models(db: Any, kind: str, provider_id: uuid.UUID) -> list[str]:
    """The models of *kind* the provider config *provider_id* lists; 422 when it is not configured."""
    from app.llm.router import _cached_provider, select_provider_configs

    configs = (await db.execute(select_provider_configs())).scalars().all()
    config = next((c for c in configs if c.id == provider_id), None)
    if config is None:
        raise _refused("fallback_provider_missing", kind, f"The {_LABEL[kind]} fallback's provider is not configured.")
    try:
        provider = await _cached_provider(config)
        return list(await asyncio.wait_for(getattr(provider, _LISTING[kind])(), timeout=20))
    except Exception as exc:
        provider_name = str(getattr(config, "display_name", None) or config.provider)
        raise _refused(
            "fallback_list_failed",
            kind,
            f"The {_LABEL[kind]} models of {provider_name} could not be listed to check the fallback: "
            f"{format_exception_message(exc)[:200]}",
            provider=provider_name,
        ) from None


async def apply_media_fallbacks(db: Any, ps: Any, body: Any, *, user_id: object) -> None:
    """Write the fallback fields *body* sets on *ps*, each checked; 422 on a fallback that cannot serve."""
    sent = body.model_fields_set
    for kind in KINDS:
        model_key, provider_key = f"{kind}_fallback_model", f"{kind}_fallback_provider_id"
        if model_key not in sent and provider_key not in sent:
            continue
        model = (getattr(body, model_key, None) or "").strip() if model_key in sent else (getattr(ps, model_key) or "")
        raw_id = (
            getattr(body, provider_key, None)
            if provider_key in sent
            else (str(getattr(ps, provider_key)) if getattr(ps, provider_key, None) else None)
        )
        if not model:
            setattr(ps, model_key, None)
            setattr(ps, provider_key, None)
            if kind == SPEECH:
                ps.speech_fallback_voice = None
            continue
        provider_id = _parsed_id(raw_id, kind)
        if provider_id is None:
            raise _refused(
                "fallback_provider_required",
                kind,
                f"Name the provider of the {_LABEL[kind]} fallback {model}.",
                model=model,
            )
        default_model = (getattr(ps, f"{kind}_model", None) or "").strip()
        default_id = getattr(ps, f"{kind}_provider_id", None)
        if model == default_model and (default_id is None or default_id == provider_id):
            raise _refused(
                "fallback_is_default",
                kind,
                f"{model} is the default {_LABEL[kind]} model: its fallback is another model, or none.",
                model=model,
            )
        if model not in await _listed_models(db, kind, provider_id):
            raise _refused(
                "fallback_not_listed",
                kind,
                f"{model} is not a {_LABEL[kind]} model of the provider named: pick one the list offers.",
                model=model,
            )
        setattr(ps, model_key, model)
        setattr(ps, provider_key, provider_id)
    if "speech_fallback_voice" in sent:
        voice = (body.speech_fallback_voice or "").strip()
        ps.speech_fallback_voice = voice if voice and ps.speech_fallback_model else None
